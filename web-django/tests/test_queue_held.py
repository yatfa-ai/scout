"""The queue says «held» where the hand-out withholds: the stamp, the warning,
the help paragraph.

`commands.approved` in `bin/soc.mjs` is the only path that hands approved work
to an add-on, and since roadmap scout-95's sixth slice it leaves out an approved
draft whose campaign is `paused` or `done` — silently, as an empty queue rather
than a refusal. `/queue/` kept listing that draft (held work stays visible, which
is that slice's own criterion) but described it exactly as it describes a flowing
one: the stamp said «approved … — agent will send», the help paragraph promised
a send with no exception, and a WAITING card in such a campaign — the one the
operator is about to press Approve on — said nothing at all. The only signal was
the campaign tag reading `name [paused]`.

So an operator who approved a text in a campaign they had paused an hour earlier
was promised a send that would not happen, on the page whose job is to prevent
missed follow-ups. This module pins the three conditionals that close it. It
warns and refuses nothing: Approve on such a card is still allowed, which
`ApproveStaysAllowedTest` pins too.

Four claims, and each has a mutant that must fail a named example:

  1. the stamp branches on the hand-out's OWN predicate. An approved draft whose
     campaign is not `active` is stamped «held», the stamp names the campaign's
     status and does not say *agent will send*; an active campaign, or none,
     keeps the stamp the page has always rendered. The predicate is
     `draft.campaign.status != 'active'` — the same expression as the hand-out's
     `c.status = 'active'` — on purpose: if `commands.approved` ever changes what
     it withholds, this card must change with it, and
     `HandOutPredicateTest` is what names the coupling.
  2. a waiting draft in a non-active campaign carries ONE warning, in the
     card's existing `.ask` style, above the action row, naming the status.
  3. the help paragraph keeps the general rule and the sentence about «Edit» and
     states the exception.
  4. ⚠️ every new conditional guards `draft.campaign and` FIRST, and the notice
     is limited to `waiting` cards. `drafts.campaign_id` is nullable by the
     adoption decision in `schema.sql`, and in a Django template `None.status`
     resolves to `''` — so a test on `draft.campaign.status != 'active'` alone is
     TRUE for every campaign-less draft, which on the operator's real data is
     every card on the page, each reading «Campaign is : the agent will not send
     this text». A notice not limited to `waiting` would say «held» twice on an
     approved card: once in its stamp, once below the body.

⚠️ Every content claim is asserted on EXTRACTED elements, never on page text —
`tests/test_queue_target_url_link.py`'s rule, which `tests/test_queue_campaign.py`
follows for this same page. Cards are cut one per draft and matched through the
card's hidden draft id; the stamp is read out of its own span, the warning out of
its own `.ask` div. Grepping the page could not tell the stamp on a held card
from the same words in a neighbouring card, nor «no notice» from a notice the
extractor failed to see.

⚠️ The fixture seeds NONE of the words under test — neither `held`, nor *will not
send*, nor a status word — into a campaign name or a draft body. A negative
assertion ("no card of a flowing draft mentions holding") would otherwise match
the fixture's own text and fail against a correct template.

The source-level classes read the template's MARKUP, with every
`{% comment %}` block removed, and `bin/soc.mjs`. This template's comments name
the tags they explain at length, so a substring search over the raw file passes
against the prose alone on a tree where the tag itself is gone — the trap
`ViewLoadsTheCampaignTest` in `tests/test_queue_campaign.py` records for the
view. Stripping is what makes those examples fail on a revert even on a run that
cannot open a database.

The database is a scratch one built from `schema.sql` by `tests/_db.py` (see its
docstring for why neither test runner can host this), with the Django tables
`migrate` creates on top so the page's login gate has real users and sessions,
exactly as `tests/test_queue_transitions.py` does it. With no reachable Postgres
the rendering examples skip honestly; the source-level examples never skip.
"""

import html
import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, REPO_ROOT, run_probe

SCRATCH_DB = f'scout_django_queue_held_test_{os.getpid()}'

OPERATOR = 'queue-held-tests-operator'

QUEUE_HTML = PROJECT_DIR / 'social' / 'templates' / 'social' / 'queue.html'
SOC_MJS = REPO_ROOT / 'bin' / 'soc.mjs'

