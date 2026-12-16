"""The `network` vocabulary on the admin and the queue: four fields read the `channels` table.

`schema.sql` slice 1 (scout-352) retired the CHECK over three literals and made
the network of `people`, `drafts`, `interactions` and `templates` a foreign key
to `channels(name)`; slice 3 (this ticket, scout-356) points Django's
`NETWORK_CHOICES` at that table through the `network_choices` callable. Before
it, a person whose network was `email` — or any channel an operator had added
as a row — could not be saved from a change form ("Select a valid choice"),
the `network` filters offered only the three constants, and the queue cards
rendered `get_network_display` from the stale list.

Claims, each the behaviour rather than a configuration tuple:

  1. the vocabulary is the table: `network_choices()` and all four fields'
     choices return the `channels` rows (name, label), ordered by name — the
     pinned order (the seed rows share one `created_at`, so name is the only
     order that is deterministic for seeds and additions alike);
  2. the answer is read once per cache window, not once per use: a second
     evaluation inside `CHANNELS_CACHE_TTL_SECONDS` costs no statement (a
     changelist renders its `network` column once per row — an uncached read
     would be a query per row, the shape this admin refuses everywhere), and
     a channel inserted while the same process is running is in the next
     window's answer — no restart;
  3. check-time safety: with a DATABASE_URL that reaches no database the
     callable degrades to the four channels `schema.sql` seeds — the same four
     pairs the seed INSERT writes, pinned against that file — and
     `manage.py check` stays green (a raise there would fail every `manage.py`
     command: `Field._check_choices` iterates the choices). A database that
     answers but has no `channels` table degrades the same way; one whose
     `channels` table answers EMPTY returns empty, because the FK refuses
     every name an empty table does not carry and offering the seeds there
     would lie about the vocabulary;
  4. the person and interaction change forms render a row whose network the
     static list never knew (`email`, `mastodon`) with the channel's own
     label selected, the people add form lists `Email` and the added
     `Mastodon`, and a POST that edits another field saves while the network
     is left as it was;
  5. the `network` filter on all four admins offers the table's labels and
     narrows to exactly the rows of the channel asked for;
  6. the queue cards (`/queue/`, `/queue/templates/`) show the channel's
     label, not the raw name;
  7. the regression this slice guards, named: with the pre-slice static
     three-choice list the `email` person's form POST is refused — the select
     offers no Email option, nothing is selected, the submit carries no
     network and the form comes back — and the row is unchanged; the same
     form against the table refuses a network value no channel carries with
     Django's "Select a valid choice".

⚠️ Content claims are asserted on extracted cells, options and filter pairs,
never on page text (the convention of `tests/test_admin_addons.py`), and form
POSTs submit what the page itself rendered (`tests/_formfields.py`), with only
the edited field overridden.

With no reachable Postgres the database-backed half skips honestly and the
suite stays green; the degradation claims run probes that need none.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_network_choices_test_{os.getpid()}'
# A database that answers but carries no tables: the "reachable server, table
# absent" arm of the degradation claim, and — once a bare `channels` table is
# created in it — the empty-read arm.
EMPTY_DB = f'scout_django_network_choices_empty_{os.getpid()}'

OPERATOR = 'network-choices-tests-operator'
CAMPAIGN = 'Channel seed campaign'

ANNA = 'li:anna'
ANNA_NAME = 'Anna Petrova'
BORIS = 'li:boris'
BORIS_NAME = 'Boris Smirnov'

EMAIL_TEMPLATE = 'intro'
MASTODON_TEMPLATE = 'boost'
EMAIL_DRAFT = 'an email draft'
MASTODON_DRAFT = 'a mastodon draft'
EMAIL_DRAFT_ID = 1
MASTODON_DRAFT_ID = 2
EMAIL_TEMPLATE_ID = 1
MASTODON_TEMPLATE_ID = 2
EMAIL_INTERACTION = 'x:in-email'
MASTODON_INTERACTION = 'x:in-mastodon'

# A channel no database seeds: the operator's `insert into channels` while the
# server runs.
MASTODON = 'mastodon'

# The seeded channels, in `schema.sql`'s own INSERT order — the order the
# `network_choices` fallback mirrors.
SEED_PAIRS = [
    ['linkedin', 'LinkedIn'],
    ['x', 'X'],
    ['reddit', 'Reddit'],
    ['email', 'Email'],
]

def _name_order(pairs):
    """The pinned order: by name, the vocabulary's own key."""
    return sorted(pairs, key=lambda pair: pair[0])

