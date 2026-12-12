"""The add-on levers: `queue.pause_addon` / `resume_addon` / `set_addon_limits` / `set_addon_note` and `/queue/addons/`.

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
     `soc addon --enabled false --reason` on the columns the CLI test pins;
  7. the note form — see `NoteTest`: only `note` is written (a paused add-on stays
     paused, limits stay), blank stores NULL, a multi-line, NUL-bearing or over-long
     value is refused with nothing written, an unknown name registers nothing;
  6. the limits form — both limits written together and only those two columns
     (a paused add-on stays paused), blank or `none` is NULL, `0` a measured
     zero, anything else refused with NOTHING written for either field, an
     unknown name changes nothing and registers nothing, and the row equals
     the one `soc addon --daily-cap --min-gap-min` leaves.

The database is a scratch one built from `schema.sql` by `tests/_db.py`, with
the Django tables `migrate` creates on top, as in
`tests/test_queue_transitions.py`. With no reachable Postgres the examples skip
honestly.
"""

import html as html_lib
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

PRELUDE_QUERIES = """
import json
import django
django.setup()
from django.db import connection
from django.test.utils import CaptureQueriesContext
from social import queue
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

POST_LIMITS = HTTP_PRELUDE + """
payload = {'name': os.environ['PROBE_NAME']}
for field in ('daily_cap', 'min_gap_min'):
    if ('PROBE_' + field.upper()) in os.environ:
        payload[field] = os.environ['PROBE_' + field.upper()]
if os.environ.get('PROBE_ANONYMOUS') == '1':
    client = Client()
else:
    client = operator_client()

response = client.post(reverse('queue_addons_limits'), payload)
out = {'status': response.status_code, 'location': response.headers.get('Location')}
if out['location']:
    out['html'] = client.get(out['location']).content.decode('utf-8')
print(json.dumps(out))
"""

POST_NOTE = HTTP_PRELUDE + """
payload = {'name': os.environ['PROBE_NAME']}
if 'PROBE_NOTE_JSON' in os.environ:
    payload['note'] = json.loads(os.environ['PROBE_NOTE_JSON'])
if os.environ.get('PROBE_ANONYMOUS') == '1':
    client = Client()
else:
    client = operator_client()

response = client.post(reverse('queue_addons_note'), payload)
out = {'status': response.status_code, 'location': response.headers.get('Location')}
if out['location']:
    out['html'] = client.get(out['location']).content.decode('utf-8')