# --- the fixture -----------------------------------------------------------

# key -> (campaign name, campaign status). The names deliberately carry no
# status word and nothing the page says about a held draft: the words under test
# must come out of the TEMPLATE, or a negative assertion cannot tell a correct
# card from one that merely repeats the fixture.
CAMPAIGNS = {
    'active': ('Notice-check, first campaign', 'active'),
    'paused': ('Notice-check, second campaign', 'paused'),
    'done': ('Notice-check, third campaign', 'done'),
    # The shape the null guard exists for: a draft written before campaigns
    # existed, or one that names none on purpose.
    'none': (None, None),
}

# key -> (campaign key, draft status). Every open shape the page can show, so
# one render answers the stamp and the warning together: an approved card in
# each of the four campaign shapes, and a waiting card in each.
DRAFTS = {
    'approved_active': ('active', 'approved'),
    'approved_paused': ('paused', 'approved'),
    'approved_done': ('done', 'approved'),
    'approved_none': ('none', 'approved'),
    'waiting_active': ('active', 'waiting'),
    'waiting_paused': ('paused', 'waiting'),
    'waiting_done': ('done', 'waiting'),
    'waiting_none': ('none', 'waiting'),
}

# The shapes whose draft FLOWS: the hand-out hands it to an add-on.
FLOWING_KEYS = ('approved_active', 'approved_none', 'waiting_active', 'waiting_none')
# The shapes the hand-out withholds.
HELD_APPROVED_KEYS = ('approved_paused', 'approved_done')
HELD_WAITING_KEYS = ('waiting_paused', 'waiting_done')

# `drafts.approved_at`, SQL-side: an approved row carries a stamp, a waiting one
# none (`queue.approve` writes it with `Now()`, `queue.unapprove` clears it).
APPROVED_AT = {'approved': 'now()', 'waiting': 'null'}

# --- page extraction -------------------------------------------------------

# One `<article class="card">` per draft; the hidden id input is how a card is
# tied to the draft it was built from.
CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
# The stamp is its own span in the meta row; every notice on this card is a
# `.ask` div, and the held warning is the one that opens with the campaign.
STAMP = re.compile(r'<span class="stamp">(.*?)</span>', re.S)
ASK = re.compile(r'<div class="ask">(.*?)</div>', re.S)
HELD_WARNING = re.compile(r'<div class="ask"><b>Campaign is ([a-z]+):</b>(.*?)</div>', re.S)
ACTIONS_ROW = '<div class="actions">'
HELP_PARAGRAPH = re.compile(r'<p class="help">(.*?)</p>', re.S)

# What each stamp must read, in full. The date is `d.m H:i` on the row's own
# `approved_at`; the em dash is the template's.
FLOWING_STAMP = re.compile(r'^approved \d{2}\.\d{2} \d{2}:\d{2} — agent will send$')
HELD_STAMP = re.compile(
    r'^approved \d{2}\.\d{2} \d{2}:\d{2} — held: the agent will not send it while the campaign is (?P<status>[a-z]+)$'
)

# The help paragraph's three parts: the general rule, the exception, and the
# sentence about «Edit». Compared after `html.unescape`, so the apostrophe
# Django escapes needs no second spelling here.
GENERAL_RULE = 'After you press it, the agent sends the text and moves the card to «Sent»'
EXCEPTION = "unless the draft's campaign is paused or done: then the text is held until the campaign is active again"
EDIT_SENTENCE = '«Edit» returns the card to waiting: you will have to approve it again.'

# --- source-level reading --------------------------------------------------

# A `{% comment %}` block: removed before any source-level claim is made.
TEMPLATE_COMMENT = re.compile(r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}', re.S)
# An `{% if %}` tag and its condition, without the tag's own punctuation.
IF_TAG = re.compile(r'\{%\s*if\s+(?P<cond>[^%]*?)\s*%\}')