# What the scratch database's table answers: the seeds plus the operator-added
# mastodon row, name-ordered.
TABLE_ORDER = _name_order(SEED_PAIRS + [[MASTODON, 'Mastodon']])

# A channel no database seeds: the operator's `insert into channels` while the
# server runs.
MASTODON = 'mastodon'

# The choices the pre-slice constant carried — the mutant this suite guards
# against, written out so the regression is named where it is simulated.
STATIC_THREE = [('linkedin', 'LinkedIn'), ('x', 'X'), ('reddit', 'Reddit')]

CHOICES_PROBE = """
import json
import os
import time
import django
django.setup()
from social.models import Drafts, Interactions, People, Templates, network_choices

read = [list(pair) for pair in network_choices()]
fields = {}
for model in (People, Templates, Drafts, Interactions):
    field = model._meta.get_field('network')
    fields[model._meta.object_name] = [list(pair) for pair in field.choices]

after = None
inserted = os.environ.get('PROBE_INSERT_CHANNEL')
if inserted:
    from django.db import connection
    with connection.cursor() as cursor:
        cursor.execute('insert into channels (name, label) values (%s, %s)', (inserted, inserted.title()))
    # Inside the cache window the same process would still answer from its
    # last read; the next window's evaluation is what must see the row.
    time.sleep(1.2)
    after = [list(pair) for pair in network_choices()]

print(json.dumps({'read': read, 'fields': fields, 'after': after}, ensure_ascii=False))
"""

BURST_PROBE = """
import json
import django
django.setup()
from django.db import connection
from django.test.utils import CaptureQueriesContext
from social.models import network_choices

network_choices()  # pay the read
with CaptureQueriesContext(connection) as captured:
    network_choices()
    from social.models import People
    list(People._meta.get_field('network').choices)
print(json.dumps({'queries_in_window': len(captured.captured_queries)}))
"""

SEED_PROBE = """
import json
import django
django.setup()
from social.models import SEED_CHANNELS
print(json.dumps({'seed': [list(pair) for pair in SEED_CHANNELS]}, ensure_ascii=False))
"""

CHECK_PROBE = """
import django
django.setup()
from django.core.management import call_command
call_command('check')
print('checks pass')
"""

CREATE_BARE_CHANNELS_TABLE = """
import json
import os
import django
django.setup()
from django.db import connection
with connection.cursor() as cursor:
    cursor.execute(
        'create table channels (name text primary key, label text not null)'
    )
print('ok')
"""

HTTP_PRELUDE = """
import html as entities
import json
import os
import re
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from tests._formfields import form_payload

OPERATOR = 'network-choices-tests-operator'

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')
ERRORLIST = re.compile(r'<ul class="errorlist[^"]*"[^>]*>(.*?)</ul>', re.S)
ITEM = re.compile(r'<li[^>]*>(.*?)</li>', re.S)
# The filter sidebar: one <details> per section, choices as (href, label).
SECTION = re.compile(r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', re.S)
CHOICE = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub(' ', fragment)).strip()


def rows_of(body):
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def errors_of(body):
    out = []
    for block in ERRORLIST.findall(body):
        for item in ITEM.findall(block):
            text = ' '.join(TAG.sub(' ', item).split())
            if text:
                out.append(text)
    return out


def sidebar_of(body):
    nav = body.split('<nav id="changelist-filter"', 1)[1].split('</nav>', 1)[0]
    return [
        {
            'title': title,
            'choices': [(entities.unescape(href), text_of(label)) for href, label in CHOICE.findall(section_html)],
        }
        for title, section_html in SECTION.findall(nav)
    ]


def network_options_of(body):
    \"\"\"The <option> labels of the form's `network` select, and the selected one.\"\"\"
    select = re.search(r'<select name="network"[^>]*>(.*?)</select>', body, re.S)
    if select is None:
        return None
    options = [text_of(label) for label in re.findall(r'<option[^>]*>(.*?)</option>', select.group(1), re.S)]
    selected = [text_of(label) for label in re.findall(r'<option[^>]*selected[^>]*>(.*?)</option>', select.group(1), re.S)]
    return {'options': options, 'selected': selected}


def cards_of(body):
    \"\"\"Every queue card's tag texts: one list per <article class="card...>.\"\"\"
    cards = []
    for chunk in body.split('<article class="card')[1:]:
        cards.append(
            [text_of(tag) for tag in re.findall(r'<span class="tag">(.*?)</span>', chunk.split('</article>')[0], re.S)]
        )
    return cards
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
if os.environ.get('PROBE_PATCH_STATIC_CHOICES') == '1':
    # The mutant: the pre-slice constant, patched onto the field, so the
    # rendered select is what `email` people were shown before this slice.
    from social.models import People
    People._meta.get_field('network')._choices = [
        ('linkedin', 'LinkedIn'), ('x', 'X'), ('reddit', 'Reddit'),
    ]
response = operator_client().get(reverse(os.environ['PROBE_ROUTE'], args=json.loads(os.environ.get('PROBE_ARGS', '[]'))))
body = response.content.decode('utf-8')
form_id = os.environ['PROBE_FORM_ID']
payload = form_payload(body, form_id) if f'id="{form_id}"' in body else None
print(json.dumps({
    'status': response.status_code,
    'network': network_options_of(body),
    'network_submitted': (payload or {}).get('network'),
    'payload_fields': sorted(payload) if payload else [],
}, ensure_ascii=False))
"""