print(json.dumps(out))
"""

GET_AND_ANONYMOUS = HTTP_PRELUDE + """
staff = operator_client()
anonymous = Client()
routes = ('queue_addons_pause', 'queue_addons_resume', 'queue_addons_limits', 'queue_addons_note')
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

    def limits(self, name, daily_cap=None, min_gap_min=None, **overrides):
        """POST the limits form; a field left as None is not posted at all."""
        if daily_cap is not None:
            overrides['PROBE_DAILY_CAP'] = daily_cap
        if min_gap_min is not None:
            overrides['PROBE_MIN_GAP_MIN'] = min_gap_min
        return self.probe(POST_LIMITS, PROBE_NAME=name, **overrides)

    def note(self, name, note=None, **overrides):
        """POST the note form; `note=None` is a form with no `note` field at all."""
        if note is not None:
            overrides['PROBE_NOTE_JSON'] = json.dumps(note)
        return self.probe(POST_NOTE, PROBE_NAME=name, **overrides)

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

    def test_limits_are_shown_and_editable_and_none_reads_none_with_an_empty_input(self):
        cards = self.cards(self.render()['html'])

        self.assertIn('daily cap: 5', cards['alpha'])
        self.assertIn('minimum gap: 30 min', cards['alpha'])
        self.assertIn('daily cap: none', cards['delta'])
        self.assertIn('minimum gap: none', cards['delta'])
        for name, card in cards.items():
            with self.subTest(addon=name):
                self.assertIn('action="/queue/addons/limits/"', card)
                self.assertIn('Set limits', card)
                self.assertIn('csrfmiddlewaretoken', card)
                self.assertIn(f'name="name" value="{name}"', card)
        inputs = lambda card: dict(
            re.findall(r'<input type="text" name="(daily_cap|min_gap_min)" value="([^"]*)"', card)
        )
        self.assertEqual(inputs(cards['alpha']), {'daily_cap': '5', 'min_gap_min': '30'})
        self.assertEqual(inputs(cards['delta']), {'daily_cap': '', 'min_gap_min': ''})

    def test_the_page_explains_blank_zero_and_the_cap_versus_the_gap(self):
        html = self.render()['html']
        self.assertIn('blank means no limit', html)
        self.assertIn('hands out nothing', html)
        self.assertIn('never waits', html)
        self.assertIn('withholds the whole', html)
        self.assertIn('Registering a new add-on stays with', html)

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

        routes = {
            'queue_addons_pause': 405, 'queue_addons_resume': 405,
            'queue_addons_limits': 405, 'queue_addons_note': 405,
        }
        self.assertEqual(out['staff_get'], routes)
        self.assertEqual(
            out['anonymous_get'], routes,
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

    def test_set_limits_leaves_the_columns_the_cli_leaves(self):
        for name in ('cli-limits', 'web-limits'):
            database.sql(
                "insert into addons (name, note, enabled, disabled_reason, disabled_at, daily_cap, min_gap_min)"
                " values (%s, 'twin', false, 'held', now(), 9, 9)", (name,))
        self.soc('addon', '--name', 'cli-limits', '--daily-cap', '5', '--min-gap-min', '30')
        self.limits('web-limits', '5', '30')
        for column in self.PINNED:
            with self.subTest(column=column):
                self.assertEqual(self.row('web-limits')[column], self.row('cli-limits')[column])
        self.assertEqual(self.row('web-limits')['daily_cap'], 5)
        self.assertEqual(self.row('web-limits')['min_gap_min'], 30)

        self.soc('addon', '--name', 'cli-limits', '--daily-cap', 'none', '--min-gap-min', '0')
        self.limits('web-limits', 'none', '0')
        for column in self.PINNED:
            with self.subTest(column=column, step='none and zero'):
                self.assertEqual(self.row('web-limits')[column], self.row('cli-limits')[column])
        self.assertIsNone(self.row('web-limits')['daily_cap'])
        self.assertEqual(self.row('web-limits')['min_gap_min'], 0)


class LimitsTest(AddonLeverTestCase):
    def assert_only_limits_changed(self, name, daily_cap, min_gap_min):
        was = next(r for r in baseline if r['name'] == name)
        row = self.row(name)
        self.assertEqual((row['daily_cap'], row['min_gap_min']), (daily_cap, min_gap_min))
        for column in COLUMNS.split(', '):
            if column in ('daily_cap', 'min_gap_min'):
                continue
            with self.subTest(column=column):
                self.assertEqual(row[column], was[column])
        self.others_unchanged(name)

    def test_setting_both_limits_stores_them_and_leaves_every_other_column_and_row(self):
        out = self.limits('beta', '5', '30')

        self.assertEqual((out['status'], out['location']), (302, '/queue/addons/'))
        self.assert_only_limits_changed('beta', 5, 30)
        self.assertNotIn(self.lever('pause', 'gamma')['no_change'], out['html'])

    def test_blank_and_none_store_null_for_that_limit(self):
        self.limits('alpha', '', 'none')
        self.assert_only_limits_changed('alpha', None, None)

    def test_a_field_not_posted_at_all_reads_as_blank(self):
        self.limits('alpha', '7')
        self.assert_only_limits_changed('alpha', 7, None)

    def test_zero_is_a_measured_zero_and_not_null(self):
        self.limits('alpha', '0', '0')
        row = self.row('alpha')
        self.assertEqual((row['daily_cap'], row['min_gap_min']), (0, 0))
        self.assertIsNotNone(row['daily_cap'])
        self.assert_only_limits_changed('alpha', 0, 0)

    def test_surrounding_whitespace_is_ignored(self):
        self.limits('alpha', ' 12 ', ' 4')
        self.assert_only_limits_changed('alpha', 12, 4)

    def test_the_largest_int4_is_accepted(self):
        self.limits('alpha', '2147483647', '1')
        self.assert_only_limits_changed('alpha', 2147483647, 1)

    def test_a_bad_value_names_the_field_and_writes_neither_field(self):
        cases = {
            'negative': ('-1', '30', 'daily cap'),
            'decimal': ('5', '1.5', 'minimum gap'),
            'text': ('abc', '30', 'daily cap'),
            'past int4': ('5', '2147483648', 'minimum gap'),
            'unicode digit': ('５', '30', 'daily cap'),
        }
        for label, (cap, gap, field) in cases.items():
            with self.subTest(case=label):
                out = self.limits('alpha', cap, gap)
                self.assertEqual((out['status'], out['location']), (302, '/queue/addons/'))
                self.assertIn(f'{field}: expected a non-negative whole number', out['html'])
                self.assertEqual(_registry(), baseline, 'neither limit may be written')

    def test_two_bad_values_are_both_named(self):
        out = self.limits('alpha', 'x', 'y')
        self.assertIn('daily cap: expected', out['html'])
        self.assertIn('minimum gap: expected', out['html'])
        self.assertEqual(_registry(), baseline)

    def test_an_unknown_name_changes_nothing_registers_nothing_and_says_so(self):
        out = self.limits('no-such-addon', '5', '30')

        self.assertEqual(_registry(), baseline)
        self.assertEqual(
            database.sql("select count(*) as n from addons where name = 'no-such-addon'")[0]['n'], 0
        )
        self.assertIn(self.lever('pause', 'gamma')['no_change'], out['html'])

    def test_a_missing_name_changes_nothing(self):
        out = self.limits('', '5', '30')
        self.assertEqual(out['status'], 302)
        self.assertEqual(_registry(), baseline)

    def test_it_works_on_a_paused_add_on_without_resuming_it(self):
        self.limits('gamma', '', '90')

        self.assert_only_limits_changed('gamma', None, 90)
        row = self.row('gamma')
        self.assertFalse(row['enabled'])
        self.assertEqual(row['disabled_reason'], 'paused earlier by the operator')
        self.assertIsNotNone(row['disabled_at'])

    def test_it_is_one_update_on_the_primary_key_touching_only_the_two_limits(self):
        out = self.probe(
            PRELUDE_QUERIES + """
with CaptureQueriesContext(connection) as captured:
    queue.set_addon_limits('alpha', 8, None)
print(json.dumps([q['sql'] for q in captured.captured_queries if q['sql'].startswith('UPDATE')]))
"""
        )
        self.assertEqual(len(out), 1, out)
        sql = out[0]
        self.assertRegex(sql, r'SET "daily_cap" = 8, "min_gap_min" = NULL WHERE')
        self.assertRegex(sql, r'WHERE "addons"."name" = \'alpha\'')
        for column in ('enabled', 'note', 'disabled_reason', 'disabled_at', 'created_at'):
            self.assertNotIn(f'"{column}" =', sql)

    def test_an_anonymous_post_is_redirected_to_login_and_writes_nothing(self):
        out = self.probe(POST_LIMITS, PROBE_NAME='alpha', PROBE_DAILY_CAP='1',
                         PROBE_ANONYMOUS='1')
        self.assertEqual(out['status'], 302)
        self.assertTrue(out['location'].startswith('/admin/login/'), out['location'])
        self.assertEqual(_registry(), baseline)

    def test_a_post_without_a_csrf_token_is_refused_and_writes_nothing(self):
        out = self.probe(
            HTTP_PRELUDE + """
response = operator_client(csrf=True).post(
    reverse('queue_addons_limits'), {'name': 'alpha', 'daily_cap': '1', 'min_gap_min': '1'})
print(json.dumps({'status': response.status_code}))
"""
        )
        self.assertEqual(out['status'], 403)
        self.assertEqual(_registry(), baseline)


class NoteTest(AddonLeverTestCase):
    def assert_only_note_changed(self, name, note):
        was = next(r for r in baseline if r['name'] == name)
        row = self.row(name)
        self.assertEqual(row['note'], note)
        for column in COLUMNS.split(', '):
            if column == 'note':
                continue
            with self.subTest(column=column):
                self.assertEqual(row[column], was[column])
        self.others_unchanged(name)

    def card(self, name):
        html = self.probe(RENDER_PAGE)['html']
        chunks = re.findall(r'<article class="card[^"]*">.*?</article>', html, re.S)
        return next(c for c in chunks if f'<h2>{name}</h2>' in c)

    def test_a_note_saved_on_an_active_add_on_changes_only_the_note(self):
        out = self.note('alpha', 'now sends the monthly digest')

        self.assertEqual((out['status'], out['location']), (302, '/queue/addons/'))
        self.assert_only_note_changed('alpha', 'now sends the monthly digest')
        self.assertTrue(self.row('alpha')['enabled'])
        self.assertNotIn('nothing was changed', out['html'])
        self.assertIn('now sends the monthly digest', self.card('alpha'))

    def test_a_note_saved_on_a_paused_add_on_does_not_resume_it_or_touch_its_limits_or_reason(self):
        self.note('gamma', 'paused, but described better')

        self.assert_only_note_changed('gamma', 'paused, but described better')
        row = self.row('gamma')
        self.assertFalse(row['enabled'])
        self.assertEqual(row['disabled_reason'], 'paused earlier by the operator')
        self.assertIsNotNone(row['disabled_at'])
        self.assertEqual((row['daily_cap'], row['min_gap_min']), (3, 60))

    def test_a_blank_note_stores_null_and_the_card_shows_no_note_line(self):
        self.assertIn('class="note"', self.card('alpha'))
        for index, blank in enumerate(('', '   ')):
            with self.subTest(blank=blank):
                database.sql("update addons set note = 'something' where name = 'alpha'")
                self.note('alpha', blank)
                self.assertIsNone(self.row('alpha')['note'], 'blank must be NULL, not the empty string')
                self.assert_only_note_changed('alpha', None)
                self.assertNotIn('class="note"', self.card('alpha'))
        self.assertEqual(
            database.sql("select count(*) as n from addons where note = ''")[0]['n'], 0
        )

    def test_a_form_with_no_note_field_clears_like_a_blank_one(self):
        self.note('alpha')
        self.assert_only_note_changed('alpha', None)

    def test_surrounding_whitespace_is_stripped_and_inner_spacing_kept(self):
        self.note('alpha', '  \t keeps  inner   spacing \t ')
        self.assert_only_note_changed('alpha', 'keeps  inner   spacing')

    def test_the_longest_allowed_note_is_accepted(self):
        text = 'x' * 500
        self.note('alpha', text)
        self.assert_only_note_changed('alpha', text)

    def test_a_note_with_a_line_break_or_nul_is_refused_with_nothing_written(self):
        cases = {'LF': 'one\ntwo', 'CR': 'one\rtwo', 'CRLF': 'one\r\ntwo', 'NUL': 'one\x00two'}
        for label, text in cases.items():
            with self.subTest(case=label):
                out = self.note('alpha', text)
                self.assertEqual((out['status'], out['location']), (302, '/queue/addons/'))
                self.assertIn('note: must be a single line', out['html'])
                self.assertIn('nothing was changed', out['html'])
                self.assertEqual(_registry(), baseline)

    def test_a_note_of_501_characters_is_refused_not_truncated(self):
        out = self.note('alpha', 'x' * 501)

        self.assertIn('note: at most 500 characters (501 given)', out['html'])
        self.assertIn('nothing was changed', out['html'])
        self.assertEqual(_registry(), baseline)

    def test_an_unknown_name_changes_nothing_registers_nothing_and_says_so(self):
        out = self.note('no-such-addon', 'ghost')

        self.assertEqual(_registry(), baseline)
        self.assertEqual(
            database.sql("select count(*) as n from addons where name = 'no-such-addon'")[0]['n'], 0
        )
        self.assertIn(self.lever('pause', 'gamma')['no_change'], out['html'])

    def test_a_missing_name_changes_nothing(self):
        out = self.note('', 'ghost')
        self.assertEqual(out['status'], 302)
        self.assertEqual(_registry(), baseline)

    def test_html_in_a_note_is_escaped_on_the_card(self):
        self.note('alpha', '<script>alert(1)</script> & <b>bold</b>')

        card = self.card('alpha')
        self.assertNotIn('<script>', card)
        self.assertNotIn('<b>bold</b>', card)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; &amp; &lt;b&gt;bold&lt;/b&gt;', card)

    def test_every_card_has_a_save_note_form_prefilled_with_its_note(self):
        html = self.probe(RENDER_PAGE)['html']
        chunks = re.findall(r'<article class="card[^"]*">.*?</article>', html, re.S)
        self.assertEqual(len(chunks), 4)
        prefilled = {}
        for chunk in chunks:
            name = re.search(r'<h2>(.*?)</h2>', chunk).group(1)
            with self.subTest(addon=name):
                self.assertIn('action="/queue/addons/note/"', chunk)
                self.assertIn('Save note', chunk)
                self.assertIn('placeholder="what this add-on does"', chunk)
                self.assertIn('csrfmiddlewaretoken', chunk)
                form = re.search(r'<form[^>]*action="/queue/addons/note/".*?</form>', chunk, re.S).group(0)
                self.assertIn(f'name="name" value="{name}"', form)
                prefilled[name] = re.search(r'name="note" value="([^"]*)"', form).group(1)
        self.assertEqual(
            prefilled,
            {'alpha': 'sends the weekly digest', 'beta': 'the sibling add-on',
             'gamma': 'already paused one', 'delta': ''},
        )

    def test_the_page_help_says_what_save_note_does(self):
        html = self.probe(RENDER_PAGE)['html']
        self.assertIn('«Save note» rewrites only the one-line note', html)
        self.assertIn('blank clears it', html)

    def test_it_is_one_update_on_the_primary_key_touching_only_the_note(self):
        out = self.probe(
            PRELUDE_QUERIES + """
with CaptureQueriesContext(connection) as captured:
    queue.set_addon_note('alpha', 'fresh')
print(json.dumps([q['sql'] for q in captured.captured_queries if q['sql'].startswith('UPDATE')]))
"""
        )
        self.assertEqual(len(out), 1, out)
        sql = out[0]
        self.assertRegex(sql, r"^UPDATE \"addons\" SET \"note\" = 'fresh' WHERE \"addons\".\"name\" = 'alpha'$")
        for column in ('enabled', 'disabled_reason', 'disabled_at', 'daily_cap', 'min_gap_min',
                       'created_at'):
            self.assertNotIn(f'"{column}" =', sql)

    def test_the_page_statement_count_does_not_grow_with_the_registry(self):
        few = self.probe(RENDER_PAGE)['statements']
        for index in range(30):
            database.sql(
                "insert into addons (name, note) values (%s, 'bulk')", (f'bulk-note-{index:02d}',)
            )
        self.assertEqual(self.probe(RENDER_PAGE)['statements'], few)

    def test_an_anonymous_post_is_redirected_to_login_and_writes_nothing(self):
        out = self.note('alpha', 'nope', PROBE_ANONYMOUS='1')
        self.assertEqual(out['status'], 302)
        self.assertTrue(out['location'].startswith('/admin/login/'), out['location'])
        self.assertEqual(_registry(), baseline)

    def test_a_non_staff_post_is_refused_and_writes_nothing(self):
        out = self.probe(
            HTTP_PRELUDE + """
user, _ = User.objects.get_or_create(
    username='queue-addons-tests-nonstaff', defaults={'is_staff': False, 'is_active': True})
client = Client()
client.force_login(user)
response = client.post(reverse('queue_addons_note'), {'name': 'alpha', 'note': 'nope'})
print(json.dumps({'status': response.status_code, 'location': response.headers.get('Location')}))
"""
        )
        self.assertEqual(out['status'], 302)
        self.assertTrue(out['location'].startswith('/admin/login/'), out['location'])
        self.assertEqual(_registry(), baseline)

    def test_a_post_without_a_csrf_token_is_refused_and_writes_nothing(self):
        out = self.probe(
            HTTP_PRELUDE + """
response = operator_client(csrf=True).post(
    reverse('queue_addons_note'), {'name': 'alpha', 'note': 'nope'})
print(json.dumps({'status': response.status_code}))
"""
        )
        self.assertEqual(out['status'], 403)
        self.assertEqual(_registry(), baseline)


SOC_MJS = _db.REPO_ROOT / 'bin' / 'soc.mjs'

FIGURE_PREFIX = 'qa-figures-'
FIGURE_BODY = 'qa-figures draft'

READ_ADMIN_CELLS = HTTP_PRELUDE + """
import re
from html import unescape

# The queue operator is staff only; the admin changelist needs view permission.
admin_user, _ = User.objects.get_or_create(
    username='queue-addons-tests-admin',
    defaults={'is_staff': True, 'is_active': True, 'is_superuser': True},
)
client = Client()
client.force_login(admin_user)
response = client.get(reverse('admin:social_addons_changelist'))
body = response.content.decode('utf-8')
table = body.split('<tbody>')[1].split('</tbody>')[0]
rows = []
for row in re.findall(r'<tr[^>]*>(.*?)</tr>', table, re.S):
    cells = re.findall(r'<t[hd][^>]*>(.*?)</t[hd]>', row, re.S)
    rows.append([unescape(re.sub(r'<[^>]+>', ' ', cell)).strip() for cell in cells])
print(json.dumps({'status': response.status_code, 'rows': rows}))
"""

interaction_serial = 0

# Statements `/queue/addons/` issues for the operator: session, user, the registry query
# and the two unattributed counts. Was 3 before the unattributed line, so the line adds two.
PAGE_STATEMENTS = 5


def _figure_ts_text(stamp):
    """What the card prints for a database instant: UTC, `Y-m-d H:i`."""
    return database.sql("select to_char(%s at time zone 'UTC', 'YYYY-MM-DD HH24:MI') as t", (stamp,))[0]['t']


class FigureTestCase(PageTest):
    """The seven figures on each card, over reports seeded per example."""

    def tearDown(self):
        if database is not None:
            # Referencing rows first: nothing here carries an ON DELETE.
            database.sql("delete from interactions where id like %s", (FIGURE_PREFIX + '%',))
            database.sql("delete from drafts where body = %s", (FIGURE_BODY,))
        super().tearDown()

    def draft(self, sent_ago=None, status='sent'):
        return database.sql(
            """insert into drafts (network, kind, status, body, sent_at)
               values ('linkedin', 'comment', %s, %s,
                       case when %s::text is null then null else now() - %s::interval end)
               returning id""",
            (status, FIGURE_BODY, sent_ago, sent_ago),
        )[0]['id']

    def interaction(self, direction, addon, ts='2026-12-09 10:00', draft_id=None, text='x'):
        global interaction_serial
        interaction_serial += 1
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text, draft_id, addon)
               values (%s, %s, 'linkedin', %s, 'comment', %s, %s, %s)""",
            (f'{FIGURE_PREFIX}{interaction_serial:04d}', ts, direction, text, draft_id, addon),
        )

    def send(self, addon, sent_ago):
        """A sent draft with the `soc sent` report filed by `addon` (None: attributed to nobody)."""
        draft_id = self.draft(sent_ago=sent_ago)
        self.interaction('out', addon, draft_id=draft_id)
        return draft_id

    def fail(self, addon, reason, failed_ago):
        draft_id = self.draft(status='approved')
        database.sql(
            """update drafts set status = 'waiting', fail_reason = %s,
                                 failed_at = now() - %s::interval, fail_addon = %s
               where id = %s""",
            (reason, failed_ago, addon, draft_id),
        )

    def stamp_of(self, addon, column='sent_at', newest_first=True):
        order = 'desc' if newest_first else 'asc'
        return database.sql(
            f"""select d.{column} as at from drafts d join interactions i on i.draft_id = d.id
                where i.addon = %s and i.id like %s order by d.{column} {order} limit 1""",
            (addon, FIGURE_PREFIX + '%'),
        )[0]['at']

    def tags(self, card):
        """The card's meta tags, as the text an operator reads."""
        return [
            html_lib.unescape(re.sub(r'<[^>]+>', '', tag)).strip()
            for tag in re.findall(r'<span class="tag">.*?</span>', card, re.S)
        ]


