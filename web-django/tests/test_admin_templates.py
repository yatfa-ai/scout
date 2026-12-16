"""The template record on the ops surface: the `Templates` model and its view-only admin.

A template is the text of an outreach message written once for a campaign, with
`{{field}}` placeholders. It is STORAGE ONLY (`schema.sql`, `social.models
.Templates`): nothing renders a draft from it and nothing fills a placeholder.
This module pins the Django half of that slice — `soc template` (`bin/soc.mjs`,
`test/soc-template.test.mjs`) is the one writer of a template's text, and a
human approves that text on `/queue/templates/` (`tests/test_queue_templates.py`),
never in this admin, which stays view-only.

Nine claims, each the behaviour rather than a configuration tuple:

  1. the model's three vocabularies — network, kind and status — are the CHECK
     constraints of `schema.sql`'s `templates` table, read out of that file by
     the test itself, so the admin offers exactly what the database accepts;
  2. the admin is registered, view-only (no add, change or delete, no bulk
     action) and offers the pinned columns;
  3. the changelist shows one row per template by its CELLS: the campaign's own
     label, the name, network, kind, status and the empty marker for an
     `approved_at` nobody set;
  4. the detail page shows the whole body and the created stamp, offers no Save
     button and no input at all — and no approve control: approval lives on
     `/queue/templates/`, not here;
  5. every write door (add, change, delete; GET or POST) answers 403 and the
     row is unchanged afterwards;
  6. a template cannot be approved from the admin by any POST: a change POST
     naming `status=approved` is refused, the row stays `waiting`;
  7. deleting a campaign that still has a template is refused — "Cannot delete
     campaign", naming the type — and the campaign survives. (The refusal comes
     from the view-only `TemplatesAdmin`'s missing delete permission, as it
     does for `drafts`; `on_delete=PROTECT`, the mirror of the plain
     `REFERENCES campaigns(id)`, is pinned on the model in the first half and
     in `tests/test_admin_delete_protects_references.py`);
  8. the changelist costs the same statements at any number of rows;
  9. none of it touches `drafts`: the queue's approval gate is unchanged.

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

SCRATCH_DB = f'scout_django_templates_test_{os.getpid()}'

OPERATOR = 'templates-tests-operator'

CAMPAIGN = 'Alpha outreach'
OTHER_CAMPAIGN = 'Beta outreach'
BODY = 'Hi {{first_name}},\nsaw your post on {{topic}} — worth a chat?'

# Pinned whole, the convention of `tests/test_admin_read_surface.py`.
TEMPLATES_LISTING = {
    'list_display': ['id', 'campaign', 'name', 'network', 'kind', 'status', 'approved_at'],
    'list_filter': ['status', 'network', 'kind', 'campaign'],
    'search_fields': ['name', 'body'],
    'list_select_related': ['campaign'],
    'readonly_fields': ['created_at'],
}

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Templates


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()

model_admin = admin.site._registry[Templates]
print(json.dumps({
    'class': type(model_admin).__name__,
    'list_display': list(model_admin.list_display),
    'list_filter': list(model_admin.list_filter),
    'search_fields': list(model_admin.search_fields),
    'list_select_related': list(model_admin.list_select_related),
    'readonly_fields': list(model_admin.readonly_fields),
    'add': model_admin.has_add_permission(request),
    'change': model_admin.has_change_permission(request),
    'delete': model_admin.has_delete_permission(request),
    'view': model_admin.has_view_permission(request),
    'actions': sorted(model_admin.get_actions(request)),
    'choices': {
        name: [value for value, _ in Templates._meta.get_field(name).choices]
        for name in ('network', 'kind', 'status')
    },
    'status_default': Templates._meta.get_field('status').default,
    'campaign_on_delete': Templates._meta.get_field('campaign').remote_field.on_delete.__name__,
    'campaign_column': Templates._meta.get_field('campaign').db_column,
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

OPERATOR = 'templates-tests-operator'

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
response = operator_client().get(reverse('admin:social_templates_changelist'))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'action_input': 'name="action"' in body,
    'checkbox': 'name="_selected_action"' in body,
    'add_link': '/admin/social/templates/add/' in body,
}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_templates_change', args=[os.environ['PROBE_ID']])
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
print(json.dumps({
    'status': response.status_code,
    'save_button': 'name="_save"' in body,
    'inputs': len(re.findall(r'<(?:input|select|textarea)\\b(?![^>]*csrfmiddlewaretoken)', body.split('id="templates_form"')[-1].split('</form>')[0])) if 'id="templates_form"' in body else 0,
    # The detail page's own content (the sidebar nav is not it): no button of
    # any kind and no submit input — which is where an approve control would be.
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
    'body': response.content.decode('utf-8') if response.status_code == 200 else '',
}))
"""

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_templates_changelist')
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
    username='templates-tests-operator',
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
        database.sql('insert into campaigns (name) values (%s), (%s)', (CAMPAIGN, OTHER_CAMPAIGN))
        database.sql(
            """insert into templates (campaign_id, name, network, kind, body)
               select id, 'intro', 'linkedin', 'connect', %s from campaigns where name = %s""",
            (BODY, CAMPAIGN),
        )
        database.sql(
            """insert into templates (campaign_id, name, network, kind, body, status)
               select id, 'follow-up', 'x', 'dm', 'Thanks {{first_name}}', 'draft'
                 from campaigns where name = %s""",
            (OTHER_CAMPAIGN,),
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


def _schema_check_values(column):
    """The values `schema.sql` allows in `templates.<column>`, read from the file."""
    schema = _db.SCHEMA_SQL.read_text(encoding='utf-8')
    table = schema.split('CREATE TABLE IF NOT EXISTS templates (')[1].split(');')[0]
    found = re.search(rf'\b{column}\s+text[^,]*CHECK \({column} IN \(([^)]*)\)\)', table)
    assert found, f'templates.{column} has no CHECK ... IN (...) in schema.sql'
    return re.findall(r"'([^']*)'", found.group(1))


def _schema_channel_seed_names():
    """The channels schema.sql seeds `channels` with, in the file's INSERT order.

    The templates `network` CHECK is retired (`templates_network_fkey` targets
    `channels(name)`; the inline CHECK text stays only as the CREATE TABLE's
    own record), so the vocabulary the admin must offer is the channels
    table's, whose floor is that seed.
    """
    schema = _db.SCHEMA_SQL.read_text(encoding='utf-8')
    block = schema.split('INSERT INTO channels (name, label) VALUES')[1].split(';')[0]
    return re.findall(r"'([^']*)'", block)[::2]


def _template(name):
    rows = database.sql('select * from templates where name = %s', (name,))
    assert len(rows) == 1, f'template {name!r} must exist'
    return rows[0]


class TemplatesAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the model offers, and what the admin may not do."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_model_offers_exactly_the_values_schema_sql_accepts(self):
        for column in ('network', 'kind', 'status'):
            with self.subTest(column=column):
                if column == 'network':
                    # The CHECK over three literals is retired: the constraint is
                    # the FK to channels(name), so the admin must offer the
                    # channels vocabulary — its floor, the file's own seed — and
                    # a read against no database answers exactly that seed.
                    self.assertEqual(
                        self.admin['choices'][column],
                        _schema_channel_seed_names(),
                        'templates.network: the admin must offer the channels vocabulary',
                    )
                    continue
                self.assertEqual(
                    self.admin['choices'][column],
                    _schema_check_values(column),
                    f'templates.{column}: the admin must offer what the CHECK accepts',
                )

    def test_a_template_is_waiting_unless_said_otherwise_like_the_column_default(self):
        self.assertEqual(self.admin['status_default'], 'waiting')

    def test_the_campaign_key_is_the_schema_column_and_protects_its_templates(self):
        self.assertEqual(self.admin['campaign_column'], 'campaign_id')
        self.assertEqual(self.admin['campaign_on_delete'], 'PROTECT')

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual({key: self.admin[key] for key in TEMPLATES_LISTING}, TEMPLATES_LISTING)
        self.assertEqual(self.admin['class'], 'TemplatesAdmin')

    def test_the_admin_is_view_only_and_offers_no_bulk_action(self):
        self.assertEqual(
            (self.admin['add'], self.admin['change'], self.admin['delete'], self.admin['view']),
            (False, False, False, True),
        )
        self.assertEqual(self.admin['actions'], [])


class TemplatesRenderedTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class TemplatesChangelistTest(TemplatesRenderedTestCase):
    def test_a_row_states_its_campaign_name_network_kind_status_and_no_approval(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertEqual(page['status'], 200)
        width = len(TEMPLATES_LISTING['list_display'])
        for row in page['rows']:
            self.assertEqual(len(row), width, f'a templates row is {width} cells wide: {row}')
        by_name = {row[2]: row for row in page['rows']}
        self.assertEqual(set(by_name), {'intro', 'follow-up'})
        intro = by_name['intro']
        self.assertEqual(
            intro[1:],
            [f'{CAMPAIGN} [active]', 'intro', 'LinkedIn', 'connection request', 'awaiting decision', '-'],
        )
        follow_up = by_name['follow-up']
        self.assertEqual(
            follow_up[1:],
            [f'{OTHER_CAMPAIGN} [active]', 'follow-up', 'X', 'direct message', 'draft', '-'],
        )

    def test_the_changelist_has_no_add_link_no_action_and_no_checkbox(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertFalse(page['add_link'], 'no way to add a template from the admin')
        self.assertFalse(page['action_input'])
        self.assertFalse(page['checkbox'])


class TemplatesChangelistCostTest(TemplatesRenderedTestCase):
    COST_ROWS = 40

    def test_the_changelist_costs_the_same_statements_at_any_number_of_rows(self):
        # `campaign` renders the related row's label, so without
        # `list_select_related` every row would cost one more query.
        try:
            few = self.probe(QUERY_COUNT)
            database.sql(
                """insert into templates (campaign_id, name, network, kind, body)
                   select c.id, 'bulk-' || n, 'reddit', 'post', 'b'
                     from campaigns c cross join generate_series(1, %s) n
                    where c.name = %s""",
                (self.COST_ROWS, CAMPAIGN),
            )
            many = self.probe(QUERY_COUNT)
        finally:
            database.sql("delete from templates where name like 'bulk-%%'")
        self.assertEqual(many['rows'], few['rows'] + self.COST_ROWS)
        self.assertEqual(
            many['queries'], few['queries'],
            f"{few['queries']} statements at {few['rows']} rows, {many['queries']} at {many['rows']}",
        )


class TemplatesDetailPageTest(TemplatesRenderedTestCase):
    def test_the_detail_page_shows_the_whole_body_and_offers_neither_save_nor_approve(self):
        row = _template('intro')
        page = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=str(row['id']))
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['fields']['body']['value'], re.sub(r'\s+', ' ', BODY))
        self.assertEqual(page['fields']['status']['value'], 'awaiting decision')
        self.assertEqual(page['fields']['approved_at']['value'], '-')
        self.assertRegex(page['fields']['created_at']['value'], r'\d{4}')
        self.assertFalse(page['save_button'])
        self.assertEqual(page['inputs'], 0, 'no input an operator could type into')
        self.assertEqual(page['controls'], 0, 'the admin is view-only, so no button of any kind (approval is on /queue/templates/)')


class TemplatesWriteDoorsTest(TemplatesRenderedTestCase):
    def request(self, route, args=None, payload=None):
        return self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE=route,
            PROBE_ARGS=json.dumps(args or []),
            PROBE_PAYLOAD=json.dumps(payload),
        )

    def test_every_write_door_is_refused_and_the_row_is_unchanged(self):
        before = _template('intro')
        count = len(database.sql('select id from templates'))
        pk = before['id']
        doors = {
            'add (GET)': ('admin:social_templates_add', [], None),
            'add (POST)': ('admin:social_templates_add', [], {'name': 'x', 'body': 'x'}),
            'change (POST)': ('admin:social_templates_change', [pk], {'body': 'overwritten'}),
            'delete (GET)': ('admin:social_templates_delete', [pk], None),
            'delete (POST)': ('admin:social_templates_delete', [pk], {'post': 'yes'}),
        }
        for what, (route, args, payload) in doors.items():
            with self.subTest(door=what):
                self.assertEqual(self.request(route, args, payload)['status'], 403)
        self.assertEqual(_template('intro'), before)
        self.assertEqual(len(database.sql('select id from templates')), count)

    def test_a_post_cannot_approve_a_template(self):
        pk = _template('intro')['id']
        result = self.request(
            'admin:social_templates_change', [pk],
            {'status': 'approved', 'approved_at_0': '2026-01-01', 'approved_at_1': '00:00:00'},
        )
        self.assertEqual(result['status'], 403)
        row = _template('intro')
        self.assertEqual((row['status'], row['approved_at']), ('waiting', None))

    def test_the_bulk_delete_action_finds_nothing_to_run(self):
        pk = _template('intro')['id']
        result = self.request(
            'admin:social_templates_changelist', None,
            {'action': 'delete_selected', '_selected_action': [str(pk)], 'post': 'yes'},
        )
        self.assertEqual(result['status'], 200, 'no action to run: the page simply re-renders')
        self.assertEqual(_template('intro')['id'], pk)