# The three operands of each new conditional, matched separately so the example
# does not depend on the order they are `and`-ed in.
IS_APPROVED = r"\bdraft\.status\s*==\s*'approved'"
IS_WAITING = r"\bdraft\.status\s*==\s*'waiting'"
# The null guard: the bare campaign, NOT its status — `draft.campaign and`.
NAMES_A_CAMPAIGN = r'\bdraft\.campaign\s+and\b'
CAMPAIGN_NOT_ACTIVE = r"\bdraft\.campaign\.status\s*!=\s*'active'"

# What each branch renders first, verbatim from the template.
HELD_STAMP_OPENING = (
    '<span class="stamp">approved {{ draft.approved_at|date:"d.m H:i" }} — held:'
)
FLOWING_STAMP_MARKUP = (
    '<span class="stamp">approved {{ draft.approved_at|date:"d.m H:i" }} — agent will send</span>'
)
HELD_WARNING_OPENING = '<div class="ask"><b>Campaign is {{ draft.campaign.status }}:</b>'

# The flowing stamp is the ELSE of the held branch, never an unconditional span:
# a stamp that is back to `{% if draft.status == 'approved' %}` alone is the
# defect this slice fixes, returning.
FLOWING_STAMP_AS_ELSE = re.compile(
    r"\{%\s*elif\s+draft\.status\s*==\s*'approved'\s*%\}\s*" + re.escape(FLOWING_STAMP_MARKUP)
)

# The hand-out's own WHERE, in `commands.approved`: an approved draft whose
# campaign is missing or `active`, and nothing else.
HAND_OUT_WHERE = re.compile(
    r"where d\.status = 'approved' and \(c\.id is null or c\.status = '(?P<status>[a-z]+)'\)"
)

# --- probes ----------------------------------------------------------------

MIGRATE_AND_CREATE_OPERATOR = f"""
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username={OPERATOR!r},
    defaults={{'is_staff': True, 'is_active': True}},
)
print('ok')
"""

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
print(json.dumps({{
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
}}))
"""

# One warm-up request, then the measured one — the shape of `QUERY_COUNT` in
# `tests/test_queue_campaign.py`.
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

APPROVE_THROUGH_THE_PAGE = f"""
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
response = client.post(reverse('queue_approve'), {{'id': os.environ['PROBE_ID']}})
print(json.dumps({{
    'status': response.status_code,
    'location': response.headers.get('Location'),
}}))
"""

# Module-level so the scratch database, its schema and `migrate` are paid for
# once; None when no Postgres answered, which the rendering examples skip on.
database = None
campaign_ids = {}
ids = {}


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The page's login gate needs real users and sessions; `migrate`
        # creates only the `django_*`/`auth_*` tables, never a social one
        # (every model is unmanaged), so it cannot touch the schema just
        # loaded from schema.sql.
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
    """The three campaigns, then one draft per shape of `DRAFTS`."""
    for key, (name, status) in CAMPAIGNS.items():
        if name is None:
            continue
        campaign_ids[key] = database.sql(
            'insert into campaigns (name, status) values (%s, %s) returning id',
            (name, status),
        )[0]['id']
    for index, (key, (campaign_key, status)) in enumerate(DRAFTS.items(), start=1):
        row = database.sql(
            f"""insert into drafts (network, kind, status, body, campaign_id, approved_at)
                values ('linkedin', 'post', %s, %s, %s, {APPROVED_AT[status]})
                returning id""",
            # A `post`, not a comment: a person-less comment now carries the «names no person»
            # notice (tests/test_queue_names_no_person.py), and these examples count a card's notices.
            # A body that names neither a status nor anything the page says
            # about a held draft — see the fixture note at the top.
            (status, f'draft {index} for the queue check', campaign_ids.get(campaign_key)),
        )[0]
        ids[key] = row['id']


def template_markup():
    """`queue.html` with every `{% comment %}` block removed.

    The live markup and nothing else: a comment in this template may quote the
    very tag it explains, so a search over the raw file passes against prose on
    a tree where the tag is gone.
    """
    source = QUEUE_HTML.read_text(encoding='utf-8')
    return TEMPLATE_COMMENT.sub('', source)


class QueueHeldTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, render once."""

    _page = None

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def page(self):
        if QueueHeldTestCase._page is None:
            rendered = self.probe(RENDER_QUEUE)
            self.assertEqual(rendered['status'], 200)
            QueueHeldTestCase._page = rendered['html']
        return QueueHeldTestCase._page

    def forget_page(self):
        """The stored rows are about to change, or have changed and come back."""
        QueueHeldTestCase._page = None

    def cards(self):
        """`{shape key: card markup}` for every draft the fixture stored.

        Keyed through the card's hidden draft id rather than through its text:
        a card is matched to the row it was built from by identity.
        """
        by_id = {}
        for markup in CARD.findall(self.page()):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(
                len(found), 1, f'a card must carry exactly one draft id: {markup!r}'
            )
            by_id[int(found.pop())] = markup
        cards = {key: by_id[draft_id] for key, draft_id in ids.items() if draft_id in by_id}
        self.assertEqual(
            sorted(cards),
            sorted(ids),
            'every seeded draft must render a card the extractor can find',
        )
        return cards

    def card(self, key):
        """The markup of the card built from the draft seeded under `key`."""
        return self.cards()[key]

    def stamps_in(self, key):
        """Every `.stamp` text on that card, unescaped and in order."""
        return [html.unescape(text) for text in STAMP.findall(self.card(key))]

    def asks_in(self, key):
        """Every `.ask` text on that card — the notices — unescaped, in order."""
        return [html.unescape(text) for text in ASK.findall(self.card(key))]

    def warnings_in(self, key):
        """`[(campaign status, warning body)]` for each held warning on a card."""
        return [
            (status, html.unescape(body)) for status, body in HELD_WARNING.findall(self.card(key))
        ]

    def help_text(self):
        """The page's one help paragraph, unescaped."""
        found = HELP_PARAGRAPH.findall(self.page())
        self.assertEqual(len(found), 1, 'the page must carry exactly one help paragraph')
        return html.unescape(found[0])


