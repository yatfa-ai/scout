"""The channel vocabulary on the ops surface: the `Channels` model and its view-only admin.

`channels` (`schema.sql`: `name` text key, `label`, `created_at`) was the one of
the twelve tables with no Django model, so an operator who ran `soc channel`
could not see in the admin which channels exist or what rides on each. The
`network` columns of `people`, `drafts`, `interactions` and `templates` read the
table through `network_choices` (a cached raw cursor read), which is why this
model is NOT a foreign-key target: those four fields stay plain text.

`ChannelsAdmin` is VIEW-ONLY on the `AddonsAdmin` precedent: `soc channel`, SQL
and the backup restore are the writers. Beside name, label and the created
stamp it counts what sits on each channel — people, contact points
(`contact_points.channel`), drafts, interactions and templates (the `network`
column of each) — as annotated correlated subqueries.

Claims, each the behaviour rather than a configuration tuple:

  1. the changelist offers exactly the pinned columns, ordered by name, each
     count column sorting by its own annotation, and the model is not a
     foreign-key target of any `network` field;
  2. it grants no add, change or delete and offers no bulk action;
  3. the four seed channels list with their name and label;
  4. the counts are correct for a fixture whose five figures all differ (so a
     swapped column cannot pass), and a channel with nothing on it shows real
     zeros, not the empty marker;
  5. the add and change routes refuse (403), and the detail page renders with
     no save button;
  6. searching by label finds the row;
  7. a channel inserted by SQL while the process runs is on the next request;
  8. the page costs the same statements at 3 drafts or 43 drafts, with a
     positive control that the drafts count really grew.

Two halves, the convention of the sibling modules: metadata with no database
(a probe subprocess reads `admin.site._registry`), and rendered requests
against a scratch database built from `schema.sql` by `tests/_db.py`. With no
reachable Postgres the second half skips honestly.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_channels_test_{os.getpid()}'

OPERATOR = 'channels-tests-operator'

LISTING = {
    'list_display': [
        'name',
        'label',
        'created_at',
        'people_count',
        'contact_points_count',
        'drafts_count',
        'interactions_count',
        'templates_count',
    ],
    'search_fields': ['name', 'label'],
    'ordering': ['name'],
}

# Every callable column: its header and the annotation it sorts by.
COLUMNS = {
    'people_count': ('people', 'people_total'),
    'contact_points_count': ('contact points', 'contact_points_total'),
    'drafts_count': ('drafts', 'drafts_total'),
    'interactions_count': ('interactions', 'interactions_total'),
    'templates_count': ('templates', 'templates_total'),
}

# The seed rows `schema.sql` inserts, in name order.
SEED = [
    ('email', 'Email'),
    ('linkedin', 'LinkedIn'),
    ('reddit', 'Reddit'),
    ('x', 'X'),
]

# The count columns, in rendered order, after name / label / created.
COUNT_COLUMNS = [
    'people_count',
    'contact_points_count',
    'drafts_count',
    'interactions_count',
    'templates_count',
]

# --- fixture ---------------------------------------------------------------

# Every figure differs, so a count read from another channel's column cannot
# pass by coincidence:
#   linkedin: 2 people                       email: 3 contact points
#   x: 1 draft, 2 interactions, 3 templates  reddit: nothing at all
PERSON_IDS = ('li:chan-anna', 'li:chan-boris')
CONTACT_ADDRESSES = ('a@example.test', 'b@example.test', 'c@example.test')
X_DRAFTS = 1
X_INTERACTIONS = 2
X_TEMPLATES = 3

EXPECTED_COUNTS = {
    'linkedin': {'people_count': '2', 'contact_points_count': '0', 'drafts_count': '0',
                 'interactions_count': '0', 'templates_count': '0'},
    'email': {'people_count': '0', 'contact_points_count': '3', 'drafts_count': '0',
              'interactions_count': '0', 'templates_count': '0'},
    'x': {'people_count': '0', 'contact_points_count': '0', 'drafts_count': '1',
          'interactions_count': '2', 'templates_count': '3'},
    'reddit': {'people_count': '0', 'contact_points_count': '0', 'drafts_count': '0',
               'interactions_count': '0', 'templates_count': '0'},
}

# --- probes ----------------------------------------------------------------

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from django.db import models
from social.models import Channels, network_choices


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()

model_admin = admin.site._registry[Channels]
foreign_keys_to_channels = sorted(
    f'{model.__name__}.{field.name}'
    for model in django.apps.apps.get_app_config('social').get_models()
    for field in model._meta.fields
    if isinstance(field, models.ForeignKey) and field.related_model is Channels
)
network_fields = {
    f'{model.__name__}.{field.name}': type(field).__name__
    for model in django.apps.apps.get_app_config('social').get_models()
    for field in model._meta.fields
    if field.name == 'network'
}
print(json.dumps({
    'list_display': list(model_admin.list_display),
    'search_fields': list(model_admin.search_fields),
    'ordering': list(model_admin.ordering or []),
    'mro': [cls.__name__ for cls in type(model_admin).__mro__],
    'add': model_admin.has_add_permission(request),
    'change': model_admin.has_change_permission(request),
    'delete': model_admin.has_delete_permission(request),
    'view': model_admin.has_view_permission(request),
    'actions': sorted(model_admin.get_actions(request)),
    'columns': {
        name: {
            'description': getattr(column, 'short_description', None),
            'ordering': getattr(column, 'admin_order_field', None),
        }
        for name in model_admin.list_display
        for column in (getattr(model_admin, name, None),)
        if callable(column)
    },
    'foreign_keys_to_channels': foreign_keys_to_channels,
    'network_fields': network_fields,
    'network_choices_types': {
        model.__name__: type(model._meta.get_field('network').choices).__name__
        for model in django.apps.apps.get_app_config('social').get_models()
        if any(f.name == 'network' for f in model._meta.fields)
    },
    'created_at': {
        'db_default': type(Channels._meta.get_field('created_at').db_default).__name__,
        'editable': Channels._meta.get_field('created_at').editable,
    },
    'str': str(Channels(name='linkedin', label='LinkedIn')),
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

OPERATOR = 'channels-tests-operator'

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub(' ', fragment)).strip()


def rows_of(body):
    # Cells only: a row's link carries the model's __str__, so the page text
    # is not evidence that a column exists.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
query = os.environ.get('PROBE_QUERY', '')
response = operator_client().get(reverse('admin:social_channels_changelist') + query)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'action_input': 'name="action"' in body,
    'checkbox': 'name="_selected_action"' in body,
}, ensure_ascii=False))
"""

