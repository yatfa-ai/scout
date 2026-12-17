"""A person's change page says what happened with them, in which campaign.

The roadmap's headline question is "what happened with this person, in which
campaign?" and until this slice the page an operator opens to ask it —
`/admin/social/people/<id>/change/` — showed only the person's own form
fields. The answer lives in two other tables: `drafts.target_person` (a real
foreign key) and `interactions.person` (plain `text` in `schema.sql`, no
relation to lean on, so no inline is possible). `PeopleAdmin.history` renders
both as read-only tables under the form, and a third, **Contact points**, for the
channels the person can be reached on (`contact_points.person`, a real foreign
key), so one human on LinkedIn and email reads as one page.

Eleven claims, each the behaviour rather than a configuration tuple:

  1. the change page names **both campaigns** and **both directions** for the
     person, and none of another person's rows — Ann reads Alpha (a sent
     direct message) and Beta (a waiting comment) in `Drafts`, Alpha and Beta
     in `Messages` with both directions, while Bob's draft and Bob's message
     appear nowhere on her page; a reply that names no draft but inherits its
     parent's campaign, and an imported past contact, read their campaign off
     the message's own `campaign_id`;
  2. the stamp column is **sent-or-created**: a sent draft shows when it went
     out, an unsent one shows when it was written;
  3. a draft written before campaigns existed renders the admin's empty marker
     in the campaign column, without error;
  4. markup in a message text reaches the page **escaped** — every cell is
     free-form operator text;
  5. each table is capped at `HISTORY_LIMIT` rows and says how many more there
     are, so a truncated table never reads as a complete one;
  6. the page costs the **same queries** at three rows and at sixty: the two
     `select_related('campaign')` on each queryset is what keeps the campaign
     columns off the per-row path, and a page of rows that all name a campaign
     is what makes its absence measurable;
  7. the **add form** carries no history row — there is no person yet to
     describe, and without the guard Django renders the field over an unsaved
     instance (empty tables above the key the operator is still typing);
  8. a person with no history at all still renders all three tables, saying `none`;
  9. the **Contact points** table shows the person's own channel, address,
     status and note — an email and a LinkedIn contact point, one of them
     bounced with a reason — and none of another person's;
 10. markup in a contact point's address or status reason reaches the page
     **escaped**;
 11. the contact points table is capped at `HISTORY_LIMIT` rows and says how
     many more there are (claims 5 and 6 above cover all three tables: the
     cost claim pins the figure, 9 statements, at three rows and at sixty).

Two halves, the convention of the sibling modules:

  1. metadata, no database — which form each readonly field reaches, read out
     of `admin.site._registry` in a probe subprocess (`django.setup()` needs no
     Postgres). This is where the frozen primary key is checked too: the
     history row is appended *on top of* `FrozenPrimaryKeyAdmin`'s answer, and
     a `get_readonly_fields` that replaced it would quietly un-freeze the key.
  2. rendered pages, against a scratch database built from `schema.sql` by
     `tests/_db.py`. With no reachable Postgres these skip honestly and the
     suite stays green.

⚠️ Claims about CONTENT are asserted on extracted CELLS, never on the page
text: the person's own name and every `__str__` of every related row ride the
page in breadcrumbs, option labels and `aria-label`s, so grepping the HTML for
a campaign name would pass while the name sat in no visible column — the false
pass `tests/test_admin_read_surface.py` is built to rule out. The escaping
claim is the one exception and is asserted on the raw block instead, because a
text extractor unescapes exactly what the claim is about.

Mutant checks, each run by hand against this module (revert the mutation
afterwards):

  * **guard removed** (`history` offered on the add form too): claim 7 fails —
    the add page grows a `History` row over empty tables — and the
    existing `tests/test_admin_primary_key_frozen.py` example
    `test_the_add_form_still_asks_for_the_key` fails with it (for `People`),
    because that pin is the exact regression the guard prevents;
  * **`select_related` removed** from either queryset: claim 6 fails
    (one query per draft and per message that names a campaign), and claims
    1–5 still pass, which is why a
    cost claim needs its own example;
  * **escape removed** (the tables built by hand instead of through
    `format_html_join`): claim 4 fails — the `<em>` reaches the page as
    markup — and claim 1 fails with it, because the text extractor then strips
    the live tag and the cell loses the markup the fixture stored. The
    remaining claims still pass, which is why escaping needs its own example:
    to a text extraction the two renderings differ only by a tag.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_person_history_test_{os.getpid()}'

OPERATOR = 'person-history-tests-operator'

# --- the fixture -----------------------------------------------------------

ANNA = 'li:anna'
ANNA_NAME = 'Anna Petrova'
BORIS = 'li:boris'
BORIS_NAME = 'Boris Smirnov'
# A person nothing was ever written to: the empty branch of every table.
CAROL = 'li:carol'
CAROL_NAME = 'Carol Ivers'

ALPHA = 'Alpha'
BETA = 'Beta'

# Ann's three drafts, in the order `-created_at` puts them: the campaign-less
# one is the newest, so it leads the table.
D_ALPHA_BODY = 'a direct message about the launch'
D_BETA_BODY = 'a comment on their post'
D_NONE_BODY = 'written before campaigns existed'

# Ann's three messages, in the order `-ts` puts them.
I_OUT_TEXT = 'hello from us about the launch'
I_IN_TEXT = 'a reply from ann about the comment'
# Carries markup, so the escaping claim has something to lose.
I_MARKUP_TEXT = 'markup <em>scout-137</em> marker'
# A reply that names no draft but answers our Alpha message, and an imported
# past contact filed under Beta: both name a campaign through the message's own
# `campaign_id`, which no draft is needed to carry.
I_REPLY_TEXT = 'a reply that inherits its parent campaign'
I_IMPORTED_TEXT = 'an imported past contact, filed under a campaign'

# Bob's rows. Deliberately not words that appear anywhere in Ann's page: the
# absence claim is a substring test against the whole rendered block, and a
# seed word shared with a legitimate row would make it fail (or pass) for the
# wrong reason.
D_BOB_BODY = 'zz-bob-draft-4417'
I_BOB_TEXT = 'zz-bob-message-4417'

# The volume rows: enough to push every table past `HISTORY_LIMIT`.
VOLUME = 57  # 3 fixture rows + 57 = 60 = 50 shown + 10 more
VOLUME_DRAFT_PREFIX = 'zz-volume-draft-'
VOLUME_MESSAGE_PREFIX = 'zz-volume-message-'
VOLUME_CONTACT_PREFIX = 'zz-volume-contact-'

# Ann's two contact points (filed in this order, so `id` order is this order)
# and Bob's one. Addresses that appear nowhere else on Ann's page, so the
# absence claim for Bob's row is not satisfied or broken by a shared word.
CP_EMAIL_ADDRESS = 'anna.petrova@example.test'
CP_LINKEDIN_ADDRESS = 'https://www.linkedin.com/in/anna-petrova-4417'
CP_LINKEDIN_REASON = 'connection request bounced: profile moved'
CP_BORIS_ADDRESS = 'zz-boris-contact-4417@example.test'
CP_MARKUP_ADDRESS = 'x<em>scout-382</em>@example.test'
CP_MARKUP_REASON = 'reason <b>scout-382</b> marker'

# --- probes ----------------------------------------------------------------

# A request complete enough to ask an admin which readonly fields a form
# offers, with no database: both `has_perm` and `has_perms` are consulted while
# Django decides whether a related field gets its "add another" control, and
# `request=None` raises instead.
READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import People


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True

    def has_perms(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()
model_admin = admin.site._registry[People]
# An unsaved instance is enough to select the change form: `get_fieldsets`
# branches on `obj is None`, and nothing here touches a row.
unsaved = People(id='li:nobody')
print(json.dumps({
    'readonly_on_add': list(model_admin.get_readonly_fields(request, None)),
    'readonly_on_change': list(model_admin.get_readonly_fields(request, unsaved)),
    'change_fieldset_fields': [
        name
        for _, options in model_admin.get_fieldsets(request, unsaved)
        for name in options['fields']
    ],
}))
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS,
# which the settings deliberately keep to the two loopback names.
HTTP_PRELUDE = """
import json
import os
import re
import html as entities
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from tests._formfields import readonly_values

