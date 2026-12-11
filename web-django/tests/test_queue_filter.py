"""The approval queue's first filter: `?campaign=<id>` and `?needs=me`.

`/queue/` is the only surface where a human approves outgoing text, and it is
unpaginated by design — so before this slice it could only be read whole,
mixing every campaign and mixing the drafts waiting on the operator with the
ones already approved and waiting on the agent. The page read no request
parameter at all: `/queue/`, `?campaign=1`, `?needs=me` and `?campaign=1&needs=me`
rendered byte-identical populations, so a mutant that ignores `campaign`, or
that narrows `needs=me` to the `approved` drafts, shipped green.

Four claims, and three of them have a failure mode that is worse than a wrong
row set:

  1. the narrowing itself — `?campaign=<id>` is that campaign's open drafts,
     `?needs=me` is the `waiting` ones (an `approved` draft waits on the agent,
     not on the operator), and the two intersect.
  2. ⚠️ an unparseable value is 200 and the WHOLE queue, never a 500.
     `Drafts.objects.filter(campaign_id=request.GET['campaign'])` with
     `?campaign=abc` raises `ValueError: Field 'id' expected a number but got
     'abc'.`, which Django does not convert to a 404 — under `DEBUG = False`
     that is a server error on the project's only write surface, reachable from
     a stale or hand-edited link. `views._queue_filter` guards with
     `isdecimal()` — the predicate that matches `int()`'s domain exactly, where
     `isdigit()` admits superscripts `int()` refuses;
     `JunkCampaignValueTest` is what fails (with a 500, not an
     assertion) if the guard goes or is widened back.
  3. ⚠️ a decision comes back to the FILTERED page. `views._back_to_queue`
     used to be `redirect('queue')`, which reverses to the bare path, so an
     operator working one campaign was thrown back to the whole mixed queue
     after every Approve, Skip, Edit and Return-to-waiting — which makes a
     filter nearly pointless. Pinned per route, together with the invariant
     that each write still moves exactly one draft.
  4. ⚠️ the empty state tells the truth. The page's unconditional «Nothing
     waiting. The agent will bring new items here.» is FALSE under a filter:
     the queue is not empty, this slice of it is, and sending the operator
     away from work sitting behind another chip is the defect.

Plus the chip row (the campaigns that actually have open work, derived from the
rendered rows so chips and cards describe the same population) and the page's
cost: `4` statements in every filter state. Three are what `ef0cb5f` cost
before the filter existed; the fourth is the recipients' message history,
which the card has carried since slice 11 and which runs whenever an open
draft names a person — so the fixture gives one draft a person, and
`tests/test_queue_prior_contact.py` measures the statement skipped outright
when none does. Narrowing the already-materialised list is what keeps the cost
level — narrowing in SQL needs one more statement for the chip row.

⚠️ Every content claim is asserted on EXTRACTED elements — cards matched by
their hidden draft id, chips by their `href` and label — never on page text,
`tests/test_queue_target_url_link.py`'s own rule, which
`tests/test_queue_campaign.py` follows for the same page. A campaign name
appears on the cards as well as in the chip row, so grepping could not tell the
two apart, and an id in a form action is not the same claim as a card.

⚠️ The chip hrefs are asserted to be in-app paths (`/queue/?…`) locally as
well as by the page-wide pin in `tests/test_queue_target_url_link.py`, so a
relative `?campaign=1` fails an example that names THIS feature rather than
only the shared rule.

The database is a scratch one built from `schema.sql` by `tests/_db.py` (see
its docstring for why neither test runner can host this), with the Django
tables `migrate` creates on top so the page's login gate has real users and
sessions, exactly as `tests/test_queue_transitions.py` does it. With no
reachable Postgres the rendering examples skip honestly; the source-level class
needs no database and never skips.
"""

import html
import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, run_probe

SCRATCH_DB = f'scout_django_queue_filter_test_{os.getpid()}'

OPERATOR = 'queue-filter-tests-operator'

VIEWS_PY = PROJECT_DIR / 'social' / 'views.py'
QUEUE_HTML = PROJECT_DIR / 'social' / 'templates' / 'social' / 'queue.html'

# --- the fixture -----------------------------------------------------------

# key -> (name, status). `closed` is the control for the chip row: its only
# draft is `sent`, so it has no open work and must NOT be offered as a filter.
CAMPAIGNS = {
    'partners': ('Design partners, December', 'active'),
    # Paused on purpose: a paused campaign still has open drafts, so it is
    # still a chip (the roadmap's sending policy is a separate deliverable).
    'seed': ('Fundraising seed', 'paused'),
    'closed': ('Shipped & closed', 'done'),
    # Where the write examples do their damage, so the read examples' row sets
    # stay readable. Every expectation below is derived from this table.
    'writes': ('Write-path rehearsal', 'active'),
}

