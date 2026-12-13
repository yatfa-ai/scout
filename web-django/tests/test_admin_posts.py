"""The stored-post record on the ops surface: the `Posts` model and its view-only admin.

A post is a post, comment or repost stored for one person (`schema.sql`'s
`posts`, `social.models.Posts`). `soc post` (`bin/soc.mjs`) is the one writer
and owns the rules that go with writing one (the upsert on `url`, the add-on
last-writer rule), so the admin only reads them. What made the model necessary
is the delete collector: the table was unmodelled, Django could not see that
`posts.person` references `people`, and deleting a person who had a stored post
passed the confirm page and ended in a database refusal (500). The
delete-refusal arm of that lives in `tests/test_admin_delete_protects_references.py`,
where the person fixture is.

Seven claims, each the behaviour rather than a configuration tuple:

  1. the model's kind vocabulary is the CHECK constraint of `schema.sql`'s
     `posts` table, read out of that file by the test itself, so the admin
     offers exactly what the database accepts; `person` and `addon` are the
     schema columns and `PROTECT` mirrors the plain `REFERENCES`;
  2. the admin is registered, view-only (no add, change or delete, no bulk
     action) and offers the pinned columns, newest stored first (`-id`: a
     descending `published_at` would put every undated post at the top, since
     Postgres sorts NULLs first);
  3. the changelist shows one row per post by its CELLS: a date, a reaction
     count or an add-on that was not observed is the empty marker while a
     measured `0` renders `0`, the link is an anchor only for an http(s) address,
     and the kind and add-on filters and the url / text / person-name search
     return only the rows asked for;
  4. the detail page shows the whole text and the collected stamp and offers
     no Save button and no input at all;
  5. every write door (add, change, delete; GET or POST) answers 403 and the
     row is unchanged afterwards;
  6. the changelist costs the same statements at any number of rows: `person`
     renders the related row's label, so without `list_select_related` every
     row would cost one more query;
  7. the schema CHECKs of `reactions` and `comments` (>= 0) are mirrored by an
     unsigned model field, so the model never offers what the table refuses.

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

SCRATCH_DB = f'scout_django_posts_test_{os.getpid()}'

OPERATOR = 'posts-tests-operator'

ANNA = 'li:anna'
ANNA_NAME = 'Anna Petrova'
BORIS = 'li:boris'
BORIS_NAME = 'Boris Smirnov'

ADDON = 'runner-a'

# Longer than the changelist's preview limit, so the cell must truncate while
# the detail page keeps the whole text.
LONG_TEXT = (
    'We rebuilt the approval queue so that nothing is sent without a person reading it first, '
    'and the part nobody expected to matter was the page that shows what was stored for each person'
)

# Not an http(s) address, so the link column must NOT make an anchor of it.
UNSAFE_URL = 'javascript:alert(1)'

# Pinned whole, the convention of `tests/test_admin_read_surface.py`.
POSTS_LISTING = {
    'list_display': [
        'id', 'person', 'kind', 'published_at', 'link', 'text_preview', 'reactions',
        'comments', 'addon_name', 'collected_at',
    ],
    'list_filter': ['kind', 'addon'],
    'search_fields': ['url', 'text', 'person__name'],
    'list_select_related': ['person'],
    'readonly_fields': ['collected_at'],
    'ordering': ['-id'],
}
COLUMNS = len(POSTS_LISTING['list_display'])

# The cells of a row, by position in `list_display`.
ID, PERSON, KIND, PUBLISHED, LINK, TEXT, REACTIONS, COMMENTS, ADDON_CELL, COLLECTED = range(COLUMNS)

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Posts


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()

model_admin = admin.site._registry[Posts]
person = Posts._meta.get_field('person')
addon = Posts._meta.get_field('addon')


def column(name):
    field = Posts._meta.get_field(name)
    return {
        'null': field.null,
        'db_default': type(field.db_default).__name__ if field.has_db_default() else None,
        'editable': field.editable,
        'type': type(field).__name__,
    }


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
    'kind_choices': [value for value, _ in Posts._meta.get_field('kind').choices],
    'person_on_delete': person.remote_field.on_delete.__name__,
    'person_column': person.db_column,
    'person_target': person.related_model.__name__,
    'person_null': person.null,
    'addon_on_delete': addon.remote_field.on_delete.__name__,
    'addon_column': addon.db_column,
    'addon_target': addon.related_model.__name__,
    'addon_null': addon.null,
    'addon_editable': addon.editable,
    'published_at': column('published_at'),
    'reactions': column('reactions'),
    'comments': column('comments'),
    'collected_at': column('collected_at'),
    'text_null': Posts._meta.get_field('text').null,
    'parent_url_null': Posts._meta.get_field('parent_url').null,
    'managed': Posts._meta.managed,
    'table': Posts._meta.db_table,
    'str': str(Posts(kind='comment', url='https://example.com/p/1')),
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

OPERATOR = 'posts-tests-operator'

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
response = operator_client().get(reverse('admin:social_posts_changelist') + query)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'hrefs': re.findall(r'<a href="([^"]+)" target="_blank" rel="noopener">', body),
    'action_input': 'name="action"' in body,
    'checkbox': 'name="_selected_action"' in body,
    'add_link': '/admin/social/posts/add/' in body,
}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_posts_change', args=[os.environ['PROBE_ID']])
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
form = body.split('id="posts_form"')[-1].split('</form>')[0]
print(json.dumps({
    'status': response.status_code,
    'save_button': 'name="_save"' in body,
    'inputs': len(re.findall(
        r'<(?:input|select|textarea)\\b(?![^>]*csrfmiddlewaretoken)', form
    )) if 'id="posts_form"' in body else 0,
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
url = reverse('admin:social_posts_changelist')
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
    username='posts-tests-operator',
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
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s), (%s, %s, %s)',
            (ANNA, ANNA_NAME, 'linkedin', BORIS, BORIS_NAME, 'x'),
        )
        database.sql(
            'insert into addons (name, note) values (%s, %s)', (ADDON, 'files posts')
        )
        # Stored first: dated, a MEASURED zero reaction count, three comments, filed by an add-on.
        database.sql(
            """insert into posts
                 (person, url, kind, text, published_at, reactions, comments, addon)
               values (%s, 'https://example.com/anna/1', 'post', 'a short post',
                       '2026-12-01 10:00:00+00', 0, 3, %s)""",
            (ANNA, ADDON),
        )
        # Stored second: nothing observed — no date, no counts, no add-on, a long text.
        database.sql(
            """insert into posts (person, url, kind, text)
               values (%s, 'https://example.com/boris/2', 'comment', %s)""",
            (BORIS, LONG_TEXT),
        )
        # Stored last: dated, an address that must not become a link.
        database.sql(
            """insert into posts (person, url, kind, text, published_at, reactions, comments)
               values (%s, %s, 'repost', 'a repost', '2026-12-02 08:30:00+00', 7, 0)""",
            (BORIS, UNSAFE_URL),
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


def _schema_kind_values():
    """The values `schema.sql` allows in `posts.kind`, read from the file."""
    schema = _db.SCHEMA_SQL.read_text(encoding='utf-8')
    table = schema.split('CREATE TABLE IF NOT EXISTS posts (')[1].split(');')[0]
    found = re.search(r'\bkind\s+text[^,]*CHECK \(kind IN \(([^)]*)\)\)', table)
    assert found, 'posts.kind has no CHECK ... IN (...) in schema.sql'
    return re.findall(r"'([^']*)'", found.group(1))


def _post(url):
    rows = database.sql('select * from posts where url = %s', (url,))
    assert len(rows) == 1, f'post {url!r} must exist'
    return rows[0]


class PostsAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the model offers, and what the admin may not do."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_model_is_the_unmanaged_posts_table(self):
        self.assertEqual((self.admin['managed'], self.admin['table']), (False, 'posts'))

    def test_the_model_offers_exactly_the_kinds_schema_sql_accepts(self):
        self.assertEqual(self.admin['kind_choices'], _schema_kind_values())

    def test_the_person_key_is_the_schema_column_and_protects_its_posts(self):
        self.assertEqual(self.admin['person_column'], 'person')
        self.assertEqual(self.admin['person_target'], 'People')
        self.assertEqual(self.admin['person_on_delete'], 'PROTECT')
        self.assertFalse(self.admin['person_null'], 'posts.person is NOT NULL')

    def test_the_addon_key_is_the_schema_column_nullable_protected_and_not_a_form_field(self):
        self.assertEqual(self.admin['addon_column'], 'addon')
        self.assertEqual(self.admin['addon_target'], 'Addons')
        self.assertEqual(self.admin['addon_on_delete'], 'PROTECT')
        self.assertTrue(self.admin['addon_null'], 'a post filed without --addon names none')
        self.assertFalse(self.admin['addon_editable'], 'a record, not a field to type')

    def test_a_date_or_count_nobody_observed_is_null_and_never_defaulted(self):
        # NULL says "not observed" and a default would say something that was
        # never measured; `published_at` in particular is never "now".
        for name in ('published_at', 'reactions', 'comments'):
            with self.subTest(column=name):
                declared = self.admin[name]
                self.assertTrue(declared['null'])
                self.assertIsNone(declared['db_default'])
        self.assertTrue(self.admin['text_null'])
        self.assertTrue(self.admin['parent_url_null'])

    def test_the_counts_are_unsigned_like_their_schema_checks(self):
        for name in ('reactions', 'comments'):
            with self.subTest(column=name):
                self.assertEqual(self.admin[name]['type'], 'PositiveIntegerField')

    def test_the_collected_stamp_is_the_databases_to_fill(self):
        stamp = self.admin['collected_at']
        self.assertEqual(stamp['db_default'], 'Now')
        self.assertFalse(stamp['editable'])
        self.assertFalse(stamp['null'])

    def test_a_post_reads_as_its_kind_and_address(self):
        self.assertEqual(self.admin['str'], 'comment: https://example.com/p/1')

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual({key: self.admin[key] for key in POSTS_LISTING}, POSTS_LISTING)
        self.assertEqual(self.admin['class'], 'PostsAdmin')

    def test_the_admin_is_view_only_and_offers_no_bulk_action(self):
        self.assertEqual(
            (self.admin['add'], self.admin['change'], self.admin['delete'], self.admin['view']),
            (False, False, False, True),
        )
        self.assertEqual(self.admin['actions'], [])


class PostsRenderedTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)


class PostsChangelistTest(PostsRenderedTestCase):
    def _by_kind(self, page):
        for row in page['rows']:
            self.assertEqual(
                len(row), COLUMNS, f'a post row is {COLUMNS} cells wide: {row}'
            )
        return {row[KIND]: row for row in page['rows']}

    def test_a_row_states_its_person_kind_date_link_text_counts_and_add_on(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertEqual(page['status'], 200)
        by_kind = self._by_kind(page)
        self.assertEqual(set(by_kind), {'post', 'comment', 'repost'})
        post = by_kind['post']
        self.assertEqual(post[PERSON], f'{ANNA_NAME} (linkedin)')
        self.assertIn('2026', post[PUBLISHED])
        self.assertEqual(post[LINK], 'link')
        self.assertEqual(post[TEXT], 'a short post')
        self.assertEqual((post[REACTIONS], post[COMMENTS]), ('0', '3'))
        self.assertEqual(post[ADDON_CELL], ADDON)
        self.assertRegex(post[COLLECTED], r'2\d{3}|\w+')

    def test_a_date_or_count_that_was_not_observed_is_the_empty_marker_and_a_measured_zero_is_zero(self):
        by_kind = self._by_kind(self.probe(RENDER_CHANGELIST))
        unobserved = by_kind['comment']
        # `-` is the admin's own empty marker. A published date of "now" or a
        # `0` here would state something nobody observed.
        self.assertEqual(unobserved[PUBLISHED], '-')
        self.assertEqual(unobserved[REACTIONS], '-')
        self.assertEqual(unobserved[COMMENTS], '-')
        self.assertEqual(unobserved[ADDON_CELL], '-')
        # The measured zeros of the other two rows are NOT the marker.
        self.assertEqual(by_kind['post'][REACTIONS], '0')
        self.assertEqual(by_kind['repost'][COMMENTS], '0')

    def test_the_link_is_an_anchor_only_for_an_http_address(self):
        page = self.probe(RENDER_CHANGELIST)
        by_kind = self._by_kind(page)
        self.assertEqual(
            sorted(page['hrefs']),
            ['https://example.com/anna/1', 'https://example.com/boris/2'],
        )
        # The unsafe address is shown as text, never as an `href`.
        self.assertEqual(by_kind['repost'][LINK], UNSAFE_URL)
        self.assertNotIn(UNSAFE_URL, page['hrefs'])

    def test_a_long_text_is_cut_in_the_list_and_whole_on_the_detail_page(self):
        cell = self._by_kind(self.probe(RENDER_CHANGELIST))['comment'][TEXT]
        self.assertTrue(cell.endswith('…'), f'the list shows a preview: {cell!r}')
        self.assertLess(len(cell), len(LONG_TEXT))
        self.assertTrue(LONG_TEXT.startswith(cell[:-1]))

    def test_the_newest_stored_post_is_first_even_when_an_undated_one_sorts_first_in_postgres(self):
        # `-published_at` would put the undated comment on top (NULLs sort
        # first on a descending order in Postgres). Ordering by `-id` lists
        # the posts newest stored first: the repost, the comment, the post.
        page = self.probe(RENDER_CHANGELIST)
        self._by_kind(page)
        self.assertEqual([row[KIND] for row in page['rows']], ['repost', 'comment', 'post'])

    def test_the_kind_filter_returns_only_the_comment(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?kind__exact=comment')
        self.assertEqual(page['status'], 200)
        self.assertEqual([row[KIND] for row in page['rows']], ['comment'])

    def test_the_add_on_filter_returns_only_the_posts_that_add_on_filed(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY=f'?addon__name__exact={ADDON}')
        self.assertEqual(page['status'], 200)
        self.assertEqual([row[ADDON_CELL] for row in page['rows']], [ADDON])
        self.assertEqual([row[KIND] for row in page['rows']], ['post'])

    def test_the_search_finds_a_post_by_its_address(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?q=anna%2F1')
        self.assertEqual([row[KIND] for row in page['rows']], ['post'])

    def test_the_search_finds_a_post_by_its_text(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?q=approval+queue')
        self.assertEqual([row[KIND] for row in page['rows']], ['comment'])

    def test_the_search_finds_a_post_by_its_persons_name(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_QUERY='?q=Smirnov')
        self.assertEqual(sorted(row[KIND] for row in page['rows']), ['comment', 'repost'])

    def test_the_changelist_has_no_add_link_no_action_and_no_checkbox(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertFalse(page['add_link'], 'no way to add a post from the admin')
        self.assertFalse(page['action_input'])
        self.assertFalse(page['checkbox'])


class PostsChangelistCostTest(PostsRenderedTestCase):
    COST_ROWS = 40

    def test_the_person_column_adds_no_query_per_row(self):
        # `person` renders the related row's label, so without
        # `list_select_related` every row would cost one more query.
        try:
            few = self.probe(QUERY_COUNT)
            database.sql(
                """insert into posts (person, url, kind)
                   select %s, 'https://example.com/bulk/' || n, 'post'
                     from generate_series(1, %s) n""",
                (ANNA, self.COST_ROWS),
            )
            many = self.probe(QUERY_COUNT)
        finally:
            database.sql("delete from posts where url like 'https://example.com/bulk/%%'")
        self.assertEqual(many['rows'], few['rows'] + self.COST_ROWS)
        self.assertEqual(
            many['queries'], few['queries'],
            f"{few['queries']} statements at {few['rows']} rows, {many['queries']} at {many['rows']}",
        )


class PostsDetailPageTest(PostsRenderedTestCase):
    def test_the_detail_page_shows_the_whole_text_and_offers_no_form_at_all(self):
        row = _post('https://example.com/boris/2')
        page = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=str(row['id']))
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['fields']['text']['value'], LONG_TEXT)
        self.assertEqual(page['fields']['kind']['value'], 'comment')
        self.assertEqual(page['fields']['url']['value'], 'https://example.com/boris/2')
        self.assertEqual(page['fields']['published_at']['value'], '-')
        self.assertRegex(page['fields']['collected_at']['value'], r'\d{4}')
        self.assertFalse(page['save_button'])
        self.assertEqual(page['inputs'], 0, 'no input an operator could type into')
        self.assertEqual(page['controls'], 0, 'the admin is view-only: no button of any kind')


class PostsWriteDoorsTest(PostsRenderedTestCase):
    def request(self, route, args=None, payload=None):
        return self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE=route,
            PROBE_ARGS=json.dumps(args or []),
            PROBE_PAYLOAD=json.dumps(payload),
        )

    def test_every_write_door_is_refused_and_the_row_is_unchanged(self):
        before = _post('https://example.com/anna/1')
        count = len(database.sql('select id from posts'))
        pk = before['id']
        doors = {
            'add (GET)': ('admin:social_posts_add', [], None),
            'add (POST)': (
                'admin:social_posts_add', [],
                {'url': 'https://example.com/x', 'kind': 'post'},
            ),
            'change (POST)': ('admin:social_posts_change', [pk], {'kind': 'repost'}),
            'delete (GET)': ('admin:social_posts_delete', [pk], None),
            'delete (POST)': ('admin:social_posts_delete', [pk], {'post': 'yes'}),
        }
        for what, (route, args, payload) in doors.items():
            with self.subTest(door=what):
                self.assertEqual(self.request(route, args, payload)['status'], 403)
        self.assertEqual(_post('https://example.com/anna/1'), before)
        self.assertEqual(len(database.sql('select id from posts')), count)

    def test_the_bulk_delete_action_finds_nothing_to_run(self):
        pk = _post('https://example.com/anna/1')['id']
        result = self.request(
            'admin:social_posts_changelist', None,
            {'action': 'delete_selected', '_selected_action': [str(pk)], 'post': 'yes'},
        )
        self.assertEqual(result['status'], 200, 'no action to run: the page simply re-renders')
        self.assertEqual(_post('https://example.com/anna/1')['id'], pk)


if __name__ == '__main__':
    unittest.main()