OPERATOR = 'person-history-tests-operator'

TAG = re.compile(r'<[^>]+>')
TABLE = re.compile(r'<table class="scout-history-table">(.*?)</table>', re.S)
CAPTION = re.compile(r'<caption>(.*?)</caption>', re.S)
TH = re.compile(r'<th>(.*?)</th>', re.S)
TR = re.compile(r'<tr>(.*?)</tr>', re.S)
TD = re.compile(r'<td[^>]*>(.*?)</td>', re.S)
MORE = re.compile(r'<p class="scout-history-more">(.*?)</p>', re.S)


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub('', fragment)).strip()


def history_block(body):
    # The history is one readonly field, so Django wraps the whole of it in a
    # single `<div class="readonly">`; that is the block every claim reads.
    start = body.find('<div class="readonly"><div class="scout-history">')
    if start < 0:
        return None
    return body[start:body.find('</div></div>', start)]


def tables_of(block):
    tables = []
    starts = []
    for match in TABLE.finditer(block):
        markup = match.group(1)
        caption = CAPTION.search(markup)
        tables.append({
            'caption': text_of(caption.group(1)) if caption else None,
            'head': [text_of(cell) for cell in TH.findall(markup)],
            'rows': [
                [text_of(cell) for cell in TD.findall(row)]
                for row in TR.findall(markup.split('</thead>')[1])
            ],
            'more': None,
        })
        starts.append(match.start())
    # The "N more" line is a `<p>` under its table, never a row of it.
    for match in MORE.finditer(block):
        owner = None
        for start, table in zip(starts, tables):
            if start < match.start():
                owner = table
        if owner is not None:
            owner['more'] = text_of(match.group(1))
    return tables