class ExtractorTest(QueueHeldTestCase):
    """Positive controls: the extractors read the cards they are asked for."""

    def test_the_extractor_reads_the_stamp_of_the_card_it_was_asked_for(self):
        # Against a page the extractor cannot read, every "no stamp says held"
        # and "no notice" claim below would pass vacuously.
        stamps = self.stamps_in('approved_active')
        self.assertEqual(len(stamps), 1, 'an approved card must carry exactly one stamp')
        self.assertRegex(
            stamps[0],
            FLOWING_STAMP,
            'the approved card of an active campaign must carry the flowing stamp, in full',
        )

    def test_the_extractor_reads_the_warning_of_the_card_it_was_asked_for(self):
        warnings = self.warnings_in('waiting_paused')
        self.assertEqual(len(warnings), 1, 'the held waiting card must carry one warning')


class HeldStampTest(QueueHeldTestCase):
    """1. The stamp branches on the hand-out's own predicate."""

    def test_an_approved_draft_in_an_active_campaign_or_naming_none_keeps_the_flowing_stamp(
        self,
    ):
        for key in ('approved_active', 'approved_none'):
            with self.subTest(shape=key):
                stamps = self.stamps_in(key)
                self.assertEqual(len(stamps), 1, 'an approved card must carry exactly one stamp')
                self.assertRegex(stamps[0], FLOWING_STAMP)
                self.assertNotIn(
                    'held', stamps[0].lower(), 'a draft the hand-out lets through is not held'
                )

    def test_an_approved_draft_in_a_paused_or_done_campaign_is_stamped_held_naming_the_status(
        self,
    ):
        for key, status in (('approved_paused', 'paused'), ('approved_done', 'done')):
            with self.subTest(shape=key):
                stamps = self.stamps_in(key)
                self.assertEqual(len(stamps), 1, 'an approved card must carry exactly one stamp')
                self.assertRegex(stamps[0], HELD_STAMP)
                self.assertEqual(
                    HELD_STAMP.match(stamps[0]).group('status'),
                    status,
                    'the stamp must name the campaign\'s own status word',
                )
                self.assertNotIn(
                    'agent will send',
                    stamps[0],
                    'a held draft must not be promised the send the hand-out withholds',
                )

    def test_a_held_approved_card_carries_no_second_notice(self):
        # The approved card says «held» once, in its stamp. A warning block as
        # well would say it twice — which is what a notice not limited to
        # `waiting` cards would render here.
        for key in HELD_APPROVED_KEYS:
            with self.subTest(shape=key):
                card = self.card(key)
                self.assertEqual(
                    self.asks_in(key), [], 'the approved card must carry no notice block'
                )
                self.assertNotIn('<div class="ask"', card)
                self.assertEqual(
                    card.lower().count('will not send'),
                    1,
                    '«will not send» belongs on this card once, in the stamp',
                )