# Every header the changelist renders, in rendered order, with its sort link
# followed: `?o=` numbers the columns Django actually rendered.
SORT_EVERY_COLUMN = HTTP_PRELUDE + """
client = operator_client()
url = reverse('admin:social_channels_changelist')
head = client.get(url).content.decode('utf-8').split('<thead>')[1].split('</thead>')[0]

order = []
headers = {}
for header in re.findall(r'<th[^>]*>.*?</th>', head, re.S):
    column = re.search(r'column-(\\w+)', header)
    if column is None:
        continue
    link = re.search(r'href="(\\?o=[^"]*)"', header)
    response = client.get(url + entities.unescape(link.group(1))) if link else None
    order.append(column.group(1))
    headers[column.group(1)] = {
        'label': text_of(header),
        'sortable': 'sortable' in header.split('>', 1)[0],
        'status': response.status_code if response is not None else None,
        'names': [row[0] for row in rows_of(response.content.decode('utf-8'))] if response else None,
    }
print(json.dumps({'order': order, 'headers': headers}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_channels_change', args=[os.environ['PROBE_CHANNEL']])
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'save_button': 'name="_save"' in body,
    'delete_link': 'delete/' in body and 'deletelink' in body,
    'text': text_of(body.split('<div id="content"')[1]) if '<div id="content"' in body else '',
}, ensure_ascii=False))
"""