# The one person an open draft is addressed to — `people.id`, name, network.
# The card's line about a recipient (`tests/test_queue_prior_contact.py`)
# costs one statement whenever ANY open draft names a person and none when
# none does; one named draft is what puts the page at `PAGE_STATEMENTS` in
# every filter state instead of one statement below it in the states that
# hide that draft.
PERSON = ('li:filter', 'Filter Person', 'linkedin')

# key -> (campaign key or None, status). The `waiting`/`approved` rows are the
# open queue the page renders; `sent` and `skipped` are the controls that must
# never appear whatever the filter.
DRAFTS = {
    'partners_waiting_one': ('partners', 'waiting'),
    'partners_waiting_two': ('partners', 'waiting'),
    'partners_approved': ('partners', 'approved'),
    'partners_skipped': ('partners', 'skipped'),
    'seed_waiting': ('seed', 'waiting'),
    # A draft written before campaigns existed: `drafts.campaign_id` is
    # nullable by the adoption decision in `schema.sql`, and three of the
    # eleven drafts in the project's own backup are open and campaign-less.
    # It is on the unfiltered page and in no campaign's slice.
    'orphan_waiting': (None, 'waiting'),
    'closed_sent': ('closed', 'sent'),
    'write_approve': ('writes', 'waiting'),
    'write_skip': ('writes', 'waiting'),
    'write_edit': ('writes', 'waiting'),
    'write_unapprove': ('writes', 'approved'),
}

# The one open draft addressed to `PERSON`: it is on the bare queue, under
# `?needs=me` and in its own campaign's slice, so a card carrying a recipient
# is rendered in most of the measured states — while the history statement
# that card needs is due in ALL of them, the empty slice included, because it
# is read for the open queue and not for the filter.
PERSON_DRAFTS = ('partners_waiting_two',)

OPEN_STATUSES = ('waiting', 'approved')

NEW_BODY = 'text rewritten by the operator from a filtered page'
SKIP_REASON = 'not now — wrong campaign'

# What one render of `/queue/` costs, in every filter state: the session, the
# user, the open drafts with their campaigns and people, and the recipients'
# message history. Pinned as a number and not only as "the same in every
# state", so a fifth statement cannot arrive unnoticed behind an equal count.
PAGE_STATEMENTS = 4

# Every column a write can touch, so "exactly one draft moved" is a claim about
# the rows rather than about a redirect.
DRAFT_COLUMNS = 'id, network, kind, status, body, approved_at, sent_at, skip_reason'

# How many drafts the volume example adds: enough that a per-row query would be
# unmissable, the same shape as `BULK_DRAFTS` in `tests/test_queue_campaign.py`.
BULK_DRAFTS = 40
BULK_PREFIX = 'filter-bulk'

# --- page extraction -------------------------------------------------------

CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
FORM_ACTION = re.compile(r'<form method="post" action="([^"]*)"')
# The filter row is its own `nav`, so the page's six tabs (pinned by
# `tests/test_front_door.py`, which reads the bare `<nav>`) stay out of it.
FILTER_ROW = re.compile(r'<nav class="filters".*?</nav>', re.S)
CHIP_LINK = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
CHIP_CURRENT = re.compile(r'<span class="on"[^>]*>(.*?)</span>', re.S)
EMPTY_BLOCK = re.compile(r'<div class="empty">(.*?)</div>', re.S)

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

HTTP_PRELUDE = f"""
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username={OPERATOR!r}))
    return client


def queue_url():
    return reverse('queue') + os.environ.get('PROBE_QUERY', '')
"""

RENDER_QUEUE = HTTP_PRELUDE + """
response = operator_client().get(queue_url())
print(json.dumps({
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
}))
"""

# One warm-up request, then the measured one: the session and user lookups are
# the same in both, so what is left to vary is the filter and the volume. The
# shape is `QUERY_COUNT` in `tests/test_queue_campaign.py`.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = queue_url()
client.get(url)
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'sql': [query['sql'] for query in captured.captured_queries],
    'cards': body.count('<article class="card'),
}))
"""

POST_WRITE = HTTP_PRELUDE + """
payload = {'id': os.environ['PROBE_ID']}
for name in ('body', 'reason'):
    key = 'PROBE_' + name.upper()
    if key in os.environ:
        payload[name] = os.environ[key]