RENDER_AND_POST = HTTP_PRELUDE + """
args = json.loads(os.environ.get('PROBE_ARGS', '[]'))
overrides = json.loads(os.environ['PROBE_OVERRIDES'])
if os.environ.get('PROBE_PATCH_STATIC_CHOICES') == '1':
    # The mutant: the pre-slice constant, patched onto the field. The change
    # form is built per request, so the POST that follows validates against
    # exactly this list.
    from social.models import People
    People._meta.get_field('network')._choices = [
        ('linkedin', 'LinkedIn'), ('x', 'X'), ('reddit', 'Reddit'),
    ]

client = operator_client()
url = reverse(os.environ['PROBE_ROUTE'], args=args)
page = client.get(url)
body = page.content.decode('utf-8')
payload = form_payload(body, os.environ['PROBE_FORM_ID'])
payload.update(overrides)
# A browser sends the name of the button the operator clicked, and no other.
payload['_save'] = 'Save'
response = client.post(url, payload)
after = response.content.decode('utf-8')
print(json.dumps({
    'get_status': page.status_code,
    'status': response.status_code,
    'location': response.headers.get('Location'),
    'errors': errors_of(after) if response.status_code == 200 else [],
    'network_after_post': network_options_of(after),
}, ensure_ascii=False))
"""

CHANGELIST_PROBE = HTTP_PRELUDE + """
route = os.environ['PROBE_ROUTE']
client = operator_client()


def page_of(response):
    body = response.content.decode('utf-8')
    filters = sidebar_of(body) if '<nav id="changelist-filter"' in body else []
    return {'status': response.status_code, 'rows': rows_of(body), 'filters': filters}


print(json.dumps({
    'plain': page_of(client.get(reverse(route))),
    'email': page_of(client.get(reverse(route) + '?network__exact=email')),
}, ensure_ascii=False))
"""