"""

RENDER_HISTORY = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_people_change', args=[os.environ['PROBE_PERSON']])
)
body = response.content.decode('utf-8')
block = history_block(body)
print(json.dumps({
    'status': response.status_code,
    'block': block,
    'tables': tables_of(block) if block else [],
}, ensure_ascii=False))
"""

# The admin's own rendering of each draft's two candidate stamps, read off the
# rows rather than off the page: the claim is about WHICH stamp the column
# picks, so both candidates are compared with the page's own formatter and not
# with a hand-written date.
DRAFT_STAMPS = """
import json
import os
import django
django.setup()
from django.contrib.admin.utils import display_for_value
from social.models import Drafts

print(json.dumps([
    {
        'id': draft.id,
        'sent': display_for_value(draft.sent_at, '-'),
        'created': display_for_value(draft.created_at, '-'),
    }
    for draft in Drafts.objects.filter(target_person=os.environ['PROBE_PERSON']).order_by('id')
], ensure_ascii=False))
"""

# The statements one person change-page request costs, after a warm-up request:
# the session and user lookups are the same at both volumes, so what is left to
# vary with the page is the history's own work.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_people_change', args=[os.environ['PROBE_PERSON']])
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
block = history_block(response.content.decode('utf-8'))
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'tables': tables_of(block) if block else [],
}, ensure_ascii=False))
"""

RENDER_ADD = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_people_add'))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'readonly': readonly_values(body),
    'history_block': history_block(body),
}, ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='person-history-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- scratch database lifecycle -------------------------------------------

database = None
alpha_id = None
beta_id = None
alpha_draft_id = None
beta_draft_id = None
none_draft_id = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded from schema.sql.
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        _reseed()
        # Positive control on the harness itself: without it an empty or
        # half-loaded database would let the examples below pass for the wrong
        # reason.
        for table in ('people', 'campaigns', 'drafts', 'interactions'):
            assert table in database.tables(), f'schema.sql did not load {table}'
        assert [row['id'] for row in _people()] == [ANNA, BORIS, CAROL]
        assert [row['id'] for row in _drafts()] == [
            alpha_draft_id,
            beta_draft_id,
            none_draft_id,
        ]
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _reseed():
    """The fixture as every example expects to find it.

    Rebuilt rather than patched back up: the volume examples add rows under
    their own keys, so "undo the rows I changed" cannot describe what a page
    rendered over them.
    """
    global alpha_id, beta_id, alpha_draft_id, beta_draft_id, none_draft_id
    # Referencing tables first; none of `schema.sql`'s `REFERENCES` clauses
    # carries an `ON DELETE`, so the order is the database's requirement.
    for table in (
        'questions',
        'leads',
        'interactions',
        'drafts',
        'contact_points',
        'ledger',
        'people',
        'campaigns',
    ):
        database.sql(f'delete from {table}')

    for person_id, name in ((ANNA, ANNA_NAME), (BORIS, BORIS_NAME), (CAROL, CAROL_NAME)):
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, 'linkedin'),
        )

    alpha_id = database.sql(
        'insert into campaigns (name) values (%s) returning id', (ALPHA,)
    )[0]['id']
    beta_id = database.sql(
        'insert into campaigns (name) values (%s) returning id', (BETA,)
    )[0]['id']

    # `created_at` is written by hand rather than left to `DEFAULT now()`: the
    # table's order is `-created_at`, and the three stamps must differ by days
    # rather than by the microseconds three inserts happen to take.
    alpha_draft_id = database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body,
                              created_at, sent_at)
           values ('linkedin', 'dm', 'sent', %s, %s, %s, '2026-11-01 10:00', '2026-11-20 10:00')
           returning id""",
        (ANNA, alpha_id, D_ALPHA_BODY),
    )[0]['id']
    beta_draft_id = database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body,
                              created_at)
           values ('linkedin', 'comment', 'waiting', %s, %s, %s, '2026-11-02 10:00')
           returning id""",
        (ANNA, beta_id, D_BETA_BODY),
    )[0]['id']
    none_draft_id = database.sql(
        """insert into drafts (network, kind, status, target_person, body, created_at)
           values ('linkedin', 'reply', 'waiting', %s, %s, '2026-11-03 10:00')
           returning id""",
        (ANNA, D_NONE_BODY),
    )[0]['id']

    # Bob's draft: under Beta, so the campaign column alone cannot tell his row
    # from Ann's — the page must be scoped by person, not by campaign.
    database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body,
                              created_at)
           values ('linkedin', 'connect', 'waiting', %s, %s, %s, '2026-11-05 10:00')""",
        (BORIS, beta_id, D_BOB_BODY),
    )

    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, draft_id,
                                     campaign_id, text)
           values ('i-anna-out', '2026-11-20 10:05', 'linkedin', 'out', 'dm', %s, %s, %s, %s)""",
        (ANNA, alpha_draft_id, alpha_id, I_OUT_TEXT),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, draft_id,
                                     campaign_id, text)
           values ('i-anna-in', '2026-11-21 09:00', 'linkedin', 'in', 'reply', %s, %s, %s, %s)""",
        (ANNA, beta_draft_id, beta_id, I_IN_TEXT),
    )
    # The two rows that have NO draft and still name a campaign, the point of
    # `interactions.campaign_id`: a reply that answers our Alpha message (it
    # inherits Alpha, as `soc inbound --reply-to` writes it) and an imported
    # past contact filed under Beta (`campaign` in interactions.jsonl).
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, in_reply_to,
                                     campaign_id, text)
           values ('i-anna-reply', '2026-11-23 09:00', 'linkedin', 'in', 'reply', %s,
                   'i-anna-out', %s, %s)""",
        (ANNA, alpha_id, I_REPLY_TEXT),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, campaign_id, text)
           values ('i-anna-imported', '2026-10-01 09:00', 'linkedin', 'out', 'comment', %s, %s, %s)""",
        (ANNA, beta_id, I_IMPORTED_TEXT),
    )
    # No draft and no parent: an unlinked inbound reply is the shape that
    # honestly names no campaign.
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text)
           values ('i-anna-markup', '2026-11-22 09:00', 'linkedin', 'in', 'reply', %s, %s)""",
        (ANNA, I_MARKUP_TEXT),
    )
    database.sql(
        """insert into contact_points (person, channel, address, status, status_reason)
           values (%s, 'email', %s, 'active', null)""",
        (ANNA, CP_EMAIL_ADDRESS),
    )
    database.sql(
        """insert into contact_points (person, channel, address, status, status_reason)
           values (%s, 'linkedin', %s, 'bounced', %s)""",
        (ANNA, CP_LINKEDIN_ADDRESS, CP_LINKEDIN_REASON),
    )
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, 'email', %s, 'active')""",
        (BORIS, CP_BORIS_ADDRESS),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text)
           values ('i-boris-in', '2026-11-21 12:00', 'linkedin', 'in', 'reply', %s, %s)""",
        (BORIS, I_BOB_TEXT),
    )


def _add_volume_rows(volume):
    """`volume` more drafts and `volume` more messages, all for Ann.

    ⚠️ Every volume row POPULATES the foreign key its column resolves — each
    draft names Alpha, each message names a draft that has a campaign. A row
    with a null one costs no per-row query, so seeding them empty would fill
    the measured page with cheap rows and the cost example would pass over a
    live N+1 (the warning `tests/test_admin_read_surface.py` carries on its own
    bulk helper).

    Dated before the fixture rows, so the fixture stays at the top of every
    table and the volume rows sit behind it.
    """
    database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body,
                              sent_at, created_at)
           select 'linkedin', 'dm', 'sent', %s, %s, %s || g,
                  '2026-09-01 10:00', '2026-10-01 10:00'::timestamptz + (g * interval '1 minute')
           from generate_series(1, %s) g""",
        (ANNA, alpha_id, VOLUME_DRAFT_PREFIX, volume),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text, draft_id,
                                     campaign_id)
           select %s || g, '2026-09-01 10:00', 'linkedin', 'out', 'dm', %s,
                  %s || g, %s, %s
           from generate_series(1, %s) g""",
        (VOLUME_MESSAGE_PREFIX, ANNA, VOLUME_MESSAGE_PREFIX, alpha_draft_id, alpha_id, volume),
    )


def _add_volume_contact_points(volume):
    """`volume` more contact points for Ann, each with a status reason.

    Reasons are populated for the same reason the other volume rows populate
    their foreign keys: a page of identical cheap rows would let the cost claim
    pass over a per-row cost it could not see.
    """
    database.sql(
        """insert into contact_points (person, channel, address, status, status_reason)
           select %s, 'email', %s || g || '@example.test', 'bounced', 'zz-volume-reason ' || g
           from generate_series(1, %s) g""",
        (ANNA, VOLUME_CONTACT_PREFIX, volume),
    )


def _remove_volume_rows():
    database.sql(
        'delete from contact_points where address like %s', (f'{VOLUME_CONTACT_PREFIX}%',)
    )
    database.sql('delete from interactions where id like %s', (f'{VOLUME_MESSAGE_PREFIX}%',))
    # `drafts.id` is a `bigserial`, so these rows are found by their body.
    database.sql('delete from drafts where body like %s', (f'{VOLUME_DRAFT_PREFIX}%',))


def _people():
    return database.sql('select id from people order by id')


def _drafts():
    return database.sql(
        'select id from drafts where target_person = %s order by id', (ANNA,)
    )


# --- the metadata half -----------------------------------------------------


class HistoryDeclarationTest(unittest.TestCase):
    """No database: which form the history row reaches."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_add_form_offers_no_history_row(self):
        # There is no person yet to describe: Django renders a readonly field
        # over an unsaved instance, so without the guard the add form would
        # grow empty tables above the key the operator is still typing.
        self.assertEqual(
            self.declared['readonly_on_add'],
            [],
            'the add form must not offer the history row',
        )

    def test_the_change_form_offers_history_and_keeps_the_key_frozen(self):
        readonly = self.declared['readonly_on_change']
        self.assertIn(
            'id',
            readonly,
            'the history row is appended ON TOP OF the frozen key; a '
            '`get_readonly_fields` that replaced the mixin would un-freeze it',
        )
        self.assertIn('history', readonly, 'the change form must offer the history row')
        # Offered and laid out: a readonly field renders only when `fields` /
        # `fieldsets` names it, which `get_fields` derives from this list.
        self.assertIn('history', self.declared['change_fieldset_fields'])