route = reverse(os.environ['PROBE_ROUTE']) + os.environ.get('PROBE_QUERY', '')
response = operator_client().post(route, payload)
print(json.dumps({
    'status': response.status_code,
    'location': response.headers.get('Location'),
}))
"""

# Module-level so the scratch database, its schema and `migrate` are paid for
# once; None when no Postgres answered, which the rendering examples skip on.
database = None
campaign_ids = {}
draft_ids = {}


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
    database.sql('insert into people (id, name, network) values (%s, %s, %s)', PERSON)
    for key, (name, status) in CAMPAIGNS.items():
        campaign_ids[key] = database.sql(
            'insert into campaigns (name, status) values (%s, %s) returning id',
            (name, status),
        )[0]['id']
    for key, (campaign_key, status) in DRAFTS.items():
        draft_ids[key] = database.sql(
            """insert into drafts (network, kind, status, body, campaign_id, approved_at,
                                  target_person)
               values ('linkedin', 'comment', %s, %s, %s,
                       case when %s = 'approved' then now() else null end, %s)
               returning id""",
            (
                status,
                f'draft for the filter check: {key}',
                campaign_ids.get(campaign_key),
                status,
                PERSON[0] if key in PERSON_DRAFTS else None,
            ),
        )[0]['id']


def _ids_for(keys):
    return sorted(draft_ids[key] for key in keys)


def _open_keys(campaign_key=None, waiting_only=False):
    """The fixture's own answer to a filter, derived from `DRAFTS`."""
    return [
        key
        for key, (campaign, status) in DRAFTS.items()
        if status in OPEN_STATUSES
        and (campaign_key is None or campaign == campaign_key)
        and (not waiting_only or status == 'waiting')
    ]


def _add_bulk_rows(volume):
    """`volume` more `waiting` drafts, each naming a campaign of its own.

    Distinct campaigns for the reason `_add_bulk_rows` in
    `tests/test_queue_campaign.py` records: Django caches a related object per
    instance rather than per id, and a NULL campaign costs no per-row query at
    all, so seeding the measured page with those would let the example pass
    over a live N+1.
    """
    database.sql(
        """insert into campaigns (name, purpose)
           select %s || ': campaign ' || g, 'bulk purpose ' || g
           from generate_series(1, %s) g""",
        (BULK_PREFIX, volume),
    )
    database.sql(
        """insert into drafts (network, kind, status, body, campaign_id)
           select 'linkedin', 'comment', 'waiting', %s || ': draft ' || g,
                  (select id from campaigns where name = %s || ': campaign ' || g)
           from generate_series(1, %s) g""",
        (BULK_PREFIX, BULK_PREFIX, volume),
    )


def _remove_bulk_rows():
    # The drafts go first: `campaign_id` carries no `ON DELETE`, so the
    # database refuses to delete a campaign a draft still points at.
    database.sql('delete from drafts where body like %s', (f'{BULK_PREFIX}: %',))
    database.sql('delete from campaigns where name like %s', (f'{BULK_PREFIX}: %',))


class QueueFilterTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, render per query."""

    _pages = {}

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def page(self, query=''):
        """`/queue/<query>`'s markup, rendered once per distinct query."""
        if query not in QueueFilterTestCase._pages:
            rendered = self.probe(RENDER_QUEUE, PROBE_QUERY=query)
            self.assertEqual(rendered['status'], 200, f'/queue/{query} must answer 200')
            QueueFilterTestCase._pages[query] = rendered['html']
        return QueueFilterTestCase._pages[query]

    def card_ids(self, query=''):
        """The draft ids the page actually rendered a card for, sorted.

        Read off each card's hidden id input, so a card is tied to the row it
        was built from by identity rather than by any text on it.
        """
        found = []
        for markup in CARD.findall(self.page(query)):
            ids = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(
                len(ids), 1, f'a card must carry exactly one draft id: {markup!r}'
            )
            found.append(int(ids.pop()))
        self.assertEqual(len(found), len(set(found)), 'no draft may render twice')
        return sorted(found)

    def chips(self, query=''):
        """`(links, current)` of the filter row: `[(href, label)]` and the
        labels rendered as text rather than as a link."""
        rows = FILTER_ROW.findall(self.page(query))
        self.assertEqual(len(rows), 1, 'the page must render exactly one filter row')
        links = [
            (html.unescape(href), html.unescape(label).strip())
            for href, label in CHIP_LINK.findall(rows[0])
        ]
        current = [html.unescape(label).strip() for label in CHIP_CURRENT.findall(rows[0])]
        return links, current

    def chip_labels(self, query=''):
        """Every label the filter row offers, link or current, in page order."""
        rows = FILTER_ROW.findall(self.page(query))
        self.assertEqual(len(rows), 1, 'the page must render exactly one filter row')
        labels = re.findall(r'<(?:a|span)[^>]*>(.*?)</(?:a|span)>', rows[0], re.S)
        return [html.unescape(label).strip() for label in labels]

    def row(self, draft_id):
        return database.sql(
            f'select {DRAFT_COLUMNS} from drafts where id = %s', (draft_id,)
        )[0]


