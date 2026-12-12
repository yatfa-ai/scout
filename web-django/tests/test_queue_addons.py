"""The add-on pause lever: `queue.pause_addon` / `resume_addon` and `/queue/addons/`.

`bin/soc.mjs#commands.addon` was the only writer of `addons.enabled`, which made
the operator's central stop for a misbehaving add-on a shell-only gesture. This
slice puts the same lever on the web, and these examples pin what makes it safe
to leave there:

  1. the write rules — pause stamps `enabled = false`, the reason (NULL when
     blank) and a DB-side `disabled_at`; resume clears all three; pausing a
     paused add-on and resuming an active one are REFUSED (`queue.NO_CHANGE`)
     and change nothing, so a second Pause cannot overwrite the first
     operator's words;
  2. exactly one row — the named add-on changes, a sibling, `note` and both
     limits do not, and an unknown name changes nothing and registers nothing;
  3. one guarded statement — a single UPDATE whose WHERE clause carries the
     `enabled` precondition, the stamp from the database clock;
  4. the page — one card per registry row in a constant number of statements,
     the controls each state offers, the stated limits of a pause, 405 on a GET
     to a write route, a CSRF token required, anonymous requests refused;
  5. parity with the CLI — a row paused through the web equals one paused with
     `soc addon --enabled false --reason` on the columns the CLI test pins.

The database is a scratch one built from `schema.sql` by `tests/_db.py`, with
the Django tables `migrate` creates on top, as in
`tests/test_queue_transitions.py`. With no reachable Postgres the examples skip
honestly.
"""

import json
import os
import re
import shutil
import subprocess
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, REPO_ROOT, run_probe

SCRATCH_DB = f'scout_django_queue_addons_test_{os.getpid()}'

OPERATOR = 'queue-addons-tests-operator'

REASON = 'sends the same text twice — stopped by hand'

# Every column a pause or a resume could touch by accident: "untouched" is a
# comparison over this shape.
COLUMNS = 'name, enabled, note, disabled_reason, disabled_at, daily_cap, min_gap_min, created_at'

# (name, enabled, note, disabled_reason, daily_cap, min_gap_min). `alpha` is the
# one the examples act on, `beta` the sibling a mass update would sweep along,
# `gamma` is already paused (with limits, so a resume cannot drop them) and
# `delta` carries neither limit, so the page's "none" has a row to read.
FIXTURE = [
    ('alpha', True, 'sends the weekly digest', None, 5, 30),
    ('beta', True, 'the sibling add-on', None, 9, 15),
    ('gamma', False, 'already paused one', 'paused earlier by the operator', 3, 60),
    ('delta', True, None, None, None, None),
]

HTTP_PRELUDE = """
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse


def operator_client(csrf=False):
    client = Client(enforce_csrf_checks=csrf)
    client.force_login(User.objects.get(username='queue-addons-tests-operator'))
    return client
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='queue-addons-tests-operator',
    defaults={'is_staff': True, 'is_active': True},
)
print('ok')
"""

# The two functions straight, with the statements they issue captured.
TRANSITION = """
import json
import os
import django
django.setup()
from django.db import connection
from django.test.utils import CaptureQueriesContext
from social import queue

ACTIONS = {
    'pause': lambda name: queue.pause_addon(name, os.environ.get('PROBE_REASON')),
    'resume': lambda name: queue.resume_addon(name),
}

with CaptureQueriesContext(connection) as captured:
    row = ACTIONS[os.environ['PROBE_ACTION']](os.environ['PROBE_NAME'])

print(json.dumps({
    'returned': None if row is None else row.name,
    'queries': [query['sql'] for query in captured.captured_queries],
    'no_change': queue.NO_CHANGE,
}))
"""

POST_WRITE = HTTP_PRELUDE + """
payload = {'name': os.environ['PROBE_NAME']}
if 'PROBE_REASON' in os.environ:
    payload['reason'] = os.environ['PROBE_REASON']
csrf = os.environ.get('PROBE_CSRF') == '1'
if os.environ.get('PROBE_ANONYMOUS') == '1':
    client = Client(enforce_csrf_checks=csrf)
else:
    client = operator_client(csrf=csrf)

response = client.post(reverse(os.environ['PROBE_ROUTE']), payload)
out = {'status': response.status_code, 'location': response.headers.get('Location')}
if os.environ.get('PROBE_FOLLOW') == '1' and out['location']:
    out['html'] = client.get(out['location']).content.decode('utf-8')
print(json.dumps(out))
"""