class CardFiguresTest(FigureTestCase):
    def test_a_card_states_sent_in_24h_against_the_cap_last_sent_failures_and_replies(self):
        self.send('alpha', '2 hours')
        self.send('alpha', '30 minutes')
        self.fail('alpha', 'rate limited by the network', '3 hours')
        self.interaction('in', 'alpha', ts='2026-12-09 16:40', text='a reply')
        self.interaction('in', 'alpha', ts='2026-12-08 09:00', text='an older reply')

        tags = self.tags(self.cards(self.render()['html'])['alpha'])

        last_sent = _figure_ts_text(self.stamp_of('alpha'))
        failed_at = _figure_ts_text(
            database.sql("select failed_at from drafts where fail_addon = 'alpha'")[0]['failed_at']
        )
        self.assertIn('sent in last 24h: 2 of 5', tags)
        self.assertIn(f'last sent: {last_sent}', tags)
        self.assertIn(
            f'failed drafts: 1 · last: {failed_at} · rate limited by the network', tags
        )
        self.assertIn('replies: 2 · last: 2026-12-09 16:40', tags)

    def test_an_add_on_without_a_cap_states_the_count_alone(self):
        self.send('delta', '1 hour')

        tags = self.tags(self.cards(self.render()['html'])['delta'])

        self.assertIn('sent in last 24h: 1', tags)
        self.assertNotIn(' of ', ' '.join(tag for tag in tags if tag.startswith('sent in')))

    def test_an_add_on_with_no_reports_reads_zero_and_never(self):
        tags = self.tags(self.cards(self.render()['html'])['beta'])

        self.assertIn('sent in last 24h: 0 of 9', tags)
        self.assertIn('last sent: never', tags)
        self.assertIn('failed drafts: 0', tags)
        self.assertIn('replies: 0', tags)
        self.assertFalse([t for t in tags if t.startswith(('failed drafts: 0 ·', 'replies: 0 ·'))])

    def test_two_add_ons_read_their_own_numbers_when_one_sends_and_another_fails(self):
        # The join multiplication the admin docstring warns about: three sends
        # beside two failed drafts of the SAME add-on would read six either way.
        for ago in ('1 hour', '2 hours', '3 hours'):
            self.send('alpha', ago)
        self.fail('alpha', 'alpha failure one', '5 hours')
        self.fail('alpha', 'alpha failure two', '4 hours')
        self.send('beta', '10 minutes')
        self.fail('gamma', 'gamma failure', '1 hour')
        self.interaction('in', 'beta', ts='2026-12-09 12:00')

        cards = self.cards(self.render()['html'])
        alpha, beta, gamma = (self.tags(cards[name]) for name in ('alpha', 'beta', 'gamma'))

        self.assertIn('sent in last 24h: 3 of 5', alpha)
        self.assertTrue(any(t.startswith('failed drafts: 2 · ') and t.endswith('alpha failure two') for t in alpha), alpha)
        self.assertIn('replies: 0', alpha)
        self.assertIn('sent in last 24h: 1 of 9', beta)
        self.assertIn('failed drafts: 0', beta)
        self.assertIn('replies: 1 · last: 2026-12-09 12:00', beta)
        self.assertIn('sent in last 24h: 0 of 3', gamma)
        self.assertIn('last sent: never', gamma)
        self.assertTrue(any(t.startswith('failed drafts: 1 · ') and t.endswith('gamma failure') for t in gamma), gamma)

    def test_the_failure_reason_is_escaped_and_truncated_for_display(self):
        self.fail('alpha', '<script>alert(1)</script> ' + 'x' * 400, '1 hour')

        html = self.render()['html']
        card = self.cards(html)['alpha']

        self.assertNotIn('<script>alert(1)', card)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt;', card)
        tag = [t for t in self.tags(card) if t.startswith('failed drafts: 1')][0]
        self.assertLess(len(tag), 200, 'the reason is shortened on the card')
        self.assertTrue(tag.endswith('…'))
        stored = database.sql("select fail_reason from drafts where fail_addon = 'alpha'")[0]['fail_reason']
        self.assertEqual(len(stored), 426, 'the stored reason itself is untouched')

    def test_the_page_says_what_the_sent_and_failed_figures_are(self):
        html = self.render()['html']

        self.assertIn('soc pace --addon', html)
        self.assertIn('daily-cap gate', html)
        self.assertIn('last-attempt records', html)
        self.assertIn('not a history of failures', html)