class QueueNarrowingTest(QueueFilterTestCase):
    """What each filter state renders, matched by draft id."""

    def test_the_unfiltered_page_renders_every_open_draft(self):
        # Positive control for every narrowing claim below: against a page the
        # extractor cannot read, an "absent" assertion would pass vacuously.
        self.assertEqual(
            self.card_ids(),
            _ids_for(_open_keys()),
            'the bare queue must still render every waiting and approved draft',
        )

    def test_a_campaign_filter_renders_that_campaign_s_open_drafts_only(self):
        query = f'?campaign={campaign_ids["partners"]}'
        self.assertEqual(
            self.card_ids(query),
            _ids_for(_open_keys('partners')),
            'the campaign slice must be exactly that campaign\'s open drafts',
        )
        # Named absences, so a filter that merely reordered would still fail.
        for key in ('seed_waiting', 'orphan_waiting', 'partners_skipped', 'closed_sent'):
            with self.subTest(absent=key):
                self.assertNotIn(draft_ids[key], self.card_ids(query))

    def test_a_sibling_campaign_filter_renders_its_own_slice(self):
        # Two campaigns asserted separately: a mutant that pinned the filter to
        # one id would pass the example above.
        self.assertEqual(
            self.card_ids(f'?campaign={campaign_ids["seed"]}'),
            _ids_for(_open_keys('seed')),
        )

    def test_needs_me_renders_the_drafts_waiting_on_the_operator(self):
        cards = self.card_ids('?needs=me')
        self.assertEqual(
            cards,
            _ids_for(_open_keys(waiting_only=True)),
            '«needs you» must be the waiting drafts across every campaign',
        )
        # The claim with teeth: an approved draft waits on the agent to send
        # it, so it is NOT what needs a human next.
        for key in ('partners_approved', 'write_unapprove'):
            with self.subTest(absent=key):
                self.assertNotIn(draft_ids[key], cards)

    def test_the_two_filters_intersect(self):
        query = f'?campaign={campaign_ids["partners"]}&needs=me'
        self.assertEqual(
            self.card_ids(query),
            _ids_for(_open_keys('partners', waiting_only=True)),
            'both filters together must narrow to the intersection',
        )
        self.assertNotIn(
            draft_ids['partners_approved'],
            self.card_ids(query),
            'the approved draft of the filtered campaign must be out',
        )
        self.assertNotIn(
            draft_ids['seed_waiting'],
            self.card_ids(query),
            'and a waiting draft of another campaign too',
        )

    def test_each_filter_state_renders_a_different_population(self):
        # The behavioural proof of the gap this slice closes: before it, all
        # four of these were byte-identical.
        populations = [
            self.card_ids(query)
            for query in (
                '',
                f'?campaign={campaign_ids["partners"]}',
                '?needs=me',
                f'?campaign={campaign_ids["partners"]}&needs=me',
            )
        ]
        self.assertEqual(
            len(set(tuple(cards) for cards in populations)),
            len(populations),
            f'every filter state must render its own set of cards: {populations}',
        )

    def test_the_header_names_the_active_filter_beside_the_page_s_counts(self):
        # The counts describe the page, so under a filter they are a slice's
        # counts: a «1 waiting» that looked like the whole queue would be the
        # one way this feature could mislead the operator it was built for.
        filtered = self.page(f'?campaign={campaign_ids["seed"]}')
        self.assertIn(CAMPAIGNS['seed'][0], filtered.split('</header>')[0])
        self.assertNotIn(
            'showing',
            self.page().split('</header>')[0],
            'the unfiltered page must claim no filter',
        )