RENDER_PAGE = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
client.get(reverse('queue_addons'))  # warm session and content-type caches
with CaptureQueriesContext(connection) as captured:
    response = client.get(reverse('queue_addons'))
print(json.dumps({
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
    'statements': len(captured.captured_queries),
}))
"""

GET_AND_ANONYMOUS = HTTP_PRELUDE + """
staff = operator_client()
anonymous = Client()
routes = ('queue_addons_pause', 'queue_addons_resume')
out = {'staff_get': {name: staff.get(reverse(name)).status_code for name in routes}}
out['anonymous_get'] = {name: anonymous.get(reverse(name)).status_code for name in routes}
response = anonymous.get(reverse('queue_addons'))
out['anonymous_page'] = {
    'status': response.status_code,
    'location': response.headers.get('Location'),
}
print(json.dumps(out))
"""

database = None
baseline = []


def _seed():
    for name, enabled, note, reason, cap, gap in FIXTURE:
        database.sql(
            """insert into addons (name, enabled, note, disabled_reason, disabled_at,
                                   daily_cap, min_gap_min)
               values (%s, %s, %s, %s, case when %s then null else now() end, %s, %s)""",
            (name, enabled, note, reason, enabled, cap, gap),
        )


def _registry():
    return database.sql(f'select {COLUMNS} from addons order by name')


def setUpModule():
    global database, baseline
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        baseline = _registry()
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


class AddonLeverTestCase(unittest.TestCase):
    """Skip without a database; put the registry back after each example."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def tearDown(self):
        if database is None:
            return
        database.sql('delete from addons')
        for row in baseline:
            database.sql(
                f"""insert into addons ({COLUMNS})
                    values (%s, %s, %s, %s, %s, %s, %s, %s)""",
                tuple(row[column] for column in COLUMNS.split(', ')),
            )

    def row(self, name):
        rows = database.sql(f'select {COLUMNS} from addons where name = %s', (name,))
        self.assertEqual(len(rows), 1, f'add-on {name!r} must exist')
        return rows[0]

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def lever(self, action, name, reason=None):
        overrides = {'PROBE_ACTION': action, 'PROBE_NAME': name}
        if reason is not None:
            overrides['PROBE_REASON'] = reason
        return self.probe(TRANSITION, **overrides)

    def post(self, route, name, **overrides):
        return self.probe(POST_WRITE, PROBE_ROUTE=route, PROBE_NAME=name, **overrides)

    def others_unchanged(self, name):
        """Every row except `name` equals its seeded state: the positive control."""
        now = {row['name']: row for row in _registry()}
        for was in baseline:
            if was['name'] == name:
                continue
            with self.subTest(sibling=was['name']):
                self.assertEqual(now[was['name']], was, 'a sibling add-on must be untouched')