class WaitingWarningTest(QueueHeldTestCase):
    """2. The waiting card warns before Approve."""

    def test_a_waiting_draft_in_a_paused_or_done_campaign_carries_one_warning_naming_the_status(
        self,
    ):
        for key, status in (('waiting_paused', 'paused'), ('waiting_done', 'done')):
            with self.subTest(shape=key):
                warnings = self.warnings_in(key)
                self.assertEqual(
                    len(warnings), 1, 'a held waiting card must carry exactly one warning'
                )
                self.assertEqual(warnings[0][0], status)
                self.assertIn(
                    'the agent will not send this text',
                    warnings[0][1],
                    'the warning must say the text will not be sent',
                )
                # The approved stamp is not on a waiting card, whatever its
                # campaign: the warning is this card's only word about holding.
                self.assertEqual(self.stamps_in(key), [])

    def test_the_warning_is_the_only_notice_and_sits_above_the_approve_row(self):
        for key in HELD_WAITING_KEYS:
            with self.subTest(shape=key):
                card = self.card(key)
                self.assertEqual(
                    len(self.asks_in(key)), 1, 'the warning must be the card\'s one notice'
                )
                self.assertLess(
                    card.index('Campaign is'),
                    card.index(ACTIONS_ROW),
                    'the warning must be readable above the buttons it is asking about',
                )

    def test_a_waiting_draft_in_an_active_campaign_or_naming_none_carries_no_warning(self):
        for key in ('waiting_active', 'waiting_none'):
            with self.subTest(shape=key):
                self.assertEqual(self.asks_in(key), [], 'a flowing waiting card carries no notice')
                self.assertNotIn('Campaign is', self.card(key))

    def test_a_campaign_less_waiting_card_does_not_read_an_empty_status(self):
        # The null guard's own example, on its own line: without
        # `draft.campaign and` the template renders «Campaign is :» on every
        # pre-campaign draft, which is every draft in the operator's real data.
        self.assertNotIn('Campaign is :', self.page())


class NothingElseMentionsHoldingTest(QueueHeldTestCase):
    """No card the hand-out lets through says a word about holding."""

    def test_no_card_of_an_active_or_campaign_less_draft_mentions_holding_anywhere(self):
        for key in FLOWING_KEYS:
            with self.subTest(shape=key):
                card = self.card(key)
                self.assertNotIn('held', card.lower())
                self.assertNotIn('will not send', card.lower())
                self.assertNotIn('Campaign is', card)


class HelpParagraphTest(QueueHeldTestCase):
    """3. The help paragraph states its own exception."""

    def test_the_help_paragraph_keeps_the_general_rule_and_the_edit_sentence(self):
        text = self.help_text()
        self.assertIn(GENERAL_RULE, text, 'the general rule must still be stated')
        self.assertIn(EDIT_SENTENCE, text, 'the sentence about «Edit» must still be stated')

    def test_the_help_paragraph_states_the_exception_for_a_paused_or_done_campaign(self):
        text = self.help_text()
        self.assertIn(EXCEPTION, text)
        self.assertLess(
            text.index(GENERAL_RULE),
            text.index(EXCEPTION),
            'the exception must follow the rule it qualifies',
        )
        self.assertLess(
            text.index(EXCEPTION),
            text.index(EDIT_SENTENCE),
            'and the sentence about «Edit» must still come last',
        )