QUEUE_PROBE = HTTP_PRELUDE + """
response = operator_client().get(os.environ['PROBE_PATH'])
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'cards': cards_of(body),
}, ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='network-choices-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""


def _schema_seed_channels():
    """The (name, label) pairs `schema.sql` seeds `channels` with, read from the file."""
    schema = _db.SCHEMA_SQL.read_text(encoding='utf-8')
    block = schema.split('INSERT INTO channels (name, label) VALUES')[1].split(';')[0]
    return [list(pair) for pair in re.findall(r"\('([^']+)',\s*'([^']+)'\)", block)]


def _create_empty_database():
    """A reachable database with no tables at all, at its own URL."""
    admin_dsn = _db.probe_dsn()
    if admin_dsn is None:
        return None
    with _db.connect(admin_dsn) as admin:
        admin.execute(
            _db.pgsql.SQL('drop database if exists {} with (force)').format(
                _db.pgsql.Identifier(EMPTY_DB)
            )
        )
        admin.execute(
            _db.pgsql.SQL("create database {} encoding 'UTF8' template template0").format(
                _db.pgsql.Identifier(EMPTY_DB)
            )
        )
    return _db.swap_database(admin_dsn, EMPTY_DB)


def _drop_empty_database():
    admin_dsn = _db.probe_dsn()
    if admin_dsn is None:
        return
    with _db.connect(admin_dsn) as admin:
        admin.execute(
            _db.pgsql.SQL('drop database if exists {} with (force)').format(
                _db.pgsql.Identifier(EMPTY_DB)
            )
        )


database = None
empty_database_url = None


def setUpModule():
    global database, empty_database_url
    database = _db.scratch_database(SCRATCH_DB)
    empty_database_url = _create_empty_database()
    if database is None:
        return
    try:
        campaign = database.sql(
            'insert into campaigns (name) values (%s) returning id', (CAMPAIGN,)
        )[0]['id']
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s), (%s, %s, %s)',
            (ANNA, ANNA_NAME, 'email', BORIS, BORIS_NAME, 'linkedin'),
        )
        # The channel an operator adds as a row (`insert into channels`): the
        # vocabulary every fixture below exercises beyond the schema's seeds.
        database.sql('insert into channels (name, label) values (%s, %s)', (MASTODON, 'Mastodon'))
        # Explicit ids on the serial-keyed tables, so a test can name the row
        # it expects in the changelist: the drafts' and templates' `list_display`
        # starts with `id`, and their bodies are not columns.
        database.sql(
            """insert into templates (id, campaign_id, name, network, kind, body, status)
               values (%s, %s, %s, 'email', 'post', %s, 'waiting'),
                      (%s, %s, %s, 'mastodon', 'post', %s, 'waiting')""",
            (
                EMAIL_TEMPLATE_ID, campaign, EMAIL_TEMPLATE, 'an email template',
                MASTODON_TEMPLATE_ID, campaign, MASTODON_TEMPLATE, 'a mastodon template',
            ),
        )
        database.sql(
            """insert into drafts (id, network, kind, status, body)
               values (%s, 'email', 'post', 'waiting', %s),
                      (%s, 'mastodon', 'post', 'waiting', %s)""",
            (EMAIL_DRAFT_ID, EMAIL_DRAFT, MASTODON_DRAFT_ID, MASTODON_DRAFT),
        )
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text)
               values (%s, '2026-12-15 10:00', 'email', 'in', 'comment', 'an email reply'),
                      (%s, '2026-12-15 11:00', 'mastodon', 'in', 'comment', 'a mastodon reply')""",
            (EMAIL_INTERACTION, MASTODON_INTERACTION),
        )
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()
    if empty_database_url is not None:
        _drop_empty_database()