class PauseTest(AddonLeverTestCase):
    def test_pause_stamps_enabled_false_the_reason_and_a_database_side_stamp(self):
        self.assertTrue(self.row('alpha')['enabled'])
        clock = database.sql('select now() as now')[0]['now']

        result = self.lever('pause', 'alpha', REASON)

        self.assertEqual(result['returned'], 'alpha')
        row = self.row('alpha')
        self.assertFalse(row['enabled'])
        self.assertEqual(row['disabled_reason'], REASON)
        self.assertIsNotNone(row['disabled_at'], 'disabled_at must be stamped')
        self.assertGreaterEqual(
            row['disabled_at'], clock, 'the stamp must come from the database clock'
        )

    def test_pause_leaves_note_both_limits_and_every_other_add_on_alone(self):
        before = self.row('alpha')
        self.lever('pause', 'alpha', REASON)
        after = self.row('alpha')

        for column in ('note', 'daily_cap', 'min_gap_min', 'created_at', 'name'):
            with self.subTest(column=column):
                self.assertEqual(after[column], before[column])
        self.assertEqual(
            (before['note'], before['daily_cap'], before['min_gap_min']),
            ('sends the weekly digest', 5, 30),
            'positive control: the seeded row carries values a mutant could clobber',
        )
        self.others_unchanged('alpha')

    def test_a_blank_reason_stores_null_not_an_empty_string(self):
        for reason in ('', None):
            with self.subTest(reason=reason):
                self.lever('pause', 'alpha', reason)
                row = self.row('alpha')
                self.assertFalse(row['enabled'])
                self.assertIsNone(row['disabled_reason'])
                self.tearDown()

    def test_pausing_a_paused_add_on_is_refused_and_keeps_the_first_reason_and_stamp(self):
        before = self.row('gamma')
        self.assertFalse(before['enabled'])

        result = self.lever('pause', 'gamma', 'a second operator, a second reason')

        self.assertIsNone(result['returned'], 'a repeated pause must be refused')
        self.assertEqual(self.row('gamma'), before, 'a refused pause must change no column')
        self.others_unchanged('gamma')

    def test_pausing_an_unknown_name_changes_nothing_and_registers_nothing(self):
        result = self.lever('pause', 'no-such-addon', REASON)

        self.assertIsNone(result['returned'])
        self.assertEqual(_registry(), baseline, 'the registry must be byte-identical')
        self.assertEqual(
            database.sql("select count(*) as n from addons where name = 'no-such-addon'")[0]['n'],
            0,
        )

    def test_the_web_route_answers_a_refusal_with_no_change_and_a_redirect_back(self):
        out = self.post('queue_addons_pause', 'gamma', PROBE_FOLLOW='1', PROBE_REASON='again')

        self.assertEqual(out['status'], 302)
        self.assertEqual(out['location'], '/queue/addons/')
        self.assertIn(
            self.lever('pause', 'gamma')['no_change'], out['html'],
            'the refusal must be visible on the page, not silent',
        )
        self.assertEqual(self.row('gamma')['disabled_reason'], 'paused earlier by the operator')


class ResumeTest(AddonLeverTestCase):
    def test_resume_clears_the_reason_and_the_stamp_and_turns_the_add_on_on(self):
        before = self.row('gamma')
        self.assertIsNotNone(before['disabled_reason'])
        self.assertIsNotNone(before['disabled_at'])

        result = self.lever('resume', 'gamma')

        self.assertEqual(result['returned'], 'gamma')
        row = self.row('gamma')
        self.assertTrue(row['enabled'])
        self.assertIsNone(row['disabled_reason'], 'a resumed add-on carries no stale reason')
        self.assertIsNone(row['disabled_at'], 'a resumed add-on carries no stale stamp')
        for column in ('note', 'daily_cap', 'min_gap_min', 'created_at'):
            with self.subTest(column=column):
                self.assertEqual(row[column], before[column])
        self.others_unchanged('gamma')

    def test_resuming_an_active_add_on_is_refused_and_changes_nothing(self):
        before = self.row('alpha')
        self.assertTrue(before['enabled'])

        result = self.lever('resume', 'alpha')

        self.assertIsNone(result['returned'])
        self.assertEqual(self.row('alpha'), before)
        self.others_unchanged('alpha')

    def test_resuming_an_unknown_name_changes_nothing_and_registers_nothing(self):
        result = self.lever('resume', 'no-such-addon')

        self.assertIsNone(result['returned'])
        self.assertEqual(_registry(), baseline)


class OneGuardedStatementTest(AddonLeverTestCase):
    DB_SIDE_CLOCK = 'STATEMENT_TIMESTAMP()'

    def updates(self, action, name, **kwargs):
        queries = self.lever(action, name, **kwargs)['queries']
        self.assertTrue(
            queries[0].lstrip().upper().startswith('UPDATE'),
            f'{action} must write first: no row is loaded before the guarded UPDATE, '
            f'got {queries[0]!r}',
        )
        updates = [q for q in queries if q.lstrip().upper().startswith('UPDATE')]
        self.assertEqual(len(updates), 1, f'{action} must be exactly one UPDATE: {updates}')
        return updates[0]

    def test_pause_is_one_update_whose_where_clause_carries_enabled_true(self):
        head, _, where = self.updates('pause', 'alpha', reason=REASON).partition(' WHERE ')
        # Django renders a boolean column filter bare: `enabled=True` is the column itself.
        self.assertRegex(
            where, r'(?<!NOT )"addons"\."enabled"', f'pause must admit only an active add-on: {where!r}'
        )
        self.assertNotIn('NOT "addons"."enabled"', where)
        self.assertIn(
            self.DB_SIDE_CLOCK, head.upper(), f'disabled_at must be the database clock: {head!r}'
        )

    def test_resume_is_one_update_whose_where_clause_carries_enabled_false(self):
        head, _, where = self.updates('resume', 'gamma').partition(' WHERE ')
        self.assertIn(
            'NOT "addons"."enabled"', where, f'resume must admit only a paused add-on: {where!r}'
        )
        self.assertNotIn(self.DB_SIDE_CLOCK, head.upper(), 'resume stamps nothing')


