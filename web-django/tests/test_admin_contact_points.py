"""The contact-point record on the ops surface: the `ContactPoints` model and its view-only admin.

A contact point is a channel and an address that belongs to one person
(`schema.sql`'s `contact_points`, `social.models.ContactPoints`). `soc contact`
(`bin/soc.mjs`) is the one writer and owns the rules that go with writing one,
so the admin only reads them. What made the model necessary is the delete
collector: the table was unmodelled, Django could not see that
`contact_points.person` references `people`, and deleting a person who had a
contact point passed the confirm page and ended in a database refusal (500).
The delete-refusal arm of that lives in
`tests/test_admin_delete_protects_references.py`, where the person fixture is.

Seven claims, each the behaviour rather than a configuration tuple:

  1. the model's status vocabulary is the CHECK constraint of `schema.sql`'s
     `contact_points` table, read out of that file by the test itself, so the
     admin offers exactly what the database accepts; the key is the schema
     column and `PROTECT` mirrors the plain `REFERENCES people(id)`;
  2. the admin is registered, view-only (no add, change or delete, no bulk
     action) and offers the pinned columns;
  3. the changelist shows one row per contact point by its CELLS, with the
     person's own label and the empty marker for a label nobody set, and the
     status filter returns only the rows of the status asked for;
  4. the detail page shows the whole status reason and the created stamp and
     offers no Save button and no input at all;
  5. every write door (add, change, delete; GET or POST) answers 403 and the
     row is unchanged afterwards;
  6. the changelist costs the same statements at any number of rows: `person`
     renders the related row's label, so without `list_select_related` every
     row would cost one more query;
  7. the add-on attribution (`contact_points.addon`, `soc contact --addon`) is a
     nullable, protected, non-form key to `Addons`, the changelist ends with an
     add-on column (the empty marker for a contact point filed with none) and
     the add-on filter narrows to the add-on's contact points.

⚠️ Claims about CONTENT are asserted on extracted CELLS, never on the page text
(the convention of `tests/test_admin_addons.py`).

With no reachable Postgres the rendered half skips honestly and the suite stays
green.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_contact_points_test_{os.getpid()}'

OPERATOR = 'contact-points-tests-operator'

ADDON = 'importer-a'

ANNA = 'li:anna'
ANNA_NAME = 'Anna Petrova'
BORIS = 'li:boris'
BORIS_NAME = 'Boris Smirnov'

# Longer than the changelist's preview limit, so the cell must truncate while
# the detail page keeps the whole text.
LONG_REASON = (
    'the mailbox bounced twice with "user unknown" and the second message came back with '
    'a different code from the same server, so this address is almost certainly gone'
)

# Pinned whole, the convention of `tests/test_admin_read_surface.py`.
CONTACT_POINTS_LISTING = {
    'list_display': [
        'id', 'person', 'channel', 'address', 'label', 'status', 'status_reason_preview',
        'addon_name',
    ],
    'list_filter': ['status', 'channel', 'addon'],
    'search_fields': ['address', 'label', 'person__name'],
    'list_select_related': ['person'],
    'readonly_fields': ['created_at'],
    'ordering': ['id'],
}

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import ContactPoints


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()

model_admin = admin.site._registry[ContactPoints]
person = ContactPoints._meta.get_field('person')
addon = ContactPoints._meta.get_field('addon')
print(json.dumps({
    'class': type(model_admin).__name__,
    'list_display': list(model_admin.list_display),
    'list_filter': list(model_admin.list_filter),
    'search_fields': list(model_admin.search_fields),
    'list_select_related': list(model_admin.list_select_related),
    'readonly_fields': list(model_admin.readonly_fields),
    'ordering': list(model_admin.ordering),
    'add': model_admin.has_add_permission(request),
    'change': model_admin.has_change_permission(request),
    'delete': model_admin.has_delete_permission(request),
    'view': model_admin.has_view_permission(request),
    'actions': sorted(model_admin.get_actions(request)),
    'status_choices': [value for value, _ in ContactPoints._meta.get_field('status').choices],
    'status_default': ContactPoints._meta.get_field('status').default,
    'person_on_delete': person.remote_field.on_delete.__name__,
    'person_column': person.db_column,
    'person_target': person.related_model.__name__,
    'addon_on_delete': addon.remote_field.on_delete.__name__,
    'addon_column': addon.db_column,
    'addon_target': addon.related_model.__name__,
    'addon_null': addon.null,
    'addon_editable': addon.editable,
    'managed': ContactPoints._meta.managed,
    'table': ContactPoints._meta.db_table,
}))
"""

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

