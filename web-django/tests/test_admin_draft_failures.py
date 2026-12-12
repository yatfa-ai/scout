"""/admin/social/drafts/ says which drafts failed, and who reported it.

`AddonsAdmin` shows "runner-a: 1 failure", but until this slice nothing on the
Drafts changelist let an operator reach the draft behind that figure: `soc
failed` returns the draft to `waiting` and stamps `fail_reason`, `failed_at`
and `fail_addon`, so a failed draft looked exactly like a never-attempted one.

`DraftsAdmin` now carries a **last failure** column and two sidebar filters —
`fail_addon` (the reporter, as slice 12 did for `addon` on Interactions) and a
**last attempt** filter with one choice, *a failure on record*. It stays
view-only (`tests/test_drafts_admin_view_only.py`).

Claims, each the behaviour rather than a configuration tuple:

  1. the column renders "<time> by <add-on>" for an attributed failure;
  2. "<time> (no add-on)" for a failure reported without `--addon`;
  3. the admin's empty marker when no failure is on record;
  4. the column and both filters are declared, English, and the column sorts by
     `failed_at`;
  5. the `last attempt` filter selects exactly the drafts with a failure on
     record — including one that has since been approved or sent, because the
     record is a LAST-ATTEMPT one that nothing clears — and the choice is
     labelled "a failure on record", never "currently failing";
  6. the `fail_addon` filter selects exactly the drafts that add-on reported;
  7. an unknown `?failure=` value narrows nothing and renders 200;
  8. the changelist costs the same statements at five drafts and at sixty.

Two halves, the convention of `test_admin_whose_turn.py`: metadata through the
no-DB probe subprocess, and rendered pages against the scratch database built
by `tests/_db.py` (skipped honestly without Postgres).

⚠️ Content claims are asserted on extracted CELLS, never on the page text: an
add-on name rides the page in the filter sidebar and in breadcrumbs.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_draft_failures_test_{os.getpid()}'

OPERATOR = 'draft-failures-tests-operator'

# --- the fixture -----------------------------------------------------------

EMPTY_MARKER = '-'
FILTER_TITLE = 'last attempt'
FILTER_LABEL = 'a failure on record'
FAIL_ADDON_TITLE = 'who reported the last failure'

RUNNER_A = 'runner-a'
RUNNER_B = 'runner-b'

# The bodies identify the drafts; each is unique.
ATTRIBUTED = 'body-attributed-failure'
ATTRIBUTED_B = 'body-attributed-failure-b'
UNATTRIBUTED = 'body-unattributed-failure'
CLEAN = 'body-never-failed'
SENT_AFTER = 'body-failed-then-sent'

VOLUME = 55
VOLUME_BODY_PREFIX = 'zz-volume-draft-'

# Columns of `DraftsAdmin.list_display` as this slice leaves it. A drafts row
# has no action checkbox (the admin offers no action), so the cell offsets
# start at zero.
DRAFTS_COLUMNS = [
    'id', 'network', 'kind', 'status', 'campaign', 'target_person', 'created_at', 'sent_at',
    'last_failure', 'rejection_reason',
]

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.contrib.admin.filters import SimpleListFilter
from social.models import Drafts

model_admin = admin.site._registry[Drafts]
column = getattr(model_admin, 'last_failure', None)

filters = []
for entry in model_admin.list_filter:
    if not isinstance(entry, type):
        filters.append({'kind': 'field', 'name': entry})
        continue
    spec = entry(None, {}, Drafts, model_admin)
    filters.append({
        'kind': 'filter',
        'class': entry.__name__,
        'is_simple_list_filter': issubclass(entry, SimpleListFilter),
        'title': spec.title,
        'parameter_name': spec.parameter_name,
        'lookups': [list(pair) for pair in spec.lookups(None, model_admin)],
    })

print(json.dumps({
    'list_display': list(model_admin.list_display),
    'list_select_related': list(model_admin.list_select_related),
    'filters': filters,
    'column': {
        'description': getattr(column, 'short_description', None),
        'ordering': getattr(column, 'admin_order_field', None),
    } if column is not None else None,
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

OPERATOR = 'draft-failures-tests-operator'

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')
SECTION = re.compile(r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', re.S)
ITEM = re.compile(r'<li([^>]*)>(.*?)</li>', re.S)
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


def sidebar_of(body):
    if '<nav id="changelist-filter"' not in body:
        return []
    nav = body.split('<nav id="changelist-filter"')[1].split('</nav>')[0]
    sections = []
    for title, section in SECTION.findall(nav):
        choices = []
        for attributes, item in ITEM.findall(section):
            link = CHOICE.search(item)
            if link is None:
                continue
            choices.append({
                'href': entities.unescape(link.group(1)),
                'label': text_of(link.group(2)),
                'selected': 'selected' in attributes,
            })
        sections.append({'title': title, 'choices': choices})
    return sections
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_drafts_changelist') + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filters': sidebar_of(body),
}, ensure_ascii=False))
"""

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_drafts_changelist')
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
    username='draft-failures-tests-operator',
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
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        _reseed()
        for table in ('addons', 'drafts'):
            assert table in database.tables(), f'schema.sql did not load {table}'
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _draft(body, status='waiting', failed_at=None, fail_addon=None, fail_reason=None):
    database.sql(
        """insert into drafts (network, kind, status, body, failed_at, fail_addon, fail_reason)
           values ('linkedin', 'dm', %s, %s, %s, %s, %s)""",
        (status, body, failed_at, fail_addon, fail_reason),
    )