class AdminSurfacesReadTheTableTest(unittest.TestCase):
    """Forms, filters and queue cards, rendered against the scratch database."""

    @classmethod
    def setUpClass(cls):
        if database is None:
            raise unittest.SkipTest(_db.NO_DATABASE)
        cls.maxDiff = None

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def _network_filter(self, page):
        sections = [
            section for section in page['filters'] if section['title'] == 'network'
        ]
        self.assertEqual(
            len(sections), 1, f'the sidebar renders no network filter: {page["filters"]!r}'
        )
        return [tuple(choice) for choice in sections[0]['choices']]

    def test_the_person_change_form_shows_email_selected_and_saves_another_field(self):
        page = self.probe(
            RENDER_CHANGE_PAGE,
            PROBE_ROUTE='admin:social_people_change',
            PROBE_ARGS=json.dumps([ANNA]),
            PROBE_FORM_ID='people_form',
        )
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['network']['selected'], ['Email'])
        self.assertEqual(page['network_submitted'], 'email')
        self.assertIn('name', page['payload_fields'])
        self.assertIn('network', page['payload_fields'])

        saved = self.probe(
            RENDER_AND_POST,
            PROBE_ROUTE='admin:social_people_change',
            PROBE_ARGS=json.dumps([ANNA]),
            PROBE_FORM_ID='people_form',
            PROBE_OVERRIDES=json.dumps({'name': 'Anna Renamed'}),
        )
        self.assertEqual(saved['get_status'], 200)
        self.assertEqual(saved['status'], 302, saved['errors'])
        rows = database.sql('select id, name, network from people where id = %s', (ANNA,))
        self.assertEqual(rows[0]['name'], 'Anna Renamed')
        self.assertEqual(rows[0]['network'], 'email')

    def test_the_interaction_change_form_shows_mastodon_selected_and_saves(self):
        page = self.probe(
            RENDER_CHANGE_PAGE,
            PROBE_ROUTE='admin:social_interactions_change',
            PROBE_ARGS=json.dumps([MASTODON_INTERACTION]),
            PROBE_FORM_ID='interactions_form',
        )
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['network']['selected'], ['Mastodon'])
        self.assertEqual(page['network_submitted'], MASTODON)

        saved = self.probe(
            RENDER_AND_POST,
            PROBE_ROUTE='admin:social_interactions_change',
            PROBE_ARGS=json.dumps([MASTODON_INTERACTION]),
            PROBE_FORM_ID='interactions_form',
            PROBE_OVERRIDES=json.dumps({'text': 'a mastodon reply, revised'}),
        )
        self.assertEqual(saved['get_status'], 200)
        self.assertEqual(saved['status'], 302, saved['errors'])
        rows = database.sql(
            'select id, network, text from interactions where id = %s',
            (MASTODON_INTERACTION,),
        )
        self.assertEqual(rows[0]['network'], MASTODON)
        self.assertEqual(rows[0]['text'], 'a mastodon reply, revised')

    def test_the_people_add_form_lists_the_channels_the_table_carries(self):
        page = self.probe(
            RENDER_CHANGE_PAGE,
            PROBE_ROUTE='admin:social_people_add',
            PROBE_FORM_ID='people_form',
        )
        self.assertEqual(page['status'], 200)
        self.assertIn('Email', page['network']['options'])
        self.assertIn('Mastodon', page['network']['options'])
        self.assertIn('LinkedIn', page['network']['options'])

    def test_the_network_filter_on_every_admin_lists_the_table_and_narrows_to_it(self):
        # The identifying cell: `people` and `interactions` carry their own
        # text keys; a draft or a template names only its serial `id` (its
        # body is not a column).
        cases = [
            ('admin:social_people_changelist', ANNA),
            ('admin:social_templates_changelist', str(EMAIL_TEMPLATE_ID)),
            ('admin:social_drafts_changelist', str(EMAIL_DRAFT_ID)),
            ('admin:social_interactions_changelist', EMAIL_INTERACTION),
        ]
        for route, email_row_value in cases:
            with self.subTest(admin=route):
                page = self.probe(CHANGELIST_PROBE, PROBE_ROUTE=route)
                self.assertEqual(page['plain']['status'], 200)
                choices = self._network_filter(page['plain'])
                self.assertIn(('?network__exact=email', 'Email'), choices)
                self.assertIn(('?network__exact=mastodon', 'Mastodon'), choices)
                self.assertEqual(page['email']['status'], 200)
                narrowed = page['email']['rows']
                self.assertEqual(len(narrowed), 1, f'the email filter kept: {narrowed!r}')
                self.assertIn(email_row_value, narrowed[0], f'the email row of {route}')
                self.assertNotIn('mastodon', page['email']['rows'][0])

    def test_the_queue_cards_show_the_channels_label_not_the_raw_name(self):
        page = self.probe(QUEUE_PROBE, PROBE_PATH='/queue/')
        self.assertEqual(page['status'], 200)
        self.assertEqual(len(page['cards']), 2, 'both waiting drafts are cards')
        self.assertEqual(
            [card[0] for card in page['cards']], ['Email', 'Mastodon'],
            'the first tag of a queue card is the channel label',
        )

    def test_the_queue_templates_cards_show_the_channels_label(self):
        page = self.probe(QUEUE_PROBE, PROBE_PATH='/queue/templates/')
        self.assertEqual(page['status'], 200)
        self.assertEqual(len(page['cards']), 2, 'both waiting templates are cards')
        tags = {tag for card in page['cards'] for tag in card}
        self.assertIn('Email', tags)
        self.assertIn('Mastodon', tags)

    def test_the_form_refuses_a_network_value_no_channel_carries(self):
        saved = self.probe(
            RENDER_AND_POST,
            PROBE_ROUTE='admin:social_people_change',
            PROBE_ARGS=json.dumps([ANNA]),
            PROBE_FORM_ID='people_form',
            PROBE_OVERRIDES=json.dumps({'name': 'Anna Renamed', 'network': 'bebo'}),
        )
        self.assertEqual(saved['get_status'], 200)
        self.assertEqual(saved['status'], 200, 'the form is re-rendered, not saved')
        self.assertTrue(
            any('Select a valid choice' in error for error in saved['errors']),
            saved['errors'],
        )
        rows = database.sql('select name, network from people where id = %s', (ANNA,))
        self.assertEqual(rows[0]['network'], 'email')

    def test_with_the_pre_slice_static_choices_the_email_person_cannot_be_saved(self):
        """The regression this slice guards: the static three-item list refuses `email`.

        `PROBE_PATCH_STATIC_CHOICES` swaps the field's choices for the old
        constant before the POST, so the form is exactly what `email` people
        faced before this slice: its select offers no Email option, therefore
        nothing is selected and the submit carries no network at all — the
        save is refused and the row is unchanged. A revert of
        `network_choices` to a constant would bring this failure back.
        """
        before = database.sql('select name, network from people where id = %s', (ANNA,))
        # Tests in this class run in name order and an earlier one saved the
        # person, so "unchanged" is measured against the row as it stood here.
        saved = self.probe(
            RENDER_AND_POST,
            PROBE_ROUTE='admin:social_people_change',
            PROBE_ARGS=json.dumps([ANNA]),
            PROBE_FORM_ID='people_form',
            PROBE_OVERRIDES=json.dumps({'name': 'Anna Mutant'}),
            PROBE_PATCH_STATIC_CHOICES='1',
        )
        self.assertEqual(saved['get_status'], 200)
        self.assertEqual(saved['status'], 200, 'the form is re-rendered, not saved')
        self.assertTrue(saved['errors'], 'the save is refused with a form error')
        self.assertIn('LinkedIn', saved['network_after_post']['options'])
        self.assertNotIn('Email', saved['network_after_post']['options'])
        self.assertNotIn('Mastodon', saved['network_after_post']['options'])
        self.assertEqual(
            saved['network_after_post']['selected'],
            ['---------'],
            'the blank placeholder is what the refused form points at',
        )
        rows = database.sql('select name, network from people where id = %s', (ANNA,))
        self.assertEqual(rows, before, 'the refused POST wrote nothing')

    def test_with_the_pre_slice_static_choices_the_form_shows_the_email_person_no_selection(self):
        """The same mutant, at render: the select cannot carry the person's network."""
        page = self.probe(
            RENDER_CHANGE_PAGE,
            PROBE_ROUTE='admin:social_people_change',
            PROBE_ARGS=json.dumps([ANNA]),
            PROBE_FORM_ID='people_form',
            PROBE_PATCH_STATIC_CHOICES='1',
        )
        self.assertEqual(page['status'], 200)
        self.assertNotIn('Email', page['network']['options'])
        self.assertEqual(page['network']['selected'], [], 'nothing is selected')
        # What the page would submit untouched: its first option — the reason
        # an unchanged-form save rewrote the network rather than refusing
        # silently. The refused-save mutant test pins what actually comes back.
        self.assertNotEqual(page['network_submitted'], 'email')