class ApproveStaysAllowedTest(QueueHeldTestCase):
    """This slice warns; it refuses nothing.

    The warning sits on the card whose button it is about, so the regression it
    invites is a template that hides or disables Approve. The hand-out is where
    a non-active campaign is enforced; the page only says so.
    """

    def tearDown(self):
        if database is None:
            return
        database.sql(
            "update drafts set status = 'waiting', approved_at = null where id = %s",
            (ids['waiting_paused'],),
        )
        self.forget_page()

    def test_approving_a_waiting_draft_in_a_paused_campaign_is_still_allowed(self):
        result = self.probe(APPROVE_THROUGH_THE_PAGE, PROBE_ID=str(ids['waiting_paused']))

        self.assertEqual(result['status'], 302)
        self.assertEqual(result['location'], '/queue/')
        row = database.sql(
            'select status, approved_at from drafts where id = %s', (ids['waiting_paused'],)
        )[0]
        self.assertEqual(row['status'], 'approved', 'Approve must still move the row')
        self.assertIsNotNone(row['approved_at'], 'and still stamp it')
        sibling = database.sql(
            'select status, approved_at from drafts where id = %s', (ids['waiting_done'],)
        )[0]
        self.assertEqual(
            (sibling['status'], sibling['approved_at']),
            ('waiting', None),
            'the approval must not have swept along a sibling card',
        )


class PageCostTest(QueueHeldTestCase):
    """Reading `draft.campaign.status` costs no query.

    `queue_page` already loads each draft with `select_related('campaign')`, so
    the status is on the row the card was built from. A template that fetched it
    again — or a view that grew a second read to decide «held» — would show up
    here as a page whose cost depends on how many of its cards are held.
    `tests/test_queue_campaign.py::QueueQueryCountTest` is the example with
    teeth for the join itself.
    """

    def tearDown(self):
        if database is None:
            return
        for key, (name, status) in CAMPAIGNS.items():
            if name is not None:
                database.sql('update campaigns set status = %s where name = %s', (status, name))
        self.forget_page()

    def test_a_page_with_held_cards_costs_the_queries_the_same_cards_cost_with_none(self):
        held = self.probe(QUERY_COUNT)
        self.assertEqual(held['status'], 200)
        self.assertEqual(held['cards'], len(DRAFTS))

        # Every campaign made active: same drafts, same cards, none held.
        database.sql("update campaigns set status = 'active'")
        flowing = self.probe(QUERY_COUNT)

        self.assertEqual(flowing['status'], 200)
        # Positive control: the page really did stop holding anything, so an
        # equal cost is a statement about the template and not about a flip
        # that did nothing.
        self.assertEqual(held['held_stamps'], len(HELD_APPROVED_KEYS))
        self.assertEqual(flowing['held_stamps'], 0)
        self.assertEqual(flowing['cards'], held['cards'])
        self.assertEqual(
            held['queries'],
            flowing['queries'],
            'a held card costs a query a flowing one does not: '
            f'{held["queries"]} against {flowing["queries"]}\n'
            + '\n'.join(held['sql']),
        )


