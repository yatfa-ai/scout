"""The queue says «held» where the campaign's PACE withholds, from the hand-out's own rule.

`commands.approved` in `bin/soc.mjs` leaves out an approved draft of an active campaign with an
open send window when the campaign's DAILY CAP BALANCE is spent for it
(`row_number() over (partition by campaign_id order by approved_at, id) <= effective_cap -
sent_24h`) or its MINIMUM GAP has not passed (`mins_since_last >= min_gap_min`, floored whole
minutes, skipped for a campaign that never sent). `/queue/` knew the campaign's status and window
but not its pace, so a draft beyond the balance still read «agent will send».

`social.campaign_pace` now annotates the figures on the statement that already reads the drafts
(database clock) and ranks the already-loaded approved drafts. Claims:

  1. ORACLE. `soc approved` returns exactly the approved drafts whose card carries no «held» stamp,
     over a fixture of campaigns: capped, ramped (day 1 and day 3), gap-bound, gap exactly met,
     cap 0, NULL limits, never sent, a 25 hours old send, an interleaved pair, a campaign-less
     draft, a paused and a window-closed campaign. And the same holds on the filtered views
     (`?campaign=`, `?needs=me`), which must not miscount the rank.
  2. MUTANTS. The comparison in 1 is what catches each of: no partition by campaign, rank across
     all campaigns, `sent_24h` ignored, `daily_cap = 0` read as no limit, the gap held when it is
     exactly met, a never-sent campaign's gap read as 0 minutes. Each is applied to the source of
     `social/campaign_pace.py`, the page is rendered with it, and it must disagree with the
     hand-out somewhere.
  3. STAMPS. One stamp per card, naming the reason; the status stamp, then the window stamp, then
     the cap stamp, then the gap stamp; the rank is by `approved_at`, not by id; a waiting card is
     never held and keeps its warning unchanged.
  4. COST. More held cards cost no extra statement.
"""

import html
import json
import os
import re
import shutil
import subprocess
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, REPO_ROOT, run_probe

SCRATCH_DB = f'scout_django_queue_pace_test_{os.getpid()}'
OPERATOR = 'queue-pace-tests-operator'
SOC_CLI = str(REPO_ROOT / 'bin' / 'soc.mjs')
PACE_SOURCE = PROJECT_DIR / 'social' / 'campaign_pace.py'
QUEUE_HTML = PROJECT_DIR / 'social' / 'templates' / 'social' / 'queue.html'

CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
STAMP = re.compile(r'<span class="stamp">(.*?)</span>', re.S)
ASK = re.compile(r'<div class="ask">(.*?)</div>', re.S)

PREFIX = r'^approved \d{2}\.\d{2} \d{2}:\d{2} — '
CAP_STAMP = re.compile(
    PREFIX + r"held: the campaign's daily cap leaves no room for it "
    r'\((?P<sent>\d+) sent in the last 24 hours, cap now (?P<cap>\d+)\); '
    r'the agent will send it when there is room$'
)
GAP_STAMP = re.compile(
    PREFIX + r"held: the campaign's minimum gap between sends has not passed "
    r'\(last send (?P<since>\d+) min ago, gap (?P<gap>\d+) min\); the agent will send it when it has$'
)
STATUS_STAMP = re.compile(PREFIX + r'held: the agent will not send it while the campaign is paused$')
WINDOW_STAMP = re.compile(PREFIX + r"held: the campaign's send window is closed; ")
FLOWING_STAMP = re.compile(PREFIX + r'agent will send$')

RENDER = f"""
import json, sys, types
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
mutation = json.loads({{mutation!r}})
if mutation:
    import social
    path = {str(PACE_SOURCE)!r}
    source = open(path, encoding='utf-8').read()
    mutated = source.replace(mutation['old'], mutation['new'])
    assert mutated != source, 'the mutation matched nothing'
    module = types.ModuleType('social.campaign_pace')
    module.__package__ = 'social'
    exec(compile(mutated, path, 'exec'), module.__dict__)
    sys.modules['social.campaign_pace'] = module
    social.campaign_pace = module
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
url = reverse('queue') + {{query!r}}
client.get(url)
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({{
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
    'queries': len(captured.captured_queries),
    'sql': [q['sql'] for q in captured.captured_queries],
}}))
"""