class JunkCampaignValueTest(QueueFilterTestCase):
    """⚠️ An unparseable `campaign` is 200 and the whole queue, never a 500.

    Drop the guard in `views._queue_filter` and every example here fails with
    a server error rather than with an assertion. Weaken it from `isdecimal()`
    to `isdigit()` and only the superscript examples fail — `²` is a Unicode
    digit, so an `isdigit()` guard admits it and `int('²')` then raises.
    """

    # query -> what the page must render: the two values the proposal measured
    # as `ValueError`, the empty one a cleared form field submits, two more
    # shapes `int()` would accept or reject differently, the superscripts that
    # pass `isdigit()` and crash `int()`, and an unrecognised `needs`. The last
    # two pin that an ignored half does not take the recognised half with it,
    # and that an unknown parameter narrows nothing.
    JUNK = {
        '?campaign=abc': (None, False),
        "?campaign=1' or 1=1": (None, False),
        '?campaign=': (None, False),
        '?campaign=3.5': (None, False),
        '?campaign=-1': (None, False),
        '?campaign=\N{SUPERSCRIPT TWO}': (None, False),
        '?campaign=\N{SUPERSCRIPT ONE}&needs=me': (None, True),
        '?needs=mine': (None, False),
        '?unknown=1': (None, False),
        '?campaign=abc&needs=me&unknown=1': (None, True),
    }

    def test_an_unparseable_campaign_answers_200_with_the_unnarrowed_page(self):
        for query, (campaign_key, waiting_only) in self.JUNK.items():
            with self.subTest(query=query):
                self.assertEqual(
                    self.card_ids(query),
                    _ids_for(_open_keys(campaign_key, waiting_only)),
                    f'/queue/{query} must narrow nothing rather than 500 or 404',
                )

    def test_an_unparseable_campaign_reaches_no_link_and_no_form_action(self):
        # The canonical query is minted from the PARSED values, so junk cannot
        # be echoed back into markup — where it would become the next request.
        page = self.page('?campaign=abc')
        self.assertNotIn('campaign=abc', page)
        for href, _label in self.chips('?campaign=abc')[0]:
            self.assertNotIn('abc', href)


class FilteredEmptyStateTest(QueueFilterTestCase):
    """A filter that matches nothing says the FILTER is empty."""

    def setUp(self):
        super().setUp()
        self.query = f'?campaign={campaign_ids["closed"]}'

    def test_a_campaign_with_no_open_draft_answers_200_with_no_cards(self):
        self.assertEqual(
            self.card_ids(self.query),
            [],
            'a campaign whose only draft is sent has no open work to show',
        )

    def test_the_empty_message_is_about_the_filter_and_offers_the_way_back(self):
        blocks = EMPTY_BLOCK.findall(self.page(self.query))
        self.assertEqual(len(blocks), 1, 'the page must render one empty block')
        message = blocks[0]
        self.assertIn('filter', message, 'the message must say the FILTER is empty')
        self.assertNotIn(
            'The agent will bring new items here',
            message,
            'the queue is not empty — only this slice of it is',
        )
        self.assertIn(
            '/queue/', CHIP_LINK.findall(message)[0][0], 'and carry the way back'
        )