class TemplateMarkupTest(unittest.TestCase):
    """The template's live markup, comments stripped. No database.

    The rendering examples above are the ones with teeth, but they skip without
    a local Postgres. These fail on a reverted template even on a run that
    cannot open a database — the precedent of `ViewLoadsTheCampaignTest` in
    `tests/test_queue_campaign.py`.
    """

    def setUp(self):
        self.markup = template_markup()

    def branches(self):
        """`[(condition, what follows the tag)]` for every `{% if %}`, in order."""
        return [(found.group('cond'), self.markup[found.end():]) for found in IF_TAG.finditer(self.markup)]

    def branch(self, *operands):
        """The first `{% if %}` whose condition carries every one of `operands`.

        Returns `(condition, the markup that follows the tag)`.
        """
        for cond, following in self.branches():
            if all(re.search(operand, cond) for operand in operands):
                return cond, following.lstrip()
        self.fail(f'no {{% if %}} carries all of {operands!r} in:\n{self.markup}')

    def test_the_source_examples_read_the_markup_and_not_the_comments(self):
        # Positive control for this whole class: the raw file carries prose
        # that quotes the tags, and the stripped markup carries neither that
        # prose nor the path of this very module.
        raw = QUEUE_HTML.read_text(encoding='utf-8')
        self.assertNotEqual(self.markup, raw, 'the template carries comments to strip')
        self.assertIn('tests/test_queue_held.py', raw)
        self.assertNotIn('tests/test_queue_held.py', self.markup)
        self.assertIn('<article class="card', self.markup, 'the markup must survive stripping')

    def test_the_held_stamp_is_guarded_by_the_hand_out_predicate(self):
        _cond, following = self.branch(IS_APPROVED, NAMES_A_CAMPAIGN, CAMPAIGN_NOT_ACTIVE)
        self.assertTrue(
            following.startswith(HELD_STAMP_OPENING),
            f'the approved-and-not-active branch must open the held stamp, got: {following[:120]!r}',
        )

    def test_the_flowing_stamp_is_the_else_of_that_predicate_never_unconditional(self):
        self.assertRegex(
            self.markup,
            FLOWING_STAMP_AS_ELSE,
            '«agent will send» must be the else of the held branch, not a stamp on every '
            'approved card',
        )
        self.assertEqual(
            self.markup.count('— agent will send</span>'),
            1,
            'the flowing stamp must be rendered from exactly one place',
        )

    def test_the_waiting_warning_is_guarded_on_the_draft_status_and_the_campaign(self):
        _cond, following = self.branch(IS_WAITING, NAMES_A_CAMPAIGN, CAMPAIGN_NOT_ACTIVE)
        self.assertTrue(
            following.startswith(HELD_WARNING_OPENING),
            f'the waiting-and-not-active branch must open the warning, got: {following[:120]!r}',
        )

    def test_the_help_paragraph_carries_the_exception_clause_in_the_template(self):
        # The template's own text: the apostrophe is a literal here, before
        # Django escapes it at render time.
        found = HELP_PARAGRAPH.findall(self.markup)
        self.assertEqual(len(found), 1, 'the page must carry exactly one help paragraph')
        self.assertIn(GENERAL_RULE, found[0])
        self.assertIn(EXCEPTION, found[0], 'the help paragraph must state the exception')
        self.assertIn(EDIT_SENTENCE, found[0])

    def test_the_waiting_warning_sits_above_the_action_row_in_the_template(self):
        self.assertIn(HELD_WARNING_OPENING, self.markup)
        warning_at = self.markup.index(HELD_WARNING_OPENING)
        actions_at = self.markup.index(ACTIONS_ROW)
        self.assertLess(
            warning_at,
            actions_at,
            'the warning must be placed before the action row it warns about',
        )
        # And nothing else is said between them: the warning is the last thing
        # before the buttons, not one notice among several. The one allowed
        # companion is the send-window notice, the `{% elif %}` of the SAME tag
        # (`tests/test_queue_send_window.py` pins that it is an elif, so a card
        # still renders exactly one of the two).
        between = self.markup[warning_at:actions_at]
        self.assertEqual(
            between.count('<div class="ask">'),
            2,
            'only the warning and the send-window elif of its own tag may sit before the action row',
        )
        self.assertEqual(between.count('{% elif '), 1)
        self.assertEqual(between.count('{% endif %}'), 1)


class HandOutPredicateTest(unittest.TestCase):
    """The card's predicate is the hand-out's. No database.

    `commands.approved` in `bin/soc.mjs` decides what is held; the card only
    says so. If the hand-out is ever changed — `done` allowed through, a fourth
    status — this example is what fails, naming that `queue.html` must change
    with it rather than keep stamping «held» for a draft that flows.
    """

    def test_the_hand_out_withholds_what_the_card_calls_held(self):
        hand_out = SOC_MJS.read_text(encoding='utf-8')
        status = HAND_OUT_WHERE.search(hand_out)
        self.assertIsNotNone(
            status,
            'commands.approved must still carry its campaign clause; if it moved, the '
            'queue card\'s «held» predicate must move with it',
        )
        # The status the hand-out lets through is the status the card does not
        # call held — read from the hand-out, not restated here.
        markup = template_markup()
        self.assertRegex(
            markup,
            re.compile(r'\bdraft\.campaign\.status\s*!=\s*' + re.escape(f"'{status.group('status')}'")),
            'the card must hold exactly the campaigns the hand-out leaves out',
        )
        # And the hand-out's no-campaign arm is the card's null guard.
        self.assertIn('c.id is null', status.group(0))
        self.assertRegex(markup, re.compile(NAMES_A_CAMPAIGN))


if __name__ == '__main__':
    unittest.main()