MIGRATE_AND_CREATE_OPERATOR = f"""
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(username={OPERATOR!r}, defaults={{'is_staff': True, 'is_active': True}})
print('ok')
"""

database = None
campaign_ids = {}  # key -> campaigns.id
approved = {}  # (campaign key or None, index) -> draft id
waiting = {}  # campaign key -> draft id
expectation = {}  # (campaign key or None, index) -> None | 'cap' | 'gap' | 'status' | 'window'


def _campaign(key, status='active', daily_cap=None, min_gap_min=None, ramp_days=None, window=None):
    zone, lo, hi = window or (None, None, None)
    campaign_ids[key] = database.sql(
        """insert into campaigns (name, status, daily_cap, min_gap_min, ramp_days,
                                  send_tz, send_from_hour, send_until_hour)
           values (%s, %s, %s, %s, %s, %s, %s, %s) returning id""",
        (f'Pace-check {key}', status, daily_cap, min_gap_min, ramp_days, zone, lo, hi),
    )[0]['id']


def _sent(key, ago):
    """A `sent` draft of the campaign, `ago` (a Postgres interval text) before the database's now()."""
    database.sql(
        """insert into drafts (network, kind, status, body, campaign_id, approved_at, sent_at)
           values ('linkedin', 'comment', 'sent', 'sent for the pace check',
                   %s, now() - interval '3 days', now() - %s::interval)""",
        (campaign_ids[key], ago),
    )


def _approve(key, offsets, expected):
    """Approved drafts of the campaign, INSERTED in the order given and approved `offset` minutes ago.

    A descending offset list inserts the newest approval first, so the id order is the opposite of
    the approved_at order: a rank by id and a rank by approved_at disagree.
    """
    for index, minutes in enumerate(offsets):
        approved[(key, index)] = database.sql(
            """insert into drafts (network, kind, status, body, campaign_id, approved_at)
               values ('linkedin', 'comment', 'approved', %s, %s, now() - %s::interval) returning id""",
            (f'approved draft {key} {index}', campaign_ids.get(key), f'{minutes} minutes'),
        )[0]['id']
        expectation[(key, index)] = expected[index]