class FilterChipRowTest(QueueFilterTestCase):
    """The chip row lists the campaigns that actually have open work."""

    def expected_labels(self):
        with_open_work = [
            key
            for key in CAMPAIGNS
            if any(
                campaign == key and status in OPEN_STATUSES
                for campaign, status in DRAFTS.values()
            )
        ]
        return (
            ['All campaigns']
            + [CAMPAIGNS[key][0] for key in with_open_work]
            + ['Needs you']
        )

    def test_the_row_offers_all_campaigns_each_campaign_with_open_work_and_needs_you(self):
        self.assertEqual(
            self.chip_labels(),
            self.expected_labels(),
            'the filter row must name exactly these controls, in this order',
        )

    def test_a_campaign_whose_only_draft_is_sent_is_not_offered(self):
        # The teeth of deriving the chips from the open rows rather than from a
        # `Campaigns` query: `closed` exists, and filtering by it is legal, but
        # it has nothing to decide.
        self.assertNotIn(CAMPAIGNS['closed'][0], self.chip_labels())
        self.assertNotIn(
            f'campaign={campaign_ids["closed"]}',
            self.page(),
            'and no chip may link to it',
        )

    def test_the_row_is_unchanged_while_a_filter_is_active(self):
        # Derived from the rows BEFORE narrowing, so an operator who filtered
        # to one campaign can still switch to another from inside it.
        for query in (
            f'?campaign={campaign_ids["seed"]}',
            '?needs=me',
            f'?campaign={campaign_ids["partners"]}&needs=me',
            f'?campaign={campaign_ids["closed"]}',
        ):
            with self.subTest(query=query):
                self.assertEqual(self.chip_labels(query), self.expected_labels())

    def test_the_active_campaign_is_shown_as_text_and_the_others_as_links(self):
        query = f'?campaign={campaign_ids["seed"]}'
        links, current = self.chips(query)
        self.assertEqual(
            current,
            [CAMPAIGNS['seed'][0]],
            'exactly the filtered campaign must be the current chip',
        )
        self.assertIn(
            'All campaigns',
            [label for _href, label in links],
            'and «All campaigns» must stay the link that releases it',
        )

    def test_nothing_is_marked_current_but_all_campaigns_on_the_bare_queue(self):
        self.assertEqual(self.chips()[1], ['All campaigns'])

    def test_every_chip_href_is_an_in_app_path_carrying_the_canonical_query(self):
        # ⚠️ The page-wide pin in `tests/test_queue_target_url_link.py` already
        # refuses a relative `?campaign=1`; asserted here too so the failure
        # names this feature. The canonical set is the four strings
        # `views._queue_query` can mint.
        partners, seed = campaign_ids['partners'], campaign_ids['seed']
        canonical = {
            '/queue/',
            '/queue/?needs=me',
            f'/queue/?campaign={partners}',
            f'/queue/?campaign={seed}',
            f'/queue/?campaign={partners}&needs=me',
            f'/queue/?campaign={seed}&needs=me',
            f'/queue/?campaign={campaign_ids["writes"]}',
            f'/queue/?campaign={campaign_ids["writes"]}&needs=me',
        }
        for query in ('', '?needs=me', f'?campaign={seed}'):
            for href, label in self.chips(query)[0]:
                with self.subTest(query=query, chip=label):
                    self.assertTrue(
                        href.startswith('/queue/'),
                        f'{href!r} is not an in-app queue path',
                    )
                    self.assertIn(href, canonical, f'{href!r} is not a canonical query')

    def test_the_needs_you_chip_composes_with_the_campaign_and_releases_itself(self):
        seed = campaign_ids['seed']
        links, _current = self.chips(f'?campaign={seed}')
        offered = dict((label, href) for href, label in links)
        self.assertEqual(
            offered['Needs you'],
            f'/queue/?campaign={seed}&needs=me',
            'engaging «needs you» must keep the campaign',
        )
        engaged = dict(
            (label, href) for href, label in self.chips(f'?campaign={seed}&needs=me')[0]
        )
        self.assertEqual(
            engaged['Needs you'],
            f'/queue/?campaign={seed}',
            'and the engaged chip must be the link that releases it',
        )
        self.assertEqual(
            engaged['All campaigns'],
            '/queue/?needs=me',
            '«All campaigns» drops the campaign and keeps «needs you»',
        )