class PageTest(AddonLeverTestCase):
    def render(self):
        out = self.probe(RENDER_PAGE)
        self.assertEqual(out['status'], 200)
        return out

    def cards(self, html):
        """The page cut into one chunk per add-on, keyed by its name."""
        chunks = re.findall(r'<article class="card[^"]*">.*?</article>', html, re.S)
        found = {}
        for chunk in chunks:
            name = re.search(r'<h2>(.*?)</h2>', chunk).group(1)
            found[name] = chunk
        return found

    def test_one_card_per_registry_row_ordered_by_name(self):
        html = self.render()['html']
        self.assertEqual(list(self.cards(html)), ['alpha', 'beta', 'delta', 'gamma'])
        self.assertEqual(
            [m.group(1) for m in re.finditer(r'<h2>(.*?)</h2>', html)],
            ['alpha', 'beta', 'delta', 'gamma'],
        )

    def test_an_active_card_offers_pause_with_a_reason_and_a_paused_card_offers_resume(self):
        cards = self.cards(self.render()['html'])

        alpha = cards['alpha']
        self.assertIn('Active', alpha)
        self.assertIn('action="/queue/addons/pause/"', alpha)
        self.assertIn('name="reason"', alpha)
        self.assertNotIn('/queue/addons/resume/', alpha)
        self.assertIn('csrfmiddlewaretoken', alpha)

        gamma = cards['gamma']
        self.assertIn('Paused', gamma)
        self.assertIn('paused earlier by the operator', gamma, 'the reason must be shown')
        self.assertRegex(gamma, r'since \d{4}-\d{2}-\d{2} \d{2}:\d{2}', 'and since when')
        self.assertIn('action="/queue/addons/resume/"', gamma)
        self.assertNotIn('/queue/addons/pause/', gamma)
        self.assertNotIn('name="reason"', gamma)

    def test_limits_are_read_only_and_none_reads_none(self):
        cards = self.cards(self.render()['html'])

        self.assertIn('daily cap: 5', cards['alpha'])
        self.assertIn('minimum gap: 30 min', cards['alpha'])
        self.assertIn('daily cap: none', cards['delta'])
        self.assertIn('minimum gap: none', cards['delta'])
        for name, card in cards.items():
            with self.subTest(addon=name):
                self.assertNotIn('daily_cap', card, 'no limit field is editable here')
                self.assertNotIn('min_gap', card)

    def test_a_card_links_to_the_admin_not_to_a_bare_relative_path(self):
        html = self.render()['html']
        hrefs = re.findall(r'href="([^"]*)"', html)
        self.assertIn('/admin/social/addons/', hrefs, 'the changelist link')
        for href in hrefs:
            with self.subTest(href=href):
                self.assertRegex(href, r'^(/|https?://)', 'every href must be root-relative')

    def test_the_page_states_what_a_pause_does_and_does_not_do(self):
        html = self.render()['html']
        self.assertIn('soc approved --addon', html)
        self.assertIn('handed nothing', html)
        self.assertIn('does not recall', html)
        self.assertIn('reports from a paused add-on', html)
        self.assertIn('are still accepted', html)
        self.assertIn('soc addon', html)

    def test_the_page_reads_the_registry_in_a_constant_number_of_statements(self):
        few = self.render()['statements']
        for index in range(30):
            database.sql(
                "insert into addons (name, note, daily_cap) values (%s, 'bulk', %s)",
                (f'bulk-{index:02d}', index),
            )
        many = self.render()
        self.assertEqual(len(self.cards(many['html'])), 34)
        self.assertEqual(
            many['statements'], few, 'the statement count must not grow with the registry'
        )

    def test_the_queue_page_links_to_the_add_ons_page(self):
        out = self.probe(HTTP_PRELUDE + """
response = operator_client().get(reverse('queue'))
print(json.dumps({'html': response.content.decode('utf-8')}))
""")
        self.assertIn('href="/queue/addons/"', out['html'])