def _seed():
    # Cap 5, three sends in the last 24 hours -> balance 2. Approved newest-first by id, so the two
    # OLDEST APPROVALS (the last two inserted) pass and the other two are held.
    _campaign('capped', daily_cap=5)
    for ago in ('1 hour', '2 hours', '3 hours'):
        _sent('capped', ago)
    _approve('capped', [10, 20, 30, 40], ['cap', 'cap', None, None])
    # Interleaved with 'capped' by approval time and cap 1, no sends: only its oldest passes. Without
    # the per-campaign partition the numbering runs across both campaigns.
    _campaign('single', daily_cap=1)
    _approve('single', [35, 15], [None, 'cap'])
    # A 25 hour old send is not in the window (cap 1 still has room); a 23 hour old one spends it.
    _campaign('stale_send', daily_cap=1)
    _sent('stale_send', '25 hours')
    _approve('stale_send', [5], [None])
    _campaign('fresh_send', daily_cap=1)
    _sent('fresh_send', '23 hours')
    _approve('fresh_send', [5], ['cap'])
    # Another campaign's sends never count here: 'capped' sent 3, this one has cap 2 and none.
    _campaign('own_sends', daily_cap=2)
    _approve('own_sends', [3, 2, 1], [None, None, 'cap'])
    # RAMP. daily_cap 10 over 5 days: day 1 -> 2, day 3 -> 6 (first send 60 hours ago).
    _campaign('ramp_day1', daily_cap=10, ramp_days=5)
    _approve('ramp_day1', [30, 20, 10], [None, None, 'cap'])
    _campaign('ramp_day3', daily_cap=10, ramp_days=5)
    _sent('ramp_day3', '60 hours')
    for ago in ('1 hour', '2 hours', '3 hours', '4 hours'):
        _sent('ramp_day3', ago)
    _approve('ramp_day3', [30, 20, 10], [None, None, 'cap'])
    # A measured zero holds everything; NULL limits hold nothing however many sends there were.
    _campaign('cap_zero', daily_cap=0)
    _approve('cap_zero', [5], ['cap'])
    _campaign('no_limits')
    for ago in ('1 hour', '2 hours', '3 hours'):
        _sent('no_limits', ago)
    _approve('no_limits', [5, 4], [None, None])
    # GAP. Last send 10 minutes ago against 30: held. 45 against 30: flows. Exactly met: flows.
    _campaign('gap_short', min_gap_min=30)
    _sent('gap_short', '10 minutes')
    _approve('gap_short', [5, 4], ['gap', 'gap'])
    _campaign('gap_passed', min_gap_min=30)
    _sent('gap_passed', '45 minutes')
    _approve('gap_passed', [5], [None])
    _campaign('gap_met', min_gap_min=29)
    _sent('gap_met', '29 minutes 5 seconds')
    _approve('gap_met', [5], [None])
    # A campaign that never sent has no gap: NULL is skipped, not read as 0 minutes.
    _campaign('gap_never_sent', min_gap_min=60)
    _approve('gap_never_sent', [5], [None])
    # Both pace limits bind: one stamp, the cap first.
    _campaign('both', daily_cap=1, min_gap_min=30)
    _sent('both', '5 minutes')
    _approve('both', [5], ['cap'])
    # The status stamp, then the window stamp, win over pace (these would be cap-held otherwise).
    _campaign('paused_capped', status='paused', daily_cap=0)
    _approve('paused_capped', [5], ['status'])
    _campaign('window_capped', daily_cap=0, window=('Asia/Tokyo', *_shut_window()))
    _approve('window_capped', [5], ['window'])
    # No campaign: never held.
    _approve(None, [5], [None])
    for key in ('capped', 'single', 'cap_zero', 'gap_short'):
        waiting[key] = database.sql(
            """insert into drafts (network, kind, status, body, campaign_id)
               values ('linkedin', 'comment', 'waiting', %s, %s) returning id""",
            (f'waiting draft {key}', campaign_ids[key]),
        )[0]['id']