class TemplatesProtectTheirCampaignTest(TemplatesRenderedTestCase):
    def test_a_campaign_with_a_template_cannot_be_deleted(self):
        campaign_id = database.sql('select id from campaigns where name = %s', (CAMPAIGN,))[0]['id']
        for payload in (None, {'post': 'yes'}):
            with self.subTest(post=payload is not None):
                result = self.probe(
                    ADMIN_REQUEST,
                    PROBE_ROUTE='admin:social_campaigns_delete',
                    PROBE_ARGS=json.dumps([campaign_id]),
                    PROBE_PAYLOAD=json.dumps(payload),
                )
                self.assertEqual(result['status'], 200, 'refused with a page, not a 500 or a redirect')
                self.assertIn('Cannot delete campaign', result['body'])
                self.assertIn('<li>template</li>', result['body'], 'the blocking type is named')
        self.assertEqual(
            len(database.sql('select id from campaigns where id = %s', (campaign_id,))), 1,
            'the campaign must survive',
        )


class TemplatesLeaveTheApprovalGateAloneTest(TemplatesRenderedTestCase):
    def test_no_draft_exists_and_none_is_approvable_after_all_of_the_above(self):
        self.assertEqual(database.sql('select id from drafts'), [])
        self.assertEqual(database.sql("select id from drafts where status = 'approved'"), [])


if __name__ == '__main__':
    unittest.main()