class RoutesTest(AddonLeverTestCase):
    def test_a_get_to_a_write_route_is_405_and_an_anonymous_visitor_is_sent_to_login(self):
        out = self.probe(GET_AND_ANONYMOUS)

        self.assertEqual(out['staff_get'], {'queue_addons_pause': 405, 'queue_addons_resume': 405})
        self.assertEqual(
            out['anonymous_get'], {'queue_addons_pause': 405, 'queue_addons_resume': 405},
            'require_POST sits outside the auth gate, so a GET is 405 for every caller',
        )
        self.assertEqual(out['anonymous_page']['status'], 302)
        self.assertTrue(out['anonymous_page']['location'].startswith('/admin/login/'))
        self.assertEqual(_registry(), baseline)

    def test_an_anonymous_post_is_redirected_to_login_and_writes_nothing(self):
        for route, name in (('queue_addons_pause', 'alpha'), ('queue_addons_resume', 'gamma')):
            with self.subTest(route=route):
                out = self.post(route, name, PROBE_ANONYMOUS='1', PROBE_REASON='nope')
                self.assertEqual(out['status'], 302)
                self.assertTrue(out['location'].startswith('/admin/login/'), out['location'])
                self.assertEqual(_registry(), baseline)

    def test_a_post_without_a_csrf_token_is_refused_and_writes_nothing(self):
        for route, name in (('queue_addons_pause', 'alpha'), ('queue_addons_resume', 'gamma')):
            with self.subTest(route=route):
                out = self.post(route, name, PROBE_CSRF='1')
                self.assertEqual(out['status'], 403)
                self.assertEqual(_registry(), baseline)

    def test_the_post_routes_pause_and_resume_one_add_on_and_redirect_back(self):
        paused = self.post('queue_addons_pause', 'alpha', PROBE_REASON=REASON)
        self.assertEqual((paused['status'], paused['location']), (302, '/queue/addons/'))
        self.assertFalse(self.row('alpha')['enabled'])
        self.assertEqual(self.row('alpha')['disabled_reason'], REASON)
        self.others_unchanged('alpha')

        resumed = self.post('queue_addons_resume', 'alpha')
        self.assertEqual((resumed['status'], resumed['location']), (302, '/queue/addons/'))
        self.assertTrue(self.row('alpha')['enabled'])
        self.assertEqual(_registry(), baseline, 'pause then resume restores the registry')

    def test_a_post_with_no_name_changes_nothing(self):
        out = self.probe(HTTP_PRELUDE + """
response = operator_client().post(reverse('queue_addons_pause'), {})
print(json.dumps({'status': response.status_code}))
""")
        self.assertEqual(out['status'], 302)
        self.assertEqual(_registry(), baseline)


@unittest.skipUnless(shutil.which('node'), 'node is needed to run `soc addon` for the parity check')
class MatchesTheCliTest(AddonLeverTestCase):
    """A row paused through the web equals one paused with `soc addon`."""

    PINNED = ('enabled', 'disabled_reason', 'note', 'daily_cap', 'min_gap_min')

    def soc(self, *args):
        env = dict(os.environ, DATABASE_URL=database.url)
        result = subprocess.run(
            ['node', str(REPO_ROOT / 'bin' / 'soc.mjs'), *args],
            cwd=str(REPO_ROOT), env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_pause_and_resume_leave_the_columns_the_cli_leaves(self):
        database.sql(
            "insert into addons (name, note, daily_cap, min_gap_min) values ('cli-twin', 'twin', 5, 30)"
        )
        self.soc('addon', '--name', 'cli-twin', '--enabled', 'false', '--reason', REASON)
        via_cli = self.row('cli-twin')
        self.soc('addon', '--name', 'cli-twin', '--enabled', 'true')
        resumed_via_cli = self.row('cli-twin')

        database.sql(
            "insert into addons (name, note, daily_cap, min_gap_min) values ('web-twin', 'twin', 5, 30)"
        )
        self.lever('pause', 'web-twin', REASON)
        via_web = self.row('web-twin')
        self.lever('resume', 'web-twin')
        resumed_via_web = self.row('web-twin')

        for column in self.PINNED:
            with self.subTest(column=column, step='pause'):
                self.assertEqual(via_web[column], via_cli[column])
        self.assertIsNotNone(via_web['disabled_at'])
        self.assertIsNotNone(via_cli['disabled_at'])
        for column in self.PINNED + ('disabled_at',):
            with self.subTest(column=column, step='resume'):
                self.assertEqual(resumed_via_web[column], resumed_via_cli[column])