# One write attempt, GET or POST, answered as a status. A redirect would be a
# write that went through, so it is reported too.
ADMIN_REQUEST = HTTP_PRELUDE + """
route = os.environ['PROBE_ROUTE']
args = json.loads(os.environ.get('PROBE_ARGS', '[]'))
payload = json.loads(os.environ.get('PROBE_PAYLOAD', 'null'))

client = operator_client()
url = reverse(route, args=args)
response = client.post(url, payload) if payload is not None else client.get(url)
print(json.dumps({
    'status': response.status_code,
    'location': response.headers.get('Location'),
}))
"""

# A channel inserted while the process is alive: the second request, in the
# SAME process, must list it.
INSERT_BETWEEN_REQUESTS = HTTP_PRELUDE + """
from django.db import connection

client = operator_client()
url = reverse('admin:social_channels_changelist')
before = [row[0] for row in rows_of(client.get(url).content.decode('utf-8'))]
with connection.cursor() as cursor:
    cursor.execute("insert into channels (name, label) values ('midprocess', 'Mid process')")
after = [row[0] for row in rows_of(client.get(url).content.decode('utf-8'))]
print(json.dumps({'before': before, 'after': after}))
"""

# The statements one changelist request costs, after a warm-up request: the
# session and user lookups are the same at both volumes, so what is left to
# vary with the page is the changelist's own work.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_channels_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
rows = rows_of(response.content.decode('utf-8'))
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': {row[0]: row for row in rows},
}, ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='channels-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- scratch database lifecycle -------------------------------------------

database = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded from schema.sql.
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _seed():
    for person in PERSON_IDS:
        database.sql(
            "insert into people (id, name, network) values (%s, %s, 'linkedin')",
            (person, person),
        )
    for address in CONTACT_ADDRESSES:
        database.sql(
            "insert into contact_points (person, channel, address) values (%s, 'email', %s)",
            (PERSON_IDS[0], address),
        )
    for index in range(X_DRAFTS):
        database.sql(
            """insert into drafts (network, kind, status, body)
               values ('x', 'post', 'waiting', %s)""",
            (f'a post {index}',),
        )
    for index in range(X_INTERACTIONS):
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text)
               values (%s, '2026-12-09 10:00', 'x', 'out', 'post', 'sent')""",
            (f'x-chan-test-{index}',),
        )
    database.sql("insert into campaigns (name) values ('channels-test')")
    for index in range(X_TEMPLATES):
        database.sql(
            """insert into templates (campaign_id, name, network, kind, body)
               select id, %s, 'x', 'post', 'b' from campaigns where name = 'channels-test'""",
            (f'template-{index}',),
        )


class ChannelsAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the channels admin offers, and what it may not do."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual({key: self.admin[key] for key in LISTING}, LISTING)

    def test_every_count_column_carries_its_header_and_sorts_by_its_own_figure(self):
        self.assertEqual(
            {name: (declared['description'], declared['ordering'])
             for name, declared in self.admin['columns'].items()},
            COLUMNS,
        )

    def test_it_grants_no_add_change_or_delete_and_offers_no_bulk_action(self):
        self.assertEqual(
            {action: self.admin[action] for action in ('add', 'change', 'delete')},
            {'add': False, 'change': False, 'delete': False},
            '`soc channel` is the one writer of the vocabulary',
        )
        self.assertEqual(self.admin['actions'], [], 'no bulk action over the vocabulary')
        self.assertTrue(self.admin['view'], 'the listing and the detail page must still render')

    def test_no_network_field_is_a_foreign_key_to_channels(self):
        self.assertEqual(
            self.admin['foreign_keys_to_channels'],
            [],
            'the Django side stays non-FK: `network_choices` is the cached read of the table',
        )
        for field, kind in self.admin['network_fields'].items():
            with self.subTest(field=field):
                self.assertEqual(kind, 'TextField')
        # The four columns `schema.sql` holds FKs for read the vocabulary
        # through the callable `network_choices`; `questions.network` and
        # `ledger.network` are unconstrained free text with no choices.
        for model in ('People', 'Drafts', 'Interactions', 'Templates'):
            with self.subTest(model=model):
                self.assertEqual(
                    self.admin['network_choices_types'][model],
                    'CallableChoiceIterator',
                    '`network` must keep reading the vocabulary through `network_choices`',
                )

    def test_created_at_mirrors_the_database_default(self):
        self.assertEqual(
            self.admin['created_at'], {'db_default': 'Now', 'editable': False}
        )

    def test_a_row_reads_as_its_label_and_name(self):
        self.assertEqual(self.admin['str'], 'LinkedIn (linkedin)')

    def test_it_inherits_neither_mixin(self):
        self.assertNotIn('EmptyTextIsNullAdmin', self.admin['mro'])
        self.assertNotIn('FrozenPrimaryKeyAdmin', self.admin['mro'])


# --- the rendered half -----------------------------------------------------


class ChannelsChangelistTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, read one row's cells."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def changelist(self, query=''):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY=query)
        self.assertEqual(page['status'], 200, 'the channels changelist must render')
        width = len(LISTING['list_display'])
        for row in page['rows']:
            self.assertEqual(
                len(row),
                width,
                f'a channels row has {len(row)} cells, expected {width}: the offsets '
                'below would read a neighbouring column',
            )
        return page

    def counts_of(self, row):
        return {
            column: row[LISTING['list_display'].index(column)] for column in COUNT_COLUMNS
        }


class ChannelRowsTest(ChannelsChangelistTestCase):
    """Claims 3 and 4: the seed rows, and what rides on each."""

    def test_the_four_seed_channels_list_with_name_and_label_in_name_order(self):
        rows = self.changelist()['rows']
        self.assertEqual([(row[0], row[1]) for row in rows], SEED)

    def test_the_created_stamp_is_shown_not_the_empty_marker(self):
        for row in self.changelist()['rows']:
            with self.subTest(channel=row[0]):
                self.assertNotIn(row[2], ('', '-'), 'created is the database default, always set')

    def test_each_count_is_the_number_of_rows_naming_that_channel(self):
        by_name = {row[0]: row for row in self.changelist()['rows']}
        for channel, expected in EXPECTED_COUNTS.items():
            with self.subTest(channel=channel):
                self.assertEqual(self.counts_of(by_name[channel]), expected)

    def test_a_channel_with_nothing_on_it_shows_zeros_not_the_empty_marker(self):
        database.sql("insert into channels (name, label) values ('mastodon', 'Mastodon')")
        self.addCleanup(database.sql, "delete from channels where name = 'mastodon'")
        by_name = {row[0]: row for row in self.changelist()['rows']}
        self.assertEqual(
            self.counts_of(by_name['mastodon']),
            {column: '0' for column in COUNT_COLUMNS},
            'a measured zero reads 0, never the admin empty marker',
        )

    def test_every_count_column_sorts_by_its_own_figure(self):
        page = self.probe(SORT_EVERY_COLUMN)
        self.assertEqual(page['order'], LISTING['list_display'])
        for column, (label, _) in COLUMNS.items():
            with self.subTest(column=column):
                header = page['headers'][column]
                self.assertEqual(header['label'].lower(), label)
                self.assertTrue(header['sortable'])
                self.assertEqual(header['status'], 200)
        # Ascending on x's own column puts x last on `templates` (3 is the
        # most), which a neighbour's annotation would not.
        templates = page['headers']['templates_count']['names']
        self.assertEqual(templates[-1], 'x')
        people = page['headers']['people_count']['names']
        self.assertEqual(people[-1], 'linkedin')


class NothingWritesTest(ChannelsChangelistTestCase):
    """Claims 2 and 5: no add, change or delete, by status and by page."""

    def request(self, route, args=(), payload=None):
        overrides = {'PROBE_ROUTE': route, 'PROBE_ARGS': json.dumps(list(args))}
        if payload is not None:
            overrides['PROBE_PAYLOAD'] = json.dumps(payload)
        return self.probe(ADMIN_REQUEST, **overrides)

    def test_the_add_page_is_refused(self):
        self.assertEqual(self.request('admin:social_channels_add')['status'], 403)

    def test_a_post_to_the_add_route_creates_nothing(self):
        result = self.request(
            'admin:social_channels_add', payload={'name': 'mastodon', 'label': 'Mastodon'}
        )
        self.assertEqual(result['status'], 403)
        self.assertEqual(
            database.sql("select count(*) as n from channels where name = 'mastodon'")[0]['n'], 0
        )

    def test_a_post_to_the_change_route_rewrites_nothing(self):
        result = self.request(
            'admin:social_channels_change', args=['x'], payload={'label': 'Renamed'}
        )
        self.assertEqual(result['status'], 403)
        self.assertEqual(
            database.sql("select label from channels where name = 'x'")[0]['label'], 'X'
        )

    def test_the_delete_route_is_refused_and_the_row_survives(self):
        for payload in (None, {'post': 'yes'}):
            with self.subTest(post=payload is not None):
                result = self.request(
                    'admin:social_channels_delete', args=['reddit'], payload=payload
                )
                self.assertEqual(result['status'], 403)
        self.assertEqual(
            database.sql("select count(*) as n from channels where name = 'reddit'")[0]['n'], 1
        )

    def test_the_changelist_offers_no_delete_or_other_bulk_action(self):
        page = self.changelist()
        self.assertFalse(page['action_input'], 'no action select on the changelist')
        self.assertFalse(page['checkbox'], 'no row checkboxes to act on')

    def test_the_change_page_renders_with_no_save_button_and_no_delete_link(self):
        page = self.probe(RENDER_CHANGE_PAGE, PROBE_CHANNEL='linkedin')
        self.assertEqual(page['status'], 200, 'the detail page is for inspection')
        self.assertFalse(page['save_button'])
        self.assertFalse(page['delete_link'])
        self.assertIn('LinkedIn', page['text'])


class ChannelSearchTest(ChannelsChangelistTestCase):
    """Claim 6: the search box finds a channel by name or by label."""

    def test_a_label_finds_its_row(self):
        rows = self.changelist('?q=Linked')['rows']
        self.assertEqual([row[0] for row in rows], ['linkedin'])

    def test_a_name_finds_its_row(self):
        rows = self.changelist('?q=reddit')['rows']
        self.assertEqual([row[0] for row in rows], ['reddit'])

    def test_a_word_in_no_channel_finds_nothing(self):
        self.assertEqual(self.changelist('?q=zzz-nothing')['rows'], [])


class ChannelAddedBySqlTest(ChannelsChangelistTestCase):
    """Claim 7: the vocabulary is read per request, not at import."""

    def test_a_channel_inserted_while_the_process_runs_is_on_the_next_request(self):
        self.addCleanup(database.sql, "delete from channels where name = 'midprocess'")
        result = self.probe(INSERT_BETWEEN_REQUESTS)
        self.assertNotIn('midprocess', result['before'])
        self.assertIn('midprocess', result['after'])


class NoQueryPerRowTest(ChannelsChangelistTestCase):
    """Claim 8: the page costs the same statements whatever rides on the channels."""

    def test_forty_more_drafts_add_no_statement(self):
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        self.addCleanup(
            database.sql, "delete from drafts where position('bulk draft ' in body) = 1"
        )
        database.sql(
            """insert into drafts (network, kind, status, body)
               select 'x', 'post', 'waiting', 'bulk draft ' || n from generate_series(1, 40) n"""
        )
        after = self.probe(QUERY_COUNT)
        self.assertEqual(after['status'], 200)
        drafts_column = LISTING['list_display'].index('drafts_count')
        self.assertEqual(
            int(after['rows']['x'][drafts_column]),
            int(before['rows']['x'][drafts_column]) + 40,
            'positive control: the drafts on the channel really grew, or an equal '
            'statement count says nothing',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'the channels changelist grew a query with its drafts: {before["queries"]} → '
            f'{after["queries"]}',
        )

    def test_the_page_costs_the_statements_of_a_page_with_nothing_to_resolve(self):
        # Measured: the session, the user, the changelist's two counts (the
        # filtered and the total) and the rows query — the five counts ride
        # that last one as correlated subqueries.
        self.assertEqual(self.probe(QUERY_COUNT)['queries'], 5)


if __name__ == '__main__':
    unittest.main()
