"""/admin/social/addons/: the `failed` and `replies` figures lead to the rows behind them.

Both targets exist — `DraftsAdmin` filters by `fail_addon`, `InteractionsAdmin`
by `addon` and `direction` — but the add-ons pane showed each figure as a bare
integer, so "runner-a: 1 failure, 1 reply" ended at a number. A positive count
is now an anchor to the changelist that selects exactly the rows it counts.

Six claims, each the behaviour rather than a configuration tuple:

  1. a positive `failed` count is an anchor to the drafts changelist filtered
     by `fail_addon__name__exact` (`addons.name` is the primary key, so not
     `fail_addon__exact`), and the href is exactly that;
  2. a positive `replies` count is an anchor to the interactions changelist
     filtered by `addon__name__exact` AND `direction__exact=in`;
  3. following each href returns a changelist whose rows are the very rows the
     figure counts — the same ids, not merely the same number — and an out-
     direction report of the same add-on is not among them;
  4. an add-on whose count is zero renders a plain `0`, no anchor in the cell;
  5. a name needing escaping (`a&b c`) survives: the href carries it encoded,
     the `&` between the two replies parameters is escaped for HTML, and the
     filter it opens selects that add-on's rows;
  6. the links cost nothing: the name is already on the row, so the changelist
     still issues the five statements a page costs, links on every row.

`sent, last 24h` is deliberately not linked and no example asks for it: it is a
24h window on `drafts.sent_at`, while `interactions.ts` is text and the
Interactions changelist has no equivalent window.

⚠️ Cell HTML is read per column class (`field-failed`, `field-replies`), the
convention of `tests/test_admin_addons.py`, never grepped off the page text.
Expected hrefs are written out literally, not built with the helper under test.

With no reachable Postgres the rendered examples skip honestly.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_addon_links_test_{os.getpid()}'

OPERATOR = 'addon-links-tests-operator'

RUNNER = 'runner-a'
OTHER = 'runner-b'
IMPORTER = 'importer'
AWKWARD = 'a&b c'

DRAFTS_LIST = '/admin/social/drafts/'
INTERACTIONS_LIST = '/admin/social/interactions/'

# What the cell must hold, character for character.
RUNNER_FAILED_CELL = (
    f'<a href="{DRAFTS_LIST}?fail_addon__name__exact=runner-a">1</a>'
)
RUNNER_REPLIES_CELL = (
    f'<a href="{INTERACTIONS_LIST}?addon__name__exact=runner-a&amp;direction__exact=in">1</a>'
)
AWKWARD_FAILED_CELL = (
    f'<a href="{DRAFTS_LIST}?fail_addon__name__exact=a%26b+c">2</a>'
)
AWKWARD_REPLIES_CELL = (
    f'<a href="{INTERACTIONS_LIST}?addon__name__exact=a%26b+c&amp;direction__exact=in">2</a>'
)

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

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*class="([^"]*)"[^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username='addon-links-tests-operator'))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub(' ', fragment)).strip()


def rows_of(body):
    # One dict per result row, keyed by the column class Django puts on each
    # cell (`field-<column>`): the raw cell HTML and its text.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    rows = []
    for row in ROW.findall(table):
        cells = {}
        for classes, inner in CELL.findall(row):
            for name in classes.split():
                if name.startswith('field-'):
                    cells[name[len('field-'):]] = {'html': inner.strip(), 'text': text_of(inner)}
        rows.append(cells)
    return rows
"""

# The add-ons changelist: every row's `failed` and `replies` cells, raw.
RENDER_ADDONS = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_addons_changelist'))
rows = rows_of(response.content.decode('utf-8'))
print(json.dumps({
    'status': response.status_code,
    'cells': {
        row['name']['text']: {
            'failed': row['failed'],
            'replies': row['replies'],
            'sent_24h': row['sent_24h'],
        }
        for row in rows
    },
}, ensure_ascii=False))
"""

# Follow one href exactly as the browser would send it: HTML-unescaped.
FOLLOW = HTTP_PRELUDE + """
href = entities.unescape(os.environ['PROBE_HREF'])
response = operator_client().get(href)
rows = rows_of(response.content.decode('utf-8'))
print(json.dumps({
    'status': response.status_code,
    'ids': sorted(row['id']['text'] for row in rows),
}, ensure_ascii=False))
"""

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_addons_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': len(rows_of(response.content.decode('utf-8'))),
}, ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='addon-links-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

database = None
interaction_count = 0


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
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


def _failed_draft(addon):
    """A draft `soc failed` left behind: back to `waiting` with the trio set."""
    return database.sql(
        """insert into drafts (network, kind, status, body, fail_reason, failed_at, fail_addon)
           values ('linkedin', 'comment', 'waiting', 'a comment', 'rate limited', now(), %s)
           returning id""",
        (addon,),
    )[0]['id']


def _sent_draft():
    return database.sql(
        """insert into drafts (network, kind, status, body, sent_at)
           values ('linkedin', 'comment', 'sent', 'a comment', now()) returning id"""
    )[0]['id']


def _report(addon, direction, draft_id=None):
    global interaction_count
    interaction_count += 1
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, text, draft_id, addon)
           values (%s, '2026-12-09 10:00', 'linkedin', %s, 'comment', 'x', %s, %s)""",
        (f'li-addon-links-{interaction_count:03d}', direction, draft_id, addon),
    )