OPERATOR = 'contact-points-tests-operator'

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
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
query = os.environ.get('PROBE_QUERY', '')
response = operator_client().get(reverse('admin:social_contactpoints_changelist') + query)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'action_input': 'name="action"' in body,
    'checkbox': 'name="_selected_action"' in body,
    'add_link': '/admin/social/contactpoints/add/' in body,
}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_contactpoints_change', args=[os.environ['PROBE_ID']])
)
body = response.content.decode('utf-8')
fields = {}
for found in re.finditer(
    r'<div class="form-row field-(\\w+)">.*?<label[^>]*>(.*?)</label>'
    r'\\s*<div class="readonly">(.*?)</div>',
    body,
    re.S,
):
    fields[found.group(1)] = {
        'label': text_of(found.group(2)),
        'value': text_of(found.group(3)),
    }
form = body.split('id="contactpoints_form"')[-1].split('</form>')[0]
print(json.dumps({
    'status': response.status_code,
    'save_button': 'name="_save"' in body,
    'inputs': len(re.findall(
        r'<(?:input|select|textarea)\\b(?![^>]*csrfmiddlewaretoken)', form
    )) if 'id="contactpoints_form"' in body else 0,
    'controls': len(re.findall(
        r'<button\\b|type="submit"', body.split('id="content"')[-1].split('<!-- END Content -->')[0]
    )),
    'fields': fields,
}, ensure_ascii=False))
"""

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

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_contactpoints_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': len(rows_of(response.content.decode('utf-8'))),
}))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='contact-points-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

database = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        database.sql("insert into addons (name, note) values (%s, 'files contacts')", (ADDON,))
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s), (%s, %s, %s)',
            (ANNA, ANNA_NAME, 'linkedin', BORIS, BORIS_NAME, 'x'),
        )
        database.sql(
            """insert into contact_points (person, channel, address, label, addon)
               values (%s, 'email', 'anna@example.com', 'work', %s)""",
            (ANNA, ADDON),
        )
        database.sql(
            """insert into contact_points (person, channel, address, status, status_reason)
               values (%s, 'email', 'boris@example.com', 'bounced', %s)""",
            (BORIS, LONG_REASON),
        )
        # contact_points.channel is a foreign key to channels(name): the channel row first.
        database.sql(
            "insert into channels (name, label) values ('phone', 'Phone') on conflict (name) do nothing"
        )
        database.sql(
            """insert into contact_points (person, channel, address, status, status_reason)
               values (%s, 'phone', '+49 30 1234567', 'opted_out', 'asked us to stop')""",
            (BORIS,),
        )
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


def _schema_status_values():
    """The values `schema.sql` allows in `contact_points.status`, read from the file."""
    schema = _db.SCHEMA_SQL.read_text(encoding='utf-8')
    table = schema.split('CREATE TABLE IF NOT EXISTS contact_points (')[1].split(');')[0]
    found = re.search(r'\bstatus\s+text[^,]*CHECK \(status IN \(([^)]*)\)\)', table)
    assert found, 'contact_points.status has no CHECK ... IN (...) in schema.sql'
    return re.findall(r"'([^']*)'", found.group(1))


def _contact_point(address):
    rows = database.sql('select * from contact_points where address = %s', (address,))
    assert len(rows) == 1, f'contact point {address!r} must exist'
    return rows[0]


class ContactPointsAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the model offers, and what the admin may not do."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_model_is_the_unmanaged_contact_points_table(self):
        self.assertEqual((self.admin['managed'], self.admin['table']), (False, 'contact_points'))

    def test_the_model_offers_exactly_the_statuses_schema_sql_accepts(self):
        self.assertEqual(self.admin['status_choices'], _schema_status_values())

    def test_a_contact_point_is_active_unless_said_otherwise_like_the_column_default(self):
        self.assertEqual(self.admin['status_default'], 'active')

    def test_the_person_key_is_the_schema_column_and_protects_its_contact_points(self):
        self.assertEqual(self.admin['person_column'], 'person')
        self.assertEqual(self.admin['person_target'], 'People')
        self.assertEqual(self.admin['person_on_delete'], 'PROTECT')

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual(
            {key: self.admin[key] for key in CONTACT_POINTS_LISTING}, CONTACT_POINTS_LISTING
        )
        self.assertEqual(self.admin['class'], 'ContactPointsAdmin')

    def test_the_addon_key_is_the_schema_column_nullable_protected_and_not_a_form_field(self):
        self.assertEqual(self.admin['addon_column'], 'addon')
        self.assertEqual(self.admin['addon_target'], 'Addons')
        self.assertEqual(self.admin['addon_on_delete'], 'PROTECT')
        self.assertTrue(self.admin['addon_null'], 'a contact point filed without --addon names none')
        self.assertFalse(self.admin['addon_editable'], 'a record, not a field to type')

    def test_the_admin_is_view_only_and_offers_no_bulk_action(self):
        self.assertEqual(
            (self.admin['add'], self.admin['change'], self.admin['delete'], self.admin['view']),
            (False, False, False, True),
        )
        self.assertEqual(self.admin['actions'], [])


class ContactPointsRenderedTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class ContactPointsChangelistTest(ContactPointsRenderedTestCase):
    def _by_address(self, page):
        width = len(CONTACT_POINTS_LISTING['list_display'])
        for row in page['rows']:
            self.assertEqual(
                len(row), width, f'a contact-point row is {width} cells wide: {row}'
            )
        return {row[3]: row for row in page['rows']}

    def test_a_row_states_its_person_channel_address_label_status_and_reason(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertEqual(page['status'], 200)
        by_address = self._by_address(page)
        self.assertEqual(
            set(by_address), {'anna@example.com', 'boris@example.com', '+49 30 1234567'}
        )
        # The id cell is generated; everything after it is the claim.
        self.assertEqual(
            by_address['anna@example.com'][1:],
            [f'{ANNA_NAME} (linkedin)', 'email', 'anna@example.com', 'work', 'active', '-', ADDON],
        )
        self.assertEqual(
            by_address['+49 30 1234567'][1:],
            [f'{BORIS_NAME} (x)', 'phone', '+49 30 1234567', '-', 'opted out', 'asked us to stop', '-'],
        )

    def test_a_long_status_reason_is_cut_in_the_list_and_whole_on_the_detail_page(self):
        page = self.probe(RENDER_CHANGELIST)
        cell = self._by_address(page)['boris@example.com'][6]
        self.assertTrue(cell.endswith('…'), f'the list shows a preview: {cell!r}')
        self.assertLess(len(cell), len(LONG_REASON))
        self.assertTrue(LONG_REASON.startswith(cell[:-1]))

    def test_the_status_filter_returns_only_the_bounced_rows(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?status__exact=bounced')
        self.assertEqual(page['status'], 200)
        self.assertEqual([row[3] for row in page['rows']], ['boris@example.com'])
        self.assertEqual([row[5] for row in page['rows']], ['bounced'])

    def test_the_channel_filter_returns_only_the_rows_of_that_channel(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?channel=phone')
        self.assertEqual(page['status'], 200)
        self.assertEqual([row[3] for row in page['rows']], ['+49 30 1234567'])

    def test_the_search_finds_a_contact_point_by_its_persons_name(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?q=Smirnov')
        self.assertEqual(
            sorted(row[3] for row in page['rows']), ['+49 30 1234567', 'boris@example.com']
        )

    def test_the_addon_filter_returns_only_that_addons_contact_points(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY=f'?addon__name__exact={ADDON}')
        self.assertEqual(page['status'], 200)
        self.assertEqual([row[3] for row in page['rows']], ['anna@example.com'])
        self.assertEqual([row[7] for row in page['rows']], [ADDON])

    def test_a_contact_point_filed_with_no_addon_shows_the_empty_marker_and_is_filtered_out(self):
        by_address = self._by_address(self.probe(RENDER_CHANGELIST))
        self.assertEqual(by_address['boris@example.com'][7], '-')
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY=f'?addon__name__exact={ADDON}')
        self.assertNotIn('boris@example.com', [row[3] for row in page['rows']])

    def test_the_changelist_has_no_add_link_no_action_and_no_checkbox(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertFalse(page['add_link'], 'no way to add a contact point from the admin')
        self.assertFalse(page['action_input'])
        self.assertFalse(page['checkbox'])


class ContactPointsChangelistCostTest(ContactPointsRenderedTestCase):
    COST_ROWS = 40

    def test_the_person_column_adds_no_query_per_row(self):
        # `person` renders the related row's label, so without
        # `list_select_related` every row would cost one more query.
        try:
            few = self.probe(QUERY_COUNT)
            database.sql(
                """insert into contact_points (person, channel, address)
                   select %s, 'email', 'bulk-' || n || '@example.com'
                     from generate_series(1, %s) n""",
                (ANNA, self.COST_ROWS),
            )
            many = self.probe(QUERY_COUNT)
        finally:
            database.sql("delete from contact_points where address like 'bulk-%%'")
        self.assertEqual(many['rows'], few['rows'] + self.COST_ROWS)
        self.assertEqual(
            many['queries'], few['queries'],
            f"{few['queries']} statements at {few['rows']} rows, {many['queries']} at {many['rows']}",
        )


class ContactPointsDetailPageTest(ContactPointsRenderedTestCase):
    def test_the_detail_page_shows_the_whole_reason_and_offers_no_form_at_all(self):
        row = _contact_point('boris@example.com')
        page = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=str(row['id']))
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['fields']['status_reason']['value'], LONG_REASON)
        self.assertEqual(page['fields']['status']['value'], 'bounced')
        self.assertEqual(page['fields']['address']['value'], 'boris@example.com')
        self.assertRegex(page['fields']['created_at']['value'], r'\d{4}')
        self.assertFalse(page['save_button'])
        self.assertEqual(page['inputs'], 0, 'no input an operator could type into')
        self.assertEqual(page['controls'], 0, 'the admin is view-only: no button of any kind')


class ContactPointsWriteDoorsTest(ContactPointsRenderedTestCase):
    def request(self, route, args=None, payload=None):
        return self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE=route,
            PROBE_ARGS=json.dumps(args or []),
            PROBE_PAYLOAD=json.dumps(payload),
        )

    def test_every_write_door_is_refused_and_the_row_is_unchanged(self):
        before = _contact_point('anna@example.com')
        count = len(database.sql('select id from contact_points'))
        pk = before['id']
        doors = {
            'add (GET)': ('admin:social_contactpoints_add', [], None),
            'add (POST)': (
                'admin:social_contactpoints_add', [], {'channel': 'email', 'address': 'x@y.z'}
            ),
            'change (POST)': (
                'admin:social_contactpoints_change', [pk], {'status': 'bounced'}
            ),
            'delete (GET)': ('admin:social_contactpoints_delete', [pk], None),
            'delete (POST)': ('admin:social_contactpoints_delete', [pk], {'post': 'yes'}),
        }
        for what, (route, args, payload) in doors.items():
            with self.subTest(door=what):
                self.assertEqual(self.request(route, args, payload)['status'], 403)
        self.assertEqual(_contact_point('anna@example.com'), before)
        self.assertEqual(len(database.sql('select id from contact_points')), count)

    def test_the_bulk_delete_action_finds_nothing_to_run(self):
        pk = _contact_point('anna@example.com')['id']
        result = self.request(
            'admin:social_contactpoints_changelist', None,
            {'action': 'delete_selected', '_selected_action': [str(pk)], 'post': 'yes'},
        )
        self.assertEqual(result['status'], 200, 'no action to run: the page simply re-renders')
        self.assertEqual(_contact_point('anna@example.com')['id'], pk)


if __name__ == '__main__':
    unittest.main()