class FigureParityTest(FigureTestCase):
    def test_the_card_number_equals_the_admin_changelist_cell_and_the_pace_gate(self):
        self.send('alpha', '2 hours')
        self.send('alpha', '20 hours')
        self.send('alpha', '25 hours')  # outside the window: not counted
        self.send('beta', '1 hour')  # another add-on's interaction: never alpha's
        self.send(None, '1 hour')  # attributed to nobody: in no add-on's figure

        source = SOC_MJS.read_text(encoding='utf-8')
        found = re.search(r'const ADDON_PACE_SQL = `(.*?)`;', source, re.S)
        self.assertTrue(found, 'bin/soc.mjs must still declare ADDON_PACE_SQL')

        cards = self.cards(self.render()['html'])
        admin_rows = {row[0]: row for row in self.probe(READ_ADMIN_CELLS)['rows']}
        sent_col = 5  # name, state, note, daily_cap, min_gap_min, sent_24h
        for name in ('alpha', 'beta', 'gamma'):
            with self.subTest(addon=name):
                pace = database.sql(found.group(1).replace('$1', '%s'), (name,))[0]
                tags = self.tags(cards[name])
                card_sent = int(re.match(r'sent in last 24h: (\d+)', tags[2]).group(1))
                self.assertEqual(card_sent, pace['sent_24h'])
                self.assertEqual(str(card_sent), admin_rows[name][sent_col])
        self.assertTrue(
            self.tags(cards['alpha'])[2].startswith('sent in last 24h: 2 of 5'),
            'positive control: the 25-hour-old send is outside the window and no other report entered it',
        )
        self.assertTrue(self.tags(cards['beta'])[2].startswith('sent in last 24h: 1 of 9'))