def _reseed():
    """The fixture as every example expects it, rebuilt rather than patched."""
    database.sql('delete from drafts')
    database.sql('delete from addons')
    for name in (RUNNER_A, RUNNER_B):
        database.sql('insert into addons (name) values (%s)', (name,))
    _draft(ATTRIBUTED, failed_at='2026-12-10 14:02:00+00', fail_addon=RUNNER_A, fail_reason='x')
    _draft(ATTRIBUTED_B, failed_at='2026-12-09 08:30:00+00', fail_addon=RUNNER_B, fail_reason='y')
    _draft(UNATTRIBUTED, failed_at='2026-12-08 23:59:00+00', fail_reason='z')
    _draft(CLEAN)
    # Failed once, then re-approved and sent: nothing clears the record, so it
    # still reads as a failure on record.
    _draft(
        SENT_AFTER, status='sent', failed_at='2026-12-07 10:00:00+00', fail_addon=RUNNER_A,
        fail_reason='w',
    )


# --- the metadata half -----------------------------------------------------


class DraftFailureDeclarationTest(unittest.TestCase):
    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_last_failure_column_has_an_english_header_and_sorts_by_failed_at(self):
        self.assertIn('last_failure', self.declared['list_display'])
        column = self.declared['column']
        self.assertIsNotNone(column, 'the changelist must offer a last failure column')
        self.assertEqual(column['description'], 'last failure')
        self.assertEqual(column['ordering'], 'failed_at')

    def test_the_failure_filters_are_declared_after_the_existing_four(self):
        names = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        self.assertEqual(
            names,
            ['status', 'network', 'kind', 'campaign', 'fail_addon', 'FailureOnRecordFilter'],
        )

    def test_the_last_attempt_filter_has_one_honestly_labelled_choice(self):
        spec = self.declared['filters'][-1]
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], FILTER_TITLE)
        self.assertEqual(spec['lookups'], [['recorded', FILTER_LABEL]])
        # A last-attempt record, not a live state.
        self.assertNotIn('currently', spec['lookups'][0][1].lower())

    def test_fail_addon_is_not_joined_into_the_changelist_query(self):
        # The cell reads `fail_addon_id` off the row (`addons.name` is the key).
        self.assertNotIn('fail_addon', self.declared['list_select_related'])


# --- the rendered half -----------------------------------------------------


class ChangelistTestCase(unittest.TestCase):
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

    def changelist(self, query=''):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY=query)
        self.assertEqual(page['status'], 200, f'the drafts changelist must render ({query!r})')
        self.assertTrue(page['rows'], 'the drafts changelist rendered no row')
        for row in page['rows']:
            self.assertEqual(
                len(row),
                len(DRAFTS_COLUMNS),
                f'a drafts row has {len(row)} cells, expected {len(DRAFTS_COLUMNS)}',
            )
        return page

    def failure_of(self, page, body):
        """The last-failure cell of the draft whose body is `body`.

        The body is not a column, so the row is found through the id the
        database assigned to it.
        """
        draft_id = str(
            database.sql('select id from drafts where body = %s', (body,))[0]['id']
        )
        matches = [r for r in page['rows'] if r[DRAFTS_COLUMNS.index('id')] == draft_id]
        self.assertEqual(len(matches), 1, f'expected one row for draft {draft_id}')
        return matches[0][DRAFTS_COLUMNS.index('last_failure')]

    def ids_of(self, page):
        return sorted(r[DRAFTS_COLUMNS.index('id')] for r in page['rows'])

    def ids_for(self, *bodies):
        return sorted(
            str(database.sql('select id from drafts where body = %s', (body,))[0]['id'])
            for body in bodies
        )

    def section(self, page, title):
        sections = [s for s in page['filters'] if s['title'] == title]
        self.assertEqual(len(sections), 1, f'no {title!r} filter in {page["filters"]!r}')
        return sections[0]