def _shut_window():
    hour = database.sql("select extract(hour from now() at time zone 'Asia/Tokyo')::int as h")[0]['h']
    return (hour + 2, hour + 4) if hour < 12 else (hour - 4, hour - 2)


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        result = run_probe(MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        assert result.returncode == 0, result.stderr
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


MUTANTS = {
    'no partition by campaign': ("ranked.setdefault(draft.campaign_id, [])", "ranked.setdefault(0, [])"),
    'sent_24h ignored': ('rank > effective_cap - sent_24h', 'rank > effective_cap'),
    'cap 0 read as no limit': ('effective_cap is not None and rank', 'effective_cap and rank'),
    'gap held when exactly met': ('mins_since_last < campaign.min_gap_min', 'mins_since_last <= campaign.min_gap_min'),
    'never-sent gap read as 0 minutes': (
        "mins_since_last = None if since_last is None else since_last // MINUTE",
        "mins_since_last = 0 if since_last is None else since_last // MINUTE",
    ),
    'rank by id, not approved_at': ('(draft.approved_at is None, draft.approved_at or 0, draft.id)', 'draft.id'),
}


class PaceTestCase(unittest.TestCase):
    _pages = {}

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def render(self, query='', mutation=None):
        cache_key = (query, json.dumps(mutation))
        if cache_key not in PaceTestCase._pages:
            script = RENDER.replace('{mutation!r}', repr(json.dumps(mutation)))
            script = script.replace("{query!r}", repr(query))
            result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = json.loads(result.stdout)
            self.assertEqual(rendered['status'], 200)
            PaceTestCase._pages[cache_key] = rendered
        return PaceTestCase._pages[cache_key]

    def cards(self, query='', mutation=None):
        by_id = {}
        for markup in CARD.findall(self.render(query, mutation)['html']):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(len(found), 1)
            by_id[int(found.pop())] = markup
        return by_id

    def stamp(self, key, index=0, **kwargs):
        markup = self.cards(**kwargs)[approved[(key, index)]]
        found = [html.unescape(t) for t in STAMP.findall(markup)]
        self.assertEqual(len(found), 1, 'an approved card carries exactly one stamp')
        return found[0]

    def held(self, query='', mutation=None):
        """Approved draft ids whose card is stamped held (a set), among the cards on the page."""
        out = set()
        for draft_id, markup in self.cards(query, mutation).items():
            if draft_id in approved.values() and '— held:' in STAMP.search(markup).group(1):
                out.add(draft_id)
        return out


def _handed_out():
    env = {**os.environ, 'DATABASE_URL': database.url}
    done = subprocess.run(['node', SOC_CLI, 'approved'], env=env, capture_output=True, text=True, cwd=REPO_ROOT)
    assert done.returncode == 0, done.stderr
    return {int(item['id']) for item in json.loads(done.stdout)}


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class OracleTest(PaceTestCase):
    """1. `soc approved` hands out exactly the approved drafts whose card is not stamped held."""

    def test_the_fixture_exercises_every_outcome(self):
        # Positive control: the expectations are not all one answer.
        self.assertEqual(
            {value for value in expectation.values()}, {None, 'cap', 'gap', 'status', 'window'}
        )

    def test_the_hand_out_passes_exactly_the_cards_not_stamped_held(self):
        handed_out = _handed_out()
        everything = set(approved.values())
        self.assertEqual(everything - self.held(), handed_out & everything)
        for (key, index), reason in expectation.items():
            with self.subTest(campaign=key, index=index):
                self.assertEqual(approved[(key, index)] in handed_out, reason is None)

    def test_the_card_stamps_what_the_fixture_expects(self):
        for (key, index), reason in expectation.items():
            with self.subTest(campaign=key, index=index):
                stamp = self.stamp(key, index)
                pattern = {
                    None: FLOWING_STAMP,
                    'cap': CAP_STAMP,
                    'gap': GAP_STAMP,
                    'status': STATUS_STAMP,
                    'window': WINDOW_STAMP,
                }[reason]
                self.assertRegex(stamp, pattern)

    def test_a_filtered_view_does_not_miscount_the_rank(self):
        handed_out = _handed_out()
        everything = set(approved.values())
        for key in ('capped', 'single', 'ramp_day3'):
            query = f'?campaign={campaign_ids[key]}'
            with self.subTest(view=query):
                cards = self.cards(query)
                mine = {approved[k] for k in approved if k[0] == key}
                self.assertEqual({d for d in cards if d in everything}, mine)
                self.assertEqual(self.held(query), mine - handed_out)
        # `needs=me` shows only waiting drafts: no approved card, so nothing to be held or miscounted,
        # and the waiting cards of a capped campaign carry no pace stamp.
        page = self.cards('?needs=me')
        self.assertFalse(set(page) & everything)
        for markup in page.values():
            self.assertNotIn('— held:', markup)


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class MutantTest(PaceTestCase):
    """2. Each mutant of the pace rule disagrees with the hand-out somewhere."""

    def disagreements(self, mutation):
        handed_out = _handed_out()
        everything = set(approved.values())
        return self.held(mutation=mutation) ^ (everything - handed_out)

    def test_the_unmutated_rule_agrees_everywhere(self):
        self.assertEqual(self.disagreements(None), set())

    def test_every_mutant_disagrees_with_the_hand_out(self):
        for name, (old, new) in MUTANTS.items():
            with self.subTest(mutant=name):
                self.assertTrue(
                    self.disagreements({'old': old, 'new': new}), f'the examples do not catch: {name}'
                )


class StampTest(PaceTestCase):
    """3. One stamp per card, its reason, and its figures."""

    def test_a_cap_stamp_names_the_sends_and_the_cap_in_force(self):
        found = CAP_STAMP.match(self.stamp('capped', 0))
        self.assertEqual((found['sent'], found['cap']), ('3', '5'))
        ramp = CAP_STAMP.match(self.stamp('ramp_day1', 2))
        self.assertEqual((ramp['sent'], ramp['cap']), ('0', '2'), 'the ramped cap, not daily_cap')
        ramp3 = CAP_STAMP.match(self.stamp('ramp_day3', 2))
        self.assertEqual((ramp3['sent'], ramp3['cap']), ('4', '6'))

    def test_a_gap_stamp_names_the_minutes_and_the_gap(self):
        found = GAP_STAMP.match(self.stamp('gap_short', 0))
        self.assertEqual(found['gap'], '30')
        self.assertIn(int(found['since']), (10, 11))

    def test_the_oldest_approvals_pass_not_the_lowest_ids(self):
        # 'capped' was inserted newest approval first: ids ascend while approved_at descends.
        ids = [approved[('capped', i)] for i in range(4)]
        self.assertEqual(ids, sorted(ids))
        self.assertRegex(self.stamp('capped', 0), CAP_STAMP)
        self.assertRegex(self.stamp('capped', 1), CAP_STAMP)
        self.assertRegex(self.stamp('capped', 2), FLOWING_STAMP)
        self.assertRegex(self.stamp('capped', 3), FLOWING_STAMP)

    def test_both_limits_binding_carries_the_cap_stamp_only(self):
        stamp = self.stamp('both')
        self.assertRegex(stamp, CAP_STAMP)
        self.assertNotIn('gap', stamp)

    def test_status_and_window_stamps_win_over_pace(self):
        self.assertRegex(self.stamp('paused_capped'), STATUS_STAMP)
        self.assertRegex(self.stamp('window_capped'), WINDOW_STAMP)
        self.assertNotIn('daily cap', self.stamp('window_capped'))

    def test_a_waiting_card_is_never_held_and_keeps_its_warning_unchanged(self):
        cards = self.cards()
        for key, draft_id in waiting.items():
            with self.subTest(campaign=key):
                markup = cards[draft_id]
                self.assertEqual(STAMP.findall(markup), [])
                self.assertEqual(ASK.findall(markup), [])


class QueryCostTest(PaceTestCase):
    """4. Held cards cost no statement of their own."""

    def tearDown(self):
        if database is None:
            return
        database.sql('delete from drafts where body like %s', ('padding draft%',))
        PaceTestCase._pages.clear()

    def test_fifty_more_held_drafts_cost_the_same_statements(self):
        before = self.render()
        self.assertGreater(before['html'].count('— held:'), 0)
        for index in range(55):
            key = ('capped', 'cap_zero', 'gap_short')[index % 3]
            database.sql(
                """insert into drafts (network, kind, status, body, campaign_id, approved_at)
                   values ('linkedin', 'comment', 'approved', %s, %s, now())""",
                (f'padding draft {index}', campaign_ids[key]),
            )
        PaceTestCase._pages.clear()
        after = self.render()
        self.assertEqual(
            after['html'].count('<article class="card'), before['html'].count('<article class="card') + 55
        )
        self.assertEqual(after['queries'], before['queries'], '\n'.join(after['sql']))
        self.assertEqual(len([s for s in after['sql'] if 'FROM "drafts"' in s]), 1)


class SourceTest(unittest.TestCase):
    def test_the_pace_clock_is_the_database_not_python(self):
        code = re.sub(r'""".*?"""', '', PACE_SOURCE.read_text(encoding='utf-8'), flags=re.S)
        for forbidden in ('timezone.now', 'datetime.now', 'time.time', 'utcnow', 'zoneinfo'):
            self.assertNotIn(forbidden, code)
        self.assertIn('Now()', code)

    def test_the_pace_branches_come_after_status_and_window_and_guard_on_the_campaign(self):
        markup = re.sub(r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}', '', QUEUE_HTML.read_text(encoding='utf-8'), flags=re.S)
        status = markup.index("draft.campaign.status != 'active' %}<span class=\"stamp\"")
        window = markup.index("draft.send_window_closed %}<span class=\"stamp\"")
        cap = markup.index("{% elif draft.status == 'approved' and draft.campaign and draft.pace_hold == 'cap' %}")
        gap = markup.index("{% elif draft.status == 'approved' and draft.campaign and draft.pace_hold == 'gap' %}")
        flowing = markup.index('— agent will send</span>')
        self.assertLess(status, window)
        self.assertLess(window, cap)
        self.assertLess(cap, gap)
        self.assertLess(gap, flowing)


if __name__ == '__main__':
    unittest.main()