ADMIN_GET = HTTP_PRELUDE + """
admin_user, _ = User.objects.get_or_create(
    username='queue-addons-tests-admin',
    defaults={'is_staff': True, 'is_active': True, 'is_superuser': True},
)
client = Client()
client.force_login(admin_user)
response = client.get(os.environ['PROBE_URL'])
print(json.dumps({'status': response.status_code, 'html': response.content.decode('utf-8')}))
"""


class UnattributedLineTest(FigureTestCase):
    """The one line about reports filed with no `--addon`: they enter no card's figure."""

    def line(self, html):
        found = re.search(r'<p class="unattributed"[^>]*>(.*?)</p>', html, re.S)
        return None if found is None else html_lib.unescape(re.sub(r'<[^>]+>', '', found.group(1))).strip()

    def test_it_counts_unattributed_sends_in_24h_and_leaves_the_attributed_card_alone(self):
        self.send('alpha', '2 hours')
        self.send(None, '1 hour')
        self.send(None, '23 hours')
        self.send(None, '25 hours')  # outside the window: not counted
        out = self.render()
        line = self.line(out['html'])
        self.assertIsNotNone(line)
        self.assertTrue(
            line.startswith('Reported with no add-on named in the last 24 hours: 2 sent, 0 failed.'), line
        )
        self.assertIn("These count against no add-on's daily cap or minimum gap.", line)
        self.assertTrue(
            self.tags(self.cards(out['html'])['alpha'])[2].startswith('sent in last 24h: 1 of 5'),
            'the attributed card still reads its own send, and none of the unattributed ones',
        )

    def test_a_send_whose_interaction_names_an_add_on_is_not_counted(self):
        self.send('beta', '1 hour')
        self.send('alpha', '1 hour')
        self.assertIsNone(self.line(self.render()['html']))

    def test_a_draft_less_out_row_is_not_counted(self):
        self.interaction('out', None, draft_id=None)  # an import: no draft, no sent_at
        self.assertIsNone(self.line(self.render()['html']))

    def test_a_reply_with_no_add_on_is_not_counted(self):
        self.interaction('in', None, ts='2026-12-12 09:00')
        self.assertIsNone(self.line(self.render()['html']))

    def test_it_counts_failed_drafts_with_no_fail_addon_in_the_window_only(self):
        self.fail(None, 'timeout', '2 hours')  # counts
        self.fail('alpha', 'timeout', '2 hours')  # attributed: not counted
        self.fail(None, 'timeout', '30 hours')  # outside the window: not counted
        line = self.line(self.render()['html'])
        self.assertIsNotNone(line)
        self.assertIn('0 sent, 1 failed.', line)

    def test_nothing_unattributed_leaves_no_line(self):
        self.send('alpha', '1 hour')
        self.fail('alpha', 'x', '1 hour')
        html = self.render()['html']
        self.assertIsNone(self.line(html))
        self.assertNotIn('Reported with no add-on named', html)

    def test_the_line_renders_beside_the_empty_registry_sentence(self):
        database.sql('delete from addons')
        self.send(None, '1 hour')
        html = self.render()['html']
        self.assertEqual(self.cards(html), {})
        self.assertIn('No add-on is registered.', html)
        self.assertIn('1 sent, 0 failed.', self.line(html))

    def test_the_sent_figure_links_to_the_null_addon_out_rows_and_says_the_list_is_all_time(self):
        self.send(None, '1 hour')
        self.send('alpha', '1 hour')
        self.send(None, '40 hours')  # outside 24h, but the linked list is all-time
        html = self.render()['html']
        found = re.search(r'<p class="unattributed".*?<a href="([^"]*)">1 sent</a>', html, re.S)
        self.assertTrue(found, 'the sent figure is the link')
        href = html_lib.unescape(found.group(1))
        self.assertEqual(
            href, '/admin/social/interactions/?addon__isnull=True&direction__exact=out'
        )
        self.assertIn('all-time', html_lib.unescape(self.line(html)))
        changelist = self.probe(ADMIN_GET, PROBE_URL=href)
        self.assertEqual(changelist['status'], 200)
        shown = set(re.findall(rf'{FIGURE_PREFIX}\d{{4}}', changelist['html']))
        expected = {
            row['id']
            for row in database.sql(
                "select id from interactions where id like %s and addon is null and direction = 'out'",
                (FIGURE_PREFIX + '%',),
            )
        }
        self.assertEqual(len(expected), 2)
        self.assertTrue(expected <= shown, (expected, shown))
        attributed = {
            row['id']
            for row in database.sql(
                "select id from interactions where id like %s and addon is not null",
                (FIGURE_PREFIX + '%',),
            )
        }
        self.assertFalse(attributed & shown, 'the filter must exclude the attributed row')

    def test_the_line_is_plain_text_with_no_health_colour(self):
        self.send(None, '1 hour')
        found = re.search(r'<p class="unattributed"[^>]*>', self.render()['html'])
        self.assertTrue(found)
        self.assertNotIn('style=', found.group(0))
        self.assertNotRegex(found.group(0), r'class="unattributed [^"]+"')

    def test_the_statement_count_is_constant_and_the_line_costs_exactly_two_statements(self):
        quiet = self.render()['statements']
        self.send(None, '10 minutes')
        self.fail(None, 'x', '10 minutes')
        few = self.render()['statements']
        self.assertEqual(few, quiet, 'the two counts run whether or not anything is unattributed')
        for index in range(30):
            database.sql(
                "insert into addons (name, daily_cap, min_gap_min) values (%s, %s, 60)",
                (f'bulk-{index:02d}', index),
            )
            self.send(None, f'{index + 1} minutes')
        many = self.render()
        self.assertEqual(len(self.cards(many['html'])), 34)
        self.assertEqual(many['statements'], few)
        # Session, user, the registry query, and the two unattributed counts.
        self.assertEqual(few, PAGE_STATEMENTS)


