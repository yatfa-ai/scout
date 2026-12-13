"""The queue says «held» where the campaign's SEND WINDOW withholds, from the hand-out's own rule.

`commands.approved` in `bin/soc.mjs` leaves out an approved draft whose campaign has a send
window that is shut right now (`CAMPAIGN_SEND_WINDOW_SQL`; `soc pace --campaign` calls the same
predicate `send_window_open`). `/queue/` knew only the campaign's STATUS, so an approved draft in
an `active` campaign at 03:00, on a weekend, or outside 09-17 still read «agent will send»: the
promise scout-124/125 removed for paused and done campaigns, reopened by the window.

The queue now carries one more column per draft, `send_window_closed`, computed by the DATABASE
on its own clock inside the statement that already reads the drafts (`social/send_window.py`),
and `queue.html` stamps the card from it. Claims, each with a mutant that must go red:

  1. the fragment IS the hand-out's rule. `social.send_window.SEND_WINDOW_OPEN_SQL`, the text of
     `CAMPAIGN_SEND_WINDOW_SQL` read out of `bin/soc.mjs`, `soc pace --campaign`'s
     `send_window_open` and the card's stamp all agree on every fixture row: open, closed, wrong
     weekday, NULL hours under a zone, `send_days = '{}'`, `until = 24`, a zone whose local hour
     is not the UTC one, and no zone at all. And `soc approved` hands out exactly the approved
     drafts whose card is not stamped «held». (Mutants: drop the window clause; read the clock in
     UTC instead of the campaign zone.)
  2. an approved draft of an active campaign with a closed window carries ONE stamp, naming the
     window; a paused campaign with a closed window keeps the status stamp (never two); a
     campaign-less draft and a campaign with no `send_tz` are never held.
  3. a waiting card carries exactly one warning. (Mutant: drop the `draft.campaign and` guard,
     which the source-level examples catch, since a campaign-less row is never closed in SQL.)
  4. the page costs no statement per held card.

⚠️ Every window is set RELATIVE TO THE DATABASE'S OWN `now() at time zone`, never to a fixed clock
hour, so the fixture means the same at any time the suite runs. Open windows are a few hours wide
around the local hour and closed ones lie well away from it, so a run that straddles an hour
boundary reads the same.

Content claims are asserted on EXTRACTED elements (the card's stamp span, its `.ask` divs), the
rule `tests/test_queue_held.py` states. The fixture seeds none of the words under test.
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

SCRATCH_DB = f'scout_django_queue_window_test_{os.getpid()}'
OPERATOR = 'queue-window-tests-operator'

QUEUE_HTML = PROJECT_DIR / 'social' / 'templates' / 'social' / 'queue.html'
SOC_MJS = REPO_ROOT / 'bin' / 'soc.mjs'
SOC_CLI = str(SOC_MJS)

DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun']

CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
STAMP = re.compile(r'<span class="stamp">(.*?)</span>', re.S)
ASK = re.compile(r'<div class="ask">(.*?)</div>', re.S)

WINDOW_HELD_STAMP = re.compile(
    r"^approved \d{2}\.\d{2} \d{2}:\d{2} — held: the campaign's send window is closed; "
    r'the agent will send it when the window opens$'
)
STATUS_HELD_STAMP = re.compile(
    r'^approved \d{2}\.\d{2} \d{2}:\d{2} — held: the agent will not send it while the campaign is paused$'
)
FLOWING_STAMP = re.compile(r'^approved \d{2}\.\d{2} \d{2}:\d{2} — agent will send$')

TEMPLATE_COMMENT = re.compile(r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}', re.S)
IF_OR_ELIF_TAG = re.compile(r'\{%\s*(?:el)?if\s+(?P<cond>[^%]*?)\s*%\}')

RENDER_QUEUE = f"""
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
response = client.get(reverse('queue'))
print(json.dumps({{'status': response.status_code, 'html': response.content.decode('utf-8')}}))
"""

QUERY_COUNT = f"""
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
url = reverse('queue')
client.get(url)
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
body = response.content.decode('utf-8')
print(json.dumps({{
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'sql': [query['sql'] for query in captured.captured_queries],
    'cards': body.count('<article class="card'),
    'held_stamps': body.count('— held:'),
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

# The campaigns, built in `_campaign_rows` once the database's local hours are known.
database = None
rows = {}  # key -> {'id', 'tz', 'from', 'until', 'days', 'status', 'open'}
draft_ids = {}  # (campaign key or None, 'approved' | 'waiting') -> draft id


def _local_clock(zone):
    """`(hour, isodow)` of the database's `now()` read in `zone`."""
    row = database.sql(
        'select extract(hour from now() at time zone %s)::int as h,'
        ' extract(isodow from now() at time zone %s)::int as d',
        (zone, zone),
    )[0]
    return row['h'], row['d']


def _around(hour):
    """An OPEN window that holds `hour` with margin either side (0..24)."""
    return max(hour - 1, 0), min(hour + 2, 24)


def _away_from(hour):
    """A CLOSED window that does not hold `hour` or its neighbours (valid CHECK range)."""
    return (hour + 2, hour + 4) if hour < 12 else (hour - 4, hour - 2)


def _campaign_rows():
    tokyo_hour, tokyo_dow = _local_clock('Asia/Tokyo')
    kiri_hour, _ = _local_clock('Pacific/Kiritimati')
    utc_hour, _ = _local_clock('UTC')
    today = DAYS[tokyo_dow - 1]
    tomorrow = DAYS[tokyo_dow % 7]
    open_lo, open_hi = _around(tokyo_hour)
    shut_lo, shut_hi = _away_from(tokyo_hour)
    kiri_lo, kiri_hi = _around(kiri_hour)
    utc_lo, utc_hi = _around(utc_hour)

    def c(tz, lo, hi, days, is_open, status='active'):
        return {'tz': tz, 'from': lo, 'until': hi, 'days': days, 'open': is_open, 'status': status}

    tokyo = 'Asia/Tokyo'
    return {
        'open_hours': c(tokyo, open_lo, open_hi, None, True),
        'closed_hours': c(tokyo, shut_lo, shut_hi, None, False),
        'open_today': c(tokyo, 0, 24, [today], True),
        'wrong_weekday': c(tokyo, 0, 24, [tomorrow], False),
        'null_hours': c(tokyo, None, None, None, True),
        'empty_days': c(tokyo, 0, 24, [], False),
        'until_24': c(tokyo, 0, 24, None, True),
        # No zone at all: no window, never held. The shape of every campaign before the columns.
        'no_zone': c(None, None, None, None, None),
        # +14h from UTC: the local hour and the UTC hour are never inside the same narrow window.
        'zone_not_utc_open': c('Pacific/Kiritimati', kiri_lo, kiri_hi, None, True),
        'zone_not_utc_closed': c('Pacific/Kiritimati', utc_lo, utc_hi, None, False),
        # The status lifecycle wins: a paused campaign with a shut window is stamped by its status.
        'paused_closed': c(tokyo, shut_lo, shut_hi, None, False, status='paused'),
    }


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


def _seed():
    for key, spec in _campaign_rows().items():
        spec['id'] = database.sql(
            """insert into campaigns (name, status, send_tz, send_from_hour, send_until_hour, send_days)
               values (%s, %s, %s, %s, %s, %s::text[]) returning id""",
            (f'Window-check {key}', spec['status'], spec['tz'], spec['from'], spec['until'], spec['days']),
        )[0]['id']
        rows[key] = spec
    for key in [None, *rows]:
        for status in ('approved', 'waiting'):
            stamp = 'now()' if status == 'approved' else 'null'
            draft_ids[(key, status)] = database.sql(
                f"""insert into drafts (network, kind, status, body, campaign_id, approved_at)
                    values ('linkedin', 'comment', %s, %s, %s, {stamp}) returning id""",
                (status, f'{status} draft for the window check, {key}', rows[key]['id'] if key else None),
            )[0]['id']


def _closed_sql(alias='c'):
    """The Django fragment's CLOSED predicate with `alias.<column>` operands."""
    from_social = _fragment()
    return from_social.format(
        tz=f'{alias}.send_tz',
        from_hour=f'{alias}.send_from_hour',
        until_hour=f'{alias}.send_until_hour',
        days=f'{alias}.send_days',
    )


def _fragment():
    """`SEND_WINDOW_CLOSED_SQL`, read without importing Django into the test process."""
    source = (PROJECT_DIR / 'social' / 'send_window.py').read_text(encoding='utf-8')
    namespace = {}
    start = source.index('SEND_WINDOW_OPEN_SQL = (')
    end = source.index('\n\n\nclass SendWindowClosed')
    exec(source[start:end], namespace)  # two string constants; no import, no database
    return namespace['SEND_WINDOW_CLOSED_SQL']


def _node_predicate():
    """`CAMPAIGN_SEND_WINDOW_SQL` out of `bin/soc.mjs`, as a SQL string over alias `c`."""
    source = SOC_MJS.read_text(encoding='utf-8')
    found = re.search(r'const CAMPAIGN_SEND_WINDOW_SQL = `(.*?)`;', source, re.S)
    assert found, 'bin/soc.mjs no longer defines CAMPAIGN_SEND_WINDOW_SQL by that name'
    assert '${' not in found.group(1)
    return found.group(1)


def _template_markup():
    return TEMPLATE_COMMENT.sub('', QUEUE_HTML.read_text(encoding='utf-8'))


class WindowTestCase(unittest.TestCase):
    _page = None

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def cards(self):
        if WindowTestCase._page is None:
            rendered = self.probe(RENDER_QUEUE)
            self.assertEqual(rendered['status'], 200)
            WindowTestCase._page = rendered['html']
        by_id = {}
        for markup in CARD.findall(WindowTestCase._page):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(len(found), 1)
            by_id[int(found.pop())] = markup
        cards = {key: by_id[draft_id] for key, draft_id in draft_ids.items() if draft_id in by_id}
        self.assertEqual(sorted(cards, key=str), sorted(draft_ids, key=str))
        return cards

    def stamps(self, key, status='approved'):
        return [html.unescape(t) for t in STAMP.findall(self.cards()[(key, status)])]

    def asks(self, key, status='waiting'):
        return [html.unescape(t) for t in ASK.findall(self.cards()[(key, status)])]


class FragmentIsTheHandOutsRuleTest(WindowTestCase):
    """1. One rule: the Django fragment, the Node fragment, `soc pace` and the card agree."""

    def evaluate(self, predicate):
        """`{key: bool}` of `predicate` (over alias `c`) for every campaign row."""
        found = database.sql(
            f'select c.id, ({predicate}) as v from campaigns c where c.name like %s',
            ('Window-check %',),
        )
        by_id = {row['id']: row['v'] for row in found}
        return {key: by_id[spec['id']] for key, spec in rows.items()}

    def test_the_fixture_expectations_hold_for_the_node_fragment(self):
        # Positive control: the rows mean what their names say, judged by the hand-out's own text.
        verdicts = self.evaluate(_node_predicate())
        for key, spec in rows.items():
            with self.subTest(campaign=key):
                self.assertEqual(
                    verdicts[key], True if spec['open'] is None else spec['open']
                )

    def test_the_django_fragment_is_the_exact_negation_of_the_node_fragment(self):
        node_open = self.evaluate(_node_predicate())
        django_closed = self.evaluate(_closed_sql())
        for key in rows:
            with self.subTest(campaign=key):
                self.assertEqual(django_closed[key], not node_open[key])

    def test_the_card_stamps_held_exactly_where_the_hand_out_withholds(self):
        node_open = self.evaluate(_node_predicate())
        for key, spec in rows.items():
            with self.subTest(campaign=key):
                stamp = self.stamps(key)
                self.assertEqual(len(stamp), 1, 'an approved card carries exactly one stamp')
                held = '— held:' in stamp[0]
                self.assertEqual(held, spec['status'] != 'active' or not node_open[key])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_soc_pace_campaign_and_soc_approved_agree_with_the_card(self):
        env = {**os.environ, 'DATABASE_URL': database.url}

        def soc(*args):
            done = subprocess.run(
                ['node', SOC_CLI, *args], env=env, capture_output=True, text=True, cwd=REPO_ROOT
            )
            self.assertEqual(done.returncode, 0, done.stderr)
            return json.loads(done.stdout)

        handed_out = {int(item['id']) for item in soc('approved')}
        for key, spec in rows.items():
            with self.subTest(campaign=key):
                pace = soc('pace', '--campaign', str(spec['id']))
                self.assertEqual(
                    pace['send_window_open'],
                    None if spec['open'] is None else spec['open'],
                    '`soc pace --campaign` reads no window as null, never as open',
                )
                held = '— held:' in self.stamps(key)[0]
                self.assertEqual(
                    draft_ids[(key, 'approved')] in handed_out,
                    not held,
                    'the hand-out passes the draft exactly when its card is not stamped held',
                )
        self.assertIn(draft_ids[(None, 'approved')], handed_out)


class StampTest(WindowTestCase):
    """2. One stamp, naming the window; the status stamp still wins; no window means no hold."""

    def test_an_approved_draft_in_an_active_campaign_with_a_closed_window_names_the_window(self):
        for key in ('closed_hours', 'wrong_weekday', 'empty_days', 'zone_not_utc_closed'):
            with self.subTest(campaign=key):
                stamp = self.stamps(key)
                self.assertEqual(len(stamp), 1)
                self.assertRegex(stamp[0], WINDOW_HELD_STAMP)
                self.assertNotIn('while the campaign is', stamp[0])

    def test_an_approved_draft_inside_its_window_or_with_no_window_keeps_the_flowing_stamp(self):
        for key in ('open_hours', 'open_today', 'null_hours', 'until_24', 'no_zone', 'zone_not_utc_open'):
            with self.subTest(campaign=key):
                stamp = self.stamps(key)
                self.assertEqual(len(stamp), 1)
                self.assertRegex(stamp[0], FLOWING_STAMP)

    def test_a_campaign_less_approved_draft_is_never_held(self):
        stamp = self.stamps(None)
        self.assertEqual(len(stamp), 1)
        self.assertRegex(stamp[0], FLOWING_STAMP)

    def test_a_paused_campaign_with_a_closed_window_carries_the_status_stamp_only(self):
        stamp = self.stamps('paused_closed')
        self.assertEqual(len(stamp), 1, 'one stamp, never two')
        self.assertRegex(stamp[0], STATUS_HELD_STAMP)
        self.assertNotIn('send window', stamp[0])


class WaitingWarningTest(WindowTestCase):
    """3. A waiting card carries exactly one warning."""

    def test_a_waiting_draft_with_a_closed_window_carries_one_send_window_warning(self):
        for key in ('closed_hours', 'wrong_weekday', 'empty_days', 'zone_not_utc_closed'):
            with self.subTest(campaign=key):
                asks = self.asks(key)
                self.assertEqual(len(asks), 1)
                self.assertIn('Send window closed:', asks[0])
                self.assertIn('send window is closed', asks[0])
                self.assertNotIn('Campaign is', asks[0])

    def test_a_paused_campaign_with_a_closed_window_carries_only_the_status_warning(self):
        asks = self.asks('paused_closed')
        self.assertEqual(len(asks), 1, 'one warning, never two')
        self.assertIn('Campaign is paused:', asks[0])

    def test_no_warning_where_the_window_is_open_absent_or_the_draft_names_no_campaign(self):
        for key in ('open_hours', 'open_today', 'null_hours', 'until_24', 'no_zone', 'zone_not_utc_open', None):
            with self.subTest(campaign=key):
                self.assertEqual(self.asks(key), [])


class QueryCostTest(WindowTestCase):
    """4. A closed window costs no statement of its own, and a long queue stays constant."""

    def tearDown(self):
        if database is None:
            return
        database.sql('delete from drafts where body like %s', ('padding draft%',))
        WindowTestCase._page = None

    def test_fifty_more_held_drafts_cost_the_same_statements(self):
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        self.assertGreater(before['held_stamps'], 0, 'positive control: the page holds something')
        for index in range(55):
            key = ('closed_hours', 'wrong_weekday', 'empty_days')[index % 3]
            database.sql(
                """insert into drafts (network, kind, status, body, campaign_id, approved_at)
                   values ('linkedin', 'comment', 'approved', %s, %s, now())""",
                (f'padding draft {index}', rows[key]['id']),
            )
        after = self.probe(QUERY_COUNT)
        self.assertEqual(after['cards'], before['cards'] + 55)
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'{before["queries"]} -> {after["queries"]}\n' + '\n'.join(after['sql']),
        )
        drafts_statements = [s for s in after['sql'] if 'FROM "drafts"' in s]
        self.assertEqual(len(drafts_statements), 1, 'the page reads drafts in one statement')


class TemplateMarkupTest(unittest.TestCase):
    """The template's live markup, comments stripped. No database."""

    def conditions(self):
        return [m.group('cond') for m in IF_OR_ELIF_TAG.finditer(_template_markup())]

    def test_every_window_conditional_guards_on_the_campaign_first(self):
        found = [c for c in self.conditions() if 'send_window_closed' in c]
        self.assertEqual(len(found), 2, 'one for the stamp, one for the waiting notice')
        for cond in found:
            with self.subTest(condition=cond):
                self.assertRegex(cond, r'\bdraft\.campaign\s+and\s+draft\.send_window_closed\b')
        self.assertEqual(
            sorted(re.search(r"draft\.status == '(\w+)'", c).group(1) for c in found),
            ['approved', 'waiting'],
        )

    def test_the_window_notice_and_stamp_are_elifs_of_the_status_branches(self):
        markup = _template_markup()
        for status in ('approved', 'waiting'):
            with self.subTest(draft=status):
                self.assertIn(
                    "{% elif draft.status == '" + status + "' and draft.campaign and draft.send_window_closed %}",
                    markup,
                    'an elif, so a paused campaign with a shut window renders one stamp or warning',
                )

    def test_the_window_branch_comes_after_the_status_branch_so_one_stamp_wins(self):
        markup = _template_markup()
        status_at = markup.index("draft.campaign.status != 'active' %}<span class=\"stamp\"")
        window_at = markup.index("draft.send_window_closed %}<span class=\"stamp\"")
        flowing_at = markup.index('— agent will send</span>')
        self.assertLess(status_at, window_at)
        self.assertLess(window_at, flowing_at)

    def test_the_view_annotates_the_drafts_statement_from_the_shared_fragment(self):
        view = (PROJECT_DIR / 'social' / 'views.py').read_text(encoding='utf-8')
        self.assertIn('send_window_closed=SendWindowClosed(', view)
        for column in ('send_tz', 'send_from_hour', 'send_until_hour', 'send_days'):
            self.assertIn(f"F('campaign__{column}')", view)
        # The rule is SQL on the database clock: no Python time or zone library in the fragment.
        fragment = (PROJECT_DIR / 'social' / 'send_window.py').read_text(encoding='utf-8')
        code = re.sub(r'""".*?"""', '', fragment, flags=re.S)
        for forbidden in ('zoneinfo', 'datetime', 'timezone.now', 'pytz'):
            self.assertNotIn(forbidden, code)
        self.assertIn('now() at time zone', fragment)

    def test_the_help_paragraph_mentions_the_window_exception(self):
        found = re.findall(r'<p class="help">(.*?)</p>', _template_markup(), re.S)
        self.assertEqual(len(found), 1)
        self.assertIn("active campaign's send window is closed", found[0])
        self.assertLess(found[0].index('send window'), found[0].index('«Edit»'))


if __name__ == '__main__':
    unittest.main()