class FilterSurvivesADecisionTest(QueueFilterTestCase):
    """⚠️ Approve / Skip / Edit / Return-to-waiting come back FILTERED.

    `views._back_to_queue` used to `redirect('queue')`, which reverses to the
    bare path: an operator working one campaign was thrown back to the whole
    mixed queue after every decision. Each example also asserts the write still
    moved exactly that one draft — the invariant
    `tests/test_queue_transitions.py` owns, re-checked here because the route's
    URL now carries a query string.
    """

    # route -> (fixture key, the payload extras, the status the row must reach)
    WRITES = {
        'queue_approve': ('write_approve', {}, 'approved'),
        'queue_skip': ('write_skip', {'PROBE_REASON': SKIP_REASON}, 'skipped'),
        'queue_edit': ('write_edit', {'PROBE_BODY': NEW_BODY}, 'waiting'),
        'queue_unapprove': ('write_unapprove', {}, 'waiting'),
    }

    def restore(self, key, before):
        database.sql(
            """update drafts
                  set status = %s, body = %s, approved_at = %s, skip_reason = %s
                where id = %s""",
            (
                before['status'],
                before['body'],
                before['approved_at'],
                before['skip_reason'],
                before['id'],
            ),
        )

    def test_every_write_route_redirects_to_the_page_it_was_posted_from(self):
        query = f'?campaign={campaign_ids["writes"]}&needs=me'
        for route, (key, extras, _reached) in self.WRITES.items():
            with self.subTest(route=route):
                before = self.row(draft_ids[key])
                try:
                    result = self.probe(
                        POST_WRITE,
                        PROBE_ROUTE=route,
                        PROBE_ID=str(draft_ids[key]),
                        PROBE_QUERY=query,
                        **extras,
                    )
                finally:
                    self.restore(key, before)
                self.assertEqual(result['status'], 302)
                self.assertEqual(
                    result['location'],
                    f'/queue/{query}',
                    f'{route} must come back to the filtered queue',
                )

    def test_a_write_from_a_filtered_page_still_moves_exactly_that_draft(self):
        query = f'?campaign={campaign_ids["writes"]}'
        for route, (key, extras, reached) in self.WRITES.items():
            with self.subTest(route=route):
                before = self.row(draft_ids[key])
                siblings = {
                    other: self.row(draft_ids[other])
                    for other in self.WRITES_SIBLINGS
                    if other != key
                }
                try:
                    self.probe(
                        POST_WRITE,
                        PROBE_ROUTE=route,
                        PROBE_ID=str(draft_ids[key]),
                        PROBE_QUERY=query,
                        **extras,
                    )
                    after = self.row(draft_ids[key])
                    self.assertEqual(
                        after['status'], reached, f'{route} must move the targeted draft'
                    )
                    for other, row in siblings.items():
                        self.assertEqual(
                            self.row(draft_ids[other]),
                            row,
                            f'{route} must leave {other} untouched',
                        )
                finally:
                    self.restore(key, before)

    # Every open draft the write examples could sweep along, the positive
    # control a mass-update mutant fails on.
    WRITES_SIBLINGS = (
        'write_approve',
        'write_skip',
        'write_edit',
        'write_unapprove',
        'partners_waiting_one',
        'partners_approved',
        'seed_waiting',
        'orphan_waiting',
    )

    def test_an_unfiltered_write_still_redirects_to_the_bare_queue(self):
        # The shape `tests/test_queue_transitions.py` pins: with no filter
        # engaged the canonical query is empty, so the redirect is unchanged
        # from `ef0cb5f` — no stray `?`.
        key = 'write_approve'
        before = self.row(draft_ids[key])
        try:
            result = self.probe(
                POST_WRITE, PROBE_ROUTE='queue_approve', PROBE_ID=str(draft_ids[key])
            )
        finally:
            self.restore(key, before)
        self.assertEqual(result['location'], '/queue/')

    def test_the_four_form_actions_carry_the_narrowing(self):
        # The other half of the round trip: the redirect can only return to a
        # filtered page if the form posted to one.
        query = f'?campaign={campaign_ids["partners"]}&needs=me'
        actions = {
            html.unescape(action) for action in FORM_ACTION.findall(self.page(query))
        }
        self.assertTrue(actions, 'the filtered page must render at least one form')
        for action in actions:
            with self.subTest(action=action):
                self.assertTrue(
                    action.endswith(query),
                    f'{action!r} drops the filter the page was read with',
                )
        for action in FORM_ACTION.findall(self.page()):
            with self.subTest(action=action):
                self.assertFalse(
                    action.endswith('?'), 'an unfiltered action must carry no stray ?'
                )