class HandoutNowLineTest(FigureTestCase):
    """The "hand-out now" line: `commands.approved`'s refusals, in its order, over the card's figures."""

    def limits_of(self, name, daily_cap, min_gap_min):
        database.sql(
            'update addons set daily_cap = %s, min_gap_min = %s where name = %s',
            (daily_cap, min_gap_min, name),
        )

    def line(self, name):
        """(state key, sentence) of the add-on's hand-out line."""
        card = self.cards(self.render()['html'])[name]
        found = re.search(r'<div class="handout" data-handout="([^"]*)">(.*?)</div>', card, re.S)
        self.assertTrue(found, f'{name}: the card must carry a hand-out line')
        return found.group(1), html_lib.unescape(found.group(2)).strip()

    def test_a_paused_add_on_says_paused_with_the_stored_reason(self):
        key, text = self.line('gamma')
        self.assertEqual(key, 'paused')
        self.assertIn('paused earlier by the operator', text)

    def test_a_paused_add_on_without_a_reason_says_no_reason_recorded(self):
        database.sql("update addons set disabled_reason = null where name = 'gamma'")
        key, text = self.line('gamma')
        self.assertEqual(key, 'paused')
        self.assertIn('no reason recorded', text)

    def test_the_pause_outranks_a_cap_and_a_gap_that_are_also_hit(self):
        # gamma: paused, cap 3, gap 60. Hit both limits too; the gate refuses on the pause first.
        for ago in ('5 minutes', '6 minutes', '7 minutes'):
            self.send('gamma', ago)
        self.assertEqual(self.line('gamma')[0], 'paused')

    def test_a_cap_reached_says_at_its_cap_with_the_count_and_the_cap(self):
        self.limits_of('alpha', 2, None)
        self.send('alpha', '2 hours')
        self.send('alpha', '3 hours')
        key, text = self.line('alpha')
        self.assertEqual(key, 'at_cap')
        self.assertIn('2 sent in 24h, cap 2', text)

    def test_a_cap_of_zero_refuses_before_any_send(self):
        self.limits_of('alpha', 0, None)
        key, text = self.line('alpha')
        self.assertEqual(key, 'at_cap')
        self.assertIn('0 sent in 24h, cap 0', text)

    def test_a_cap_not_reached_does_not_refuse(self):
        self.limits_of('alpha', 5, None)
        self.send('alpha', '2 hours')
        self.assertEqual(self.line('alpha')[0], 'open')

    def test_a_send_older_than_24_hours_does_not_count_toward_the_cap(self):
        self.limits_of('alpha', 1, None)
        self.send('alpha', '25 hours')
        self.assertEqual(self.line('alpha')[0], 'open')

    def test_inside_the_gap_says_minutes_ago_and_about_how_many_more(self):
        self.limits_of('delta', None, 60)
        self.send('delta', '10 minutes')
        key, text = self.line('delta')
        self.assertEqual(key, 'in_gap')
        self.assertIn('sent 10 min ago', text)
        self.assertIn('gap 60 min', text)
        self.assertIn('about 50 more', text)

    def test_the_gap_passed_does_not_refuse(self):
        self.limits_of('delta', None, 60)
        self.send('delta', '90 minutes')
        self.assertEqual(self.line('delta')[0], 'open')

    def test_a_gap_exactly_elapsed_does_not_refuse(self):
        # `mins_since_last < min_gap_min` is strict: 60 minutes since, gap 60, hands out.
        self.limits_of('delta', None, 60)
        self.send('delta', '60 minutes 10 seconds')
        self.assertEqual(self.line('delta')[0], 'open')

    def test_a_gap_with_no_send_ever_does_not_refuse(self):
        self.limits_of('delta', None, 60)
        self.assertEqual(self.line('delta')[0], 'open')

    def test_a_gap_of_zero_never_waits(self):
        self.limits_of('delta', None, 0)
        self.send('delta', '1 minute')
        self.assertEqual(self.line('delta')[0], 'open')

    def test_no_limits_at_all_does_not_refuse(self):
        self.send('delta', '1 minute')
        key, text = self.line('delta')
        self.assertEqual(key, 'open')
        self.assertIn('would not refuse', text)

    def test_the_cap_line_wins_when_both_limits_are_hit(self):
        self.limits_of('alpha', 1, 30)
        self.send('alpha', '5 minutes')
        key, text = self.line('alpha')
        self.assertEqual(key, 'at_cap')
        self.assertNotIn('gap', text)

    def test_open_says_the_gate_would_not_refuse_not_that_rows_will_come(self):
        card = self.cards(self.render()['html'])['delta']
        self.assertIn('would not refuse a call', card)
        self.assertIn('empty queue', card)
        self.assertIn("campaign's own pause, cap or gap", card)

    def test_other_states_do_not_carry_the_open_caveat(self):
        card = self.cards(self.render()['html'])['gamma']
        self.assertNotIn('empty queue', card)

    def test_the_line_is_plain_text_with_no_health_colour(self):
        card = self.cards(self.render()['html'])['gamma']
        found = re.search(r'<div class="handout"[^>]*>', card)
        self.assertTrue(found)
        self.assertNotIn('style=', found.group(0))
        self.assertNotRegex(found.group(0), r'class="handout [^"]+"')

    def test_the_statement_count_is_constant_for_one_and_many_add_ons_with_sends(self):
        self.send('alpha', '10 minutes')
        few = self.render()['statements']
        for index in range(30):
            database.sql(
                "insert into addons (name, daily_cap, min_gap_min) values (%s, %s, 60)",
                (f'bulk-{index:02d}', index),
            )
            self.send(f'bulk-{index:02d}', f'{index + 1} minutes')
        many = self.render()
        self.assertEqual(len(self.cards(many['html'])), 34)
        self.assertEqual(many['statements'], few)


class HandoutNowParityTest(FigureTestCase):
    def test_the_card_minutes_equal_ADDON_PACE_SQL_mins_since_last(self):
        source = SOC_MJS.read_text(encoding='utf-8')
        found = re.search(r'const ADDON_PACE_SQL = `(.*?)`;', source, re.S)
        self.assertTrue(found, 'bin/soc.mjs must still declare ADDON_PACE_SQL')
        database.sql("update addons set daily_cap = null, min_gap_min = 600 where name = 'alpha'")
        # 59.5 minutes: a rounding implementation would read 60, the gate floors to 59.
        self.send('alpha', '59 minutes 30 seconds')
        self.send('alpha', '3 hours')

        pace = database.sql(found.group(1).replace('$1', '%s'), ('alpha',))[0]
        card = self.cards(self.render()['html'])['alpha']
        shown = int(re.search(r'sent (\d+) min ago', card).group(1))

        self.assertEqual(pace['mins_since_last'], 59)
        self.assertEqual(shown, pace['mins_since_last'])
        self.assertIn(f"about {600 - pace['mins_since_last']} more", card)