class LastFailureColumnTest(ChangelistTestCase):
    def test_an_attributed_failure_shows_the_time_and_the_add_on(self):
        page = self.changelist()
        self.assertEqual(self.failure_of(page, ATTRIBUTED), f'2026-12-10 14:02 by {RUNNER_A}')
        self.assertEqual(self.failure_of(page, ATTRIBUTED_B), f'2026-12-09 08:30 by {RUNNER_B}')

    def test_a_failure_reported_without_an_add_on_says_no_add_on(self):
        page = self.changelist()
        self.assertEqual(self.failure_of(page, UNATTRIBUTED), '2026-12-08 23:59 (no add-on)')

    def test_a_draft_that_never_failed_shows_the_admin_empty_marker(self):
        page = self.changelist()
        self.assertEqual(self.failure_of(page, CLEAN), EMPTY_MARKER)

    def test_a_failure_is_still_shown_after_the_draft_was_sent(self):
        # Nothing clears the record on re-approval, and the column says "last
        # failure", so it must keep showing.
        page = self.changelist()
        self.assertEqual(self.failure_of(page, SENT_AFTER), f'2026-12-07 10:00 by {RUNNER_A}')


class FailureFiltersTest(ChangelistTestCase):
    def test_the_sidebar_offers_the_last_attempt_choice_with_its_own_link(self):
        page = self.changelist()
        choices = self.section(page, FILTER_TITLE)['choices']
        self.assertEqual([c['label'] for c in choices], ['All', FILTER_LABEL])
        self.assertEqual(choices[1]['href'], '?failure=recorded')

    def test_the_last_attempt_choice_selects_exactly_the_drafts_with_a_failure_on_record(self):
        page = self.changelist()
        href = [
            c['href'] for c in self.section(page, FILTER_TITLE)['choices']
            if c['label'] == FILTER_LABEL
        ][0]
        found = self.changelist(href)
        self.assertEqual(
            self.ids_of(found),
            self.ids_for(ATTRIBUTED, ATTRIBUTED_B, UNATTRIBUTED, SENT_AFTER),
        )
        for row in found['rows']:
            self.assertNotEqual(row[DRAFTS_COLUMNS.index('last_failure')], EMPTY_MARKER)
        selected = [c['label'] for c in self.section(found, FILTER_TITLE)['choices'] if c['selected']]
        self.assertEqual(selected, [FILTER_LABEL])

    def test_the_fail_addon_filter_offers_each_add_on_and_selects_only_its_reports(self):
        page = self.changelist()
        choices = self.section(page, FAIL_ADDON_TITLE)['choices']
        # Django's own related-field filter labels each add-on with its status
        # and ends with the empty marker for rows naming none.
        by_label = {c['label']: c for c in choices}
        self.assertEqual(choices[0]['label'], 'All')
        self.assertIn(f'{RUNNER_A} [active]', by_label)
        self.assertIn(f'{RUNNER_B} [active]', by_label)
        expected = {
            f'{RUNNER_A} [active]': (RUNNER_A, self.ids_for(ATTRIBUTED, SENT_AFTER)),
            f'{RUNNER_B} [active]': (RUNNER_B, self.ids_for(ATTRIBUTED_B)),
        }
        for label, (addon, ids) in expected.items():
            with self.subTest(addon=addon):
                found = self.changelist(by_label[label]['href'])
                self.assertEqual(self.ids_of(found), ids)
                self.assertTrue(
                    all(
                        row[DRAFTS_COLUMNS.index('last_failure')].endswith(f'by {addon}')
                        for row in found['rows']
                    )
                )

    def test_an_unknown_last_attempt_value_narrows_nothing_and_renders_200(self):
        everyone = self.ids_for(ATTRIBUTED, ATTRIBUTED_B, UNATTRIBUTED, CLEAN, SENT_AFTER)
        for query in ('?failure=nonsense', '?failure='):
            with self.subTest(query=query):
                page = self.changelist(query)
                self.assertEqual(self.ids_of(page), everyone)
                self.assertEqual(
                    [c['label'] for c in self.section(page, FILTER_TITLE)['choices'] if c['selected']],
                    [],
                )

    def test_the_changelist_costs_the_same_queries_at_five_drafts_and_at_sixty(self):
        before = self.probe(QUERY_COUNT)
        # Every volume draft carries an attributed failure, so a per-row fetch
        # of the add-on would be unmissable.
        database.sql(
            """insert into drafts (network, kind, status, body, failed_at, fail_addon, fail_reason)
               select 'linkedin', 'dm', 'waiting', %s || g, '2026-12-01 10:00+00', %s, 'v'
               from generate_series(1, %s) g""",
            (VOLUME_BODY_PREFIX, RUNNER_A, VOLUME),
        )
        after = self.probe(QUERY_COUNT)

        self.assertEqual(before['status'], 200)
        self.assertEqual(before['rows'], 5)
        self.assertEqual(after['rows'], 5 + VOLUME)
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'the changelist grew a query per row: {before["queries"]} → {after["queries"]}',
        )


if __name__ == '__main__':
    unittest.main()