def _seed():
    for name in (RUNNER, OTHER, IMPORTER, AWKWARD):
        database.sql('insert into addons (name) values (%s)', (name,))
    # runner-a: one failure, one reply — and an OUT report beside the reply,
    # which the replies figure and its link must both leave out.
    _failed_draft(RUNNER)
    _report(RUNNER, 'in')
    _report(RUNNER, 'out', _sent_draft())
    # Another add-on's rows, which neither runner-a link may return.
    _failed_draft(OTHER)
    _report(OTHER, 'in')
    # The awkward name: two of each.
    for _ in range(2):
        _failed_draft(AWKWARD)
        _report(AWKWARD, 'in')
    # `importer` reports nothing at all.


def _ids(sql, addon):
    return sorted(str(row['id']) for row in database.sql(sql, (addon,)))


def _failed_ids(addon):
    return _ids('select id from drafts where fail_addon = %s', addon)


def _reply_ids(addon):
    return _ids("select id from interactions where addon = %s and direction = 'in'", addon)


class AddonFigureLinksTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cells(self, name):
        page = self.probe(RENDER_ADDONS)
        self.assertEqual(page['status'], 200, 'the add-ons changelist must render')
        self.assertIn(name, page['cells'], f'no row for {name!r}')
        return page['cells'][name]

    def follow(self, cell_html):
        href = cell_html.split('href="', 1)[1].split('"', 1)[0]
        found = self.probe(FOLLOW, PROBE_HREF=href)
        self.assertEqual(found['status'], 200, f'{href} must open a changelist, not a redirect')
        return found

    def test_a_positive_failed_count_links_to_the_drafts_that_add_on_reported(self):
        cell = self.cells(RUNNER)['failed']
        self.assertEqual(cell['html'], RUNNER_FAILED_CELL)
        self.assertEqual(cell['text'], '1')

    def test_a_positive_replies_count_links_to_the_in_direction_interactions_it_filed(self):
        cell = self.cells(RUNNER)['replies']
        self.assertEqual(cell['html'], RUNNER_REPLIES_CELL)
        self.assertEqual(cell['text'], '1')

    def test_the_failed_link_opens_exactly_the_drafts_the_figure_counts(self):
        found = self.follow(self.cells(RUNNER)['failed']['html'])
        self.assertEqual(found['ids'], _failed_ids(RUNNER))
        self.assertEqual(len(found['ids']), 1, 'the figure said 1, so the list must hold 1')

    def test_the_replies_link_opens_exactly_the_replies_and_not_the_sends(self):
        found = self.follow(self.cells(RUNNER)['replies']['html'])
        self.assertEqual(found['ids'], _reply_ids(RUNNER))
        self.assertEqual(
            len(found['ids']), 1, 'runner-a also filed an out report; the list must not show it'
        )

    def test_a_link_returns_no_other_add_ons_rows(self):
        # runner-b has one failure and one reply of its own.
        other_failed = set(_failed_ids(OTHER))
        other_replies = set(_reply_ids(OTHER))
        self.assertTrue(other_failed and other_replies, 'the fixture must hold runner-b rows')
        cells = self.cells(RUNNER)
        self.assertFalse(other_failed & set(self.follow(cells['failed']['html'])['ids']))
        self.assertFalse(other_replies & set(self.follow(cells['replies']['html'])['ids']))

    def test_a_zero_count_is_plain_text_with_no_anchor(self):
        cells = self.cells(IMPORTER)
        for column in ('failed', 'replies'):
            with self.subTest(column=column):
                self.assertEqual(cells[column]['html'], '0')
                self.assertNotIn('<a', cells[column]['html'])

    def test_the_24h_send_figure_is_not_a_link(self):
        # Its window has no counterpart on the interactions changelist.
        self.assertNotIn('<a', self.cells(RUNNER)['sent_24h']['html'])

    def test_a_name_with_a_space_and_an_ampersand_round_trips_through_the_filters(self):
        cells = self.cells(AWKWARD)
        self.assertEqual(cells['failed']['html'], AWKWARD_FAILED_CELL)
        self.assertEqual(cells['replies']['html'], AWKWARD_REPLIES_CELL)
        failed = self.follow(cells['failed']['html'])
        replies = self.follow(cells['replies']['html'])
        self.assertEqual(failed['ids'], _failed_ids(AWKWARD))
        self.assertEqual(replies['ids'], _reply_ids(AWKWARD))
        self.assertEqual((len(failed['ids']), len(replies['ids'])), (2, 2))

    def test_the_links_add_no_statement_to_the_changelist(self):
        # Five (session, user, count, count, page) with links on the rows: the
        # absolute figure `tests/test_admin_addons.py` states for plain figures.
        with_links = self.probe(QUERY_COUNT)
        self.assertEqual(with_links['status'], 200)
        self.assertGreaterEqual(with_links['rows'], 4)
        self.assertEqual(with_links['queries'], 5)


if __name__ == '__main__':
    unittest.main()