class CacheWindowTest(unittest.TestCase):
    """One read per window: the property that keeps a changelist off per-row reads."""

    @classmethod
    def setUpClass(cls):
        if database is None:
            raise unittest.SkipTest(_db.NO_DATABASE)

    def test_a_second_evaluation_inside_the_window_costs_no_statement(self):
        result = run_probe(BURST_PROBE, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['queries_in_window'], 0)


class ChoiceContentTest(unittest.TestCase):
    """The callable's answer against the scratch database, before any mutation."""

    @classmethod
    def setUpClass(cls):
        if database is None:
            raise unittest.SkipTest(_db.NO_DATABASE)
        result = run_probe(CHOICES_PROBE, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        assert result.returncode == 0, result.stderr
        cls.choices = json.loads(result.stdout)

    def test_the_choices_are_the_channels_rows_in_the_pinned_name_order(self):
        self.assertEqual(self.choices['read'], TABLE_ORDER)
        # All four fields' own iterators returned the same answer in the same
        # probe run.
        for name in ('People', 'Templates', 'Drafts', 'Interactions'):
            with self.subTest(field=name):
                self.assertEqual(self.choices['fields'][name], self.choices['read'])

    def test_all_four_network_fields_read_the_same_callable_and_do_so_lazily(self):
        # `field.choices` is Django's CallableChoiceIterator around the
        # callable; a frozen list would be a regression to the pre-slice
        # constant under a new name, and each field must name the same one.
        probe = run_probe(
            """
import json
import os
import django
django.setup()
from django.utils.choices import CallableChoiceIterator
from social.models import Drafts, Interactions, People, Templates

answer = {}
for model in (People, Templates, Drafts, Interactions):
    field = model._meta.get_field('network')
    answer[model._meta.object_name] = [
        field.choices.func.__name__,
        isinstance(field.choices, CallableChoiceIterator),
    ]
print(json.dumps(answer))
""",
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(probe.returncode, 0, probe.stderr)
        self.assertEqual(
            json.loads(probe.stdout),
            {name: ['network_choices', True] for name in ('People', 'Templates', 'Drafts', 'Interactions')},
        )


class VocabularyMovesWithTheTableTest(unittest.TestCase):
    """A channel inserted while the process runs is in the next window's answer."""

    @classmethod
    def setUpClass(cls):
        if database is None:
            raise unittest.SkipTest(_db.NO_DATABASE)

    def test_a_channel_added_while_running_is_seen_on_the_next_evaluation(self):
        result = run_probe(
            CHOICES_PROBE,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_INSERT_CHANNEL='bebo',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        answer = json.loads(result.stdout)
        self.assertEqual(answer['read'], TABLE_ORDER, 'the read before the insert')
        self.assertEqual(
            answer['after'],
            _name_order([['bebo', 'Bebo']] + TABLE_ORDER),
            'the same callable re-reads the table on the next evaluation',
        )


class DegradesToTheSeededChannelsTest(unittest.TestCase):
    """The callable with no database to read: seeds, never a raise."""

    def test_a_database_url_reaching_no_database_degrades_to_the_seeded_channels(self):
        # The probe environment's own DUMMY_DATABASE_URL: a server that answers
        # with an authentication failure. `django.setup()` alone reaches here
        # too — this is the shape tests/_probe.py runs under.
        result = run_probe(CHOICES_PROBE, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['read'], SEED_PAIRS)

    def test_a_port_with_no_server_on_it_degrades_to_the_seeded_channels(self):
        result = run_probe(
            CHOICES_PROBE,
            DATABASE_URL='postgres://probe:probe@127.0.0.1:1/scout_test',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['read'], SEED_PAIRS)

    def test_a_reachable_database_without_the_channels_table_degrades_to_the_seeds(self):
        if empty_database_url is None:
            self.skipTest(_db.NO_DATABASE)
        result = run_probe(CHOICES_PROBE, DATABASE_URL=empty_database_url, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['read'], SEED_PAIRS)

    def test_an_answered_but_empty_channels_table_reads_as_an_empty_vocabulary(self):
        if empty_database_url is None:
            self.skipTest(_db.NO_DATABASE)
        result = run_probe(
            CREATE_BARE_CHANNELS_TABLE,
            DATABASE_URL=empty_database_url,
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        result = run_probe(CHOICES_PROBE, DATABASE_URL=empty_database_url, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['read'], [])


class CheckTimeSafetyTest(unittest.TestCase):
    """Every `manage.py` command iterates the choices; none may raise on them."""

    def test_manage_py_check_is_green_with_a_database_url_reaching_no_database(self):
        result = run_probe(CHECK_PROBE, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn('checks pass', result.stdout)

    def test_the_fallback_is_exactly_the_channels_seed_of_schema_sql(self):
        # Drift guard: the fallback list and the file it claims to mirror must
        # name the same four pairs, so a seed change in schema.sql cannot
        # silently leave a stale fallback behind.
        result = run_probe(SEED_PROBE, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['seed'], _schema_seed_channels())
        self.assertEqual(_schema_seed_channels(), SEED_PAIRS)