class QueueFilterQueryCountTest(QueueFilterTestCase):
    """The filter costs nothing: `PAGE_STATEMENTS` (4) statements in every state.

    Three of them are what the page cost at `ef0cb5f`; the fourth is the
    recipients' message history (slice 11), which depends on the open queue
    and not on the filter. Narrowing the already-materialised list is what
    keeps the cost level. Narrowing in SQL is correct too and costs one
    statement more, because the chip row then needs its own `Campaigns` read;
    this example is what notices the difference.
    """

    def states(self):
        """Every filter state the page can be in, including the junk one."""
        partners = campaign_ids['partners']
        return (
            '',
            '?needs=me',
            '?campaign=abc',
            f'?campaign={partners}',
            f'?campaign={partners}&needs=me',
            f'?campaign={campaign_ids["closed"]}',
        )

    def test_every_filter_state_costs_the_same_queries(self):
        measured = {}
        for query in self.states():
            measured[query] = self.probe(QUERY_COUNT, PROBE_QUERY=query)
            self.assertEqual(measured[query]['status'], 200)
        counts = {query: result['queries'] for query, result in measured.items()}
        self.assertEqual(
            len(set(counts.values())),
            1,
            f'the filter changed what the page costs: {counts}',
        )
        self.assertEqual(set(counts.values()), {PAGE_STATEMENTS}, 'and this is what it costs')
        # Positive control on the number: the fourth statement is the history,
        # and it was really read — for the one person the fixture's open
        # drafts name.
        history = [sql for sql in measured['']['sql'] if 'FROM "interactions"' in sql]
        self.assertEqual(len(history), 1, f'the history must be read once: {history}')
        self.assertIn(f"'{PERSON[0]}'", history[0])
        # Positive control: the states really do render different pages, so an
        # equal cost is a statement about the page and not about a filter that
        # did nothing.
        self.assertEqual(
            measured[f'?campaign={campaign_ids["closed"]}']['cards'],
            0,
            'the empty-slice state must render no card',
        )
        self.assertGreater(measured['']['cards'], measured['?needs=me']['cards'])

    def test_a_filtered_page_does_not_grow_a_query_as_the_queue_grows(self):
        query = f'?campaign={campaign_ids["partners"]}'
        before = self.probe(QUERY_COUNT, PROBE_QUERY=query)
        unfiltered_before = self.probe(QUERY_COUNT)
        _add_bulk_rows(BULK_DRAFTS)
        try:
            after = self.probe(QUERY_COUNT, PROBE_QUERY=query)
            unfiltered_after = self.probe(QUERY_COUNT)
        finally:
            _remove_bulk_rows()

        # The filtered page renders the same cards — the bulk rows name other
        # campaigns — while the queue behind it grew, which is the whole point
        # of the chip row being derived from every open row.
        self.assertEqual(after['cards'], before['cards'])
        self.assertEqual(
            unfiltered_after['cards'],
            unfiltered_before['cards'] + BULK_DRAFTS,
            'the queue must really have grown',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            'the filtered page grew a query per draft: '
            f'{before["queries"]} → {after["queries"]}\n' + '\n'.join(after['sql']),
        )
        self.assertEqual(
            unfiltered_after['queries'],
            unfiltered_before['queries'],
            'and so did the unfiltered one',
        )

    def test_the_page_reads_drafts_once_whatever_the_filter(self):
        # Names the mechanism, so a page that happened to cost the same by
        # reading `campaigns` separately could not be mistaken for this one.
        # The open-draft read is selected on its own `FROM`: since slice 11 a
        # second statement on this page JOINS `drafts` (the card's history
        # statement, finding each message's campaign), and "mentions drafts"
        # would count that join as a second read.
        for query in ('', f'?campaign={campaign_ids["partners"]}', '?needs=me'):
            with self.subTest(query=query):
                measured = self.probe(QUERY_COUNT, PROBE_QUERY=query)
                drafts_queries = [sql for sql in measured['sql'] if 'FROM "drafts"' in sql]
                self.assertEqual(
                    len(drafts_queries), 1, f'the page must read drafts once: {drafts_queries}'
                )
                self.assertNotIn(
                    'FROM "campaigns"',
                    ' '.join(measured['sql']),
                    'the chip row must come from the rows already loaded',
                )


class FilterSourceRulesTest(unittest.TestCase):
    """The two lines a database-less run must still defend. No database.

    The measured examples above are the ones with teeth, but they skip without
    a local Postgres — the precedent of `SingleSourcedRuleTest` in
    `tests/test_queue_target_url_link.py` and `ViewLoadsTheCampaignTest` in
    `tests/test_queue_campaign.py`.
    """

    def test_the_campaign_parameter_is_checked_before_it_is_parsed(self):
        # ⚠️ The guard against the 500, matched on the CALL: the check must
        # decide, because `int()` inside a `try` around the ORM lookup is the
        # shape that crashed. And it must be `isdecimal()`, not `isdigit()`:
        # `isdigit()` admits any Unicode digit while `int()` takes decimal
        # digits only, so `?campaign=²` cleared that guard and raised
        # `ValueError: invalid literal for int() with base 10: '²'` — the same
        # 500, through a narrower hole. `JunkCampaignValueTest` measures it.
        self.assertRegex(
            VIEWS_PY.read_text(encoding='utf-8'),
            r"isdecimal\(\)\s*else\s*None",
            'an unparseable campaign must never reach a lookup',
        )

    def test_the_template_mints_filter_hrefs_as_in_app_paths(self):
        template = QUEUE_HTML.read_text(encoding='utf-8')
        self.assertIn('{{ chip.href }}', template, 'the chips must use the view\'s hrefs')
        self.assertNotIn(
            'href="?',
            template,
            'a relative `?query` href fails the page-wide pin in '
            'tests/test_queue_target_url_link.py',
        )

    def test_every_write_form_carries_the_canonical_query(self):
        template = QUEUE_HTML.read_text(encoding='utf-8')
        for route in ('queue_approve', 'queue_skip', 'queue_edit', 'queue_unapprove'):
            with self.subTest(route=route):
                self.assertIn(
                    "{%% url '%s' %%}{{ queue_query }}" % route,
                    template,
                    f'{route} must post to the page the operator is reading',
                )


if __name__ == '__main__':
    unittest.main()