# --- the rendered half -----------------------------------------------------


class HistoryTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, reseed after each example."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def tearDown(self):
        if database is not None:
            _reseed()

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def history(self, person=ANNA):
        page = self.probe(RENDER_HISTORY, PROBE_PERSON=person)
        self.assertEqual(page['status'], 200, f'the {person} change page must render')
        self.assertIsNotNone(
            page['block'], 'the change page renders no history block'
        )
        return page


class PersonHistoryTest(HistoryTestCase):
    def test_the_page_names_both_campaigns_and_both_directions_and_only_this_person(self):
        page = self.history()
        drafts, messages, contact_points = page['tables']

        self.assertEqual(drafts['caption'], 'Drafts')
        self.assertEqual(drafts['head'], ['campaign', 'type', 'status', 'sent or created'])
        self.assertEqual(
            [row[:3] for row in drafts['rows']],
            [
                # Newest first, exactly as `DraftsAdmin` orders them.
                ['-', 'reply', 'awaiting decision'],
                ['Beta', 'comment', 'awaiting decision'],
                ['Alpha', 'direct message', 'sent'],
            ],
        )

        self.assertEqual(messages['caption'], 'Messages')
        self.assertEqual(messages['head'], ['when', 'direction', 'campaign', 'text'])
        self.assertEqual(
            messages['rows'],
            [
                ['2026-11-23 09:00', 'to us', 'Alpha', I_REPLY_TEXT],
                ['2026-11-22 09:00', 'to us', '-', I_MARKUP_TEXT],
                ['2026-11-21 09:00', 'to us', 'Beta', I_IN_TEXT],
                ['2026-11-20 10:05', 'from us', 'Alpha', I_OUT_TEXT],
                ['2026-10-01 09:00', 'from us', 'Beta', I_IMPORTED_TEXT],
            ],
        )

        self.assertEqual(contact_points['caption'], 'Contact points')
        self.assertEqual(contact_points['head'], ['channel', 'address', 'status', 'note'])
        self.assertEqual(
            contact_points['rows'],
            [
                # The order they were filed in (`id`), a bounced one carrying its reason
                # and an active one with none, which reads as the admin's empty marker.
                ['email', CP_EMAIL_ADDRESS, 'active', '-'],
                ['linkedin', CP_LINKEDIN_ADDRESS, 'bounced', CP_LINKEDIN_REASON],
            ],
        )
        self.assertIsNone(contact_points['more'])

        # Nothing of Bob's: not his message text, not his draft, not his name.
        # `Drafts` carries no body column, so his draft is ruled out by the
        # table being exactly Ann's three rows above rather than by a grep.
        self.assertNotIn(I_BOB_TEXT, page['block'])
        self.assertNotIn(BORIS_NAME, page['block'])
        self.assertNotIn(CP_BORIS_ADDRESS, page['block'])

    def test_a_sent_draft_shows_when_it_went_out_and_an_unsent_one_when_it_was_written(self):
        page = self.history()
        shown = page['tables'][0]['rows']
        stamps = {row['id']: row for row in self.probe(DRAFT_STAMPS, PROBE_PERSON=ANNA)}

        self.assertEqual(
            shown[2][3],
            stamps[alpha_draft_id]['sent'],
            'a sent draft must show its send time',
        )
        self.assertNotEqual(
            shown[2][3],
            stamps[alpha_draft_id]['created'],
            'the send time and the creation time are different instants; the column '
            'must not be reading the wrong one',
        )
        self.assertEqual(
            shown[1][3],
            stamps[beta_draft_id]['created'],
            'an unsent draft must show when it was written',
        )
        self.assertEqual(shown[0][3], stamps[none_draft_id]['created'])

    def test_a_draft_written_before_campaigns_existed_renders_the_empty_marker(self):
        page = self.history()
        self.assertEqual(
            page['tables'][0]['rows'][0][0],
            '-',
            'a draft with no campaign must render the empty marker, not an error',
        )

    def test_markup_in_a_message_is_escaped(self):
        page = self.history()
        block = page['block']
        self.assertIn(
            'markup &lt;em&gt;scout-137&lt;/em&gt; marker',
            block,
            'the stored markup must reach the page as text',
        )
        self.assertNotIn(
            '<em>scout-137</em>',
            block,
            'the stored markup must not reach the page as markup',
        )

    def test_markup_in_a_contact_point_address_and_reason_is_escaped(self):
        database.sql(
            """insert into contact_points (person, channel, address, status, status_reason)
               values (%s, 'email', %s, 'bounced', %s)""",
            (ANNA, CP_MARKUP_ADDRESS, CP_MARKUP_REASON),
        )
        page = self.history()
        block = page['block']
        self.assertIn('x&lt;em&gt;scout-382&lt;/em&gt;@example.test', block)
        self.assertIn('reason &lt;b&gt;scout-382&lt;/b&gt; marker', block)
        self.assertNotIn('<em>scout-382</em>', block)
        self.assertNotIn('<b>scout-382</b>', block)
        # Read back through the extractor too: the cells hold the stored text verbatim.
        self.assertEqual(
            page['tables'][2]['rows'][-1],
            ['email', CP_MARKUP_ADDRESS, 'bounced', CP_MARKUP_REASON],
        )

    def test_each_table_shows_50_rows_and_says_how_many_more(self):
        _add_volume_rows(VOLUME)
        _add_volume_contact_points(VOLUME)
        page = self.history()
        drafts, messages, contact_points = page['tables']

        self.assertEqual(len(drafts['rows']), 50)
        self.assertEqual(drafts['more'], '10 more')
        self.assertEqual(len(messages['rows']), 50)
        # Ann has five fixture messages (a send, a reply carrying a draft, an
        # unlinked reply, a reply that inherited its parent's campaign and an
        # imported past contact), against three drafts, so the messages cut is
        # 5 + VOLUME - 50 while the drafts cut stays 10.
        self.assertEqual(messages['more'], f'{5 + VOLUME - 50} more')
        # Two fixture contact points plus the volume.
        self.assertEqual(len(contact_points['rows']), 50)
        self.assertEqual(contact_points['more'], f'{2 + VOLUME - 50} more')
        # Oldest first: the cap cuts the newest, so the fixture's own two lead.
        self.assertEqual(contact_points['rows'][0][1], CP_EMAIL_ADDRESS)
        self.assertEqual(contact_points['rows'][1][1], CP_LINKEDIN_ADDRESS)

    def test_the_page_costs_the_same_queries_at_three_rows_and_at_sixty(self):
        before = self.probe(QUERY_COUNT, PROBE_PERSON=ANNA)
        _add_volume_rows(VOLUME)
        _add_volume_contact_points(VOLUME)
        try:
            after = self.probe(QUERY_COUNT, PROBE_PERSON=ANNA)
        finally:
            _remove_volume_rows()

        self.assertEqual(after['status'], 200)
        # Positive control: the volume really did reach the page, so an equal
        # query count is a statement about the page and not about an insert
        # that silently did nothing.
        self.assertEqual(len(after['tables'][0]['rows']), 50)
        self.assertEqual(
            after['tables'][0]['more'],
            '10 more',
            'the measured page must be a full one, cut at the cap',
        )
        self.assertEqual(
            after['tables'][2]['more'],
            f'{2 + VOLUME - 50} more',
            'the contact points table must be a full page too',
        )
        # The old figure was 7; each table adds one count and one
        # page, and there is exactly one more table, so exactly two more.
        self.assertEqual(
            before['queries'],
            9,
            'the page costs the session, the user, the person and a count and a page '
            'per table; 9 with three tables',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            'the history grew a query per row: '
            f'{before["queries"]} → {after["queries"]}',
        )

    def test_a_person_with_no_history_sees_three_empty_tables(self):
        page = self.history(CAROL)
        drafts, messages, contact_points = page['tables']
        self.assertEqual(drafts['rows'], [['none']])
        self.assertEqual(messages['rows'], [['none']])
        self.assertEqual(contact_points['caption'], 'Contact points')
        self.assertEqual(contact_points['rows'], [['none']])
        self.assertIsNone(drafts['more'])
        self.assertIsNone(messages['more'])
        self.assertIsNone(contact_points['more'])


class AddFormTest(HistoryTestCase):
    def test_the_add_form_carries_no_history_row(self):
        page = self.probe(RENDER_ADD)
        self.assertEqual(page['status'], 200)
        self.assertIsNone(
            page['history_block'],
            'the add form must render no history — there is no person to describe',
        )
        self.assertEqual(
            page['readonly'],
            [],
            'no readonly value at all belongs on the add form',
        )


if __name__ == '__main__':
    unittest.main()
