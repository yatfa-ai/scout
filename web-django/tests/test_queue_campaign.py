"""The queue card says which campaign — and the page still costs one query.

`/queue/` is the only surface where a human approves outgoing text: the drafts
admin is view-only by design (`DraftsAdmin.has_add_permission` and its two
siblings return `False`, see `tests/test_drafts_admin_view_only.py`) and
knowledge scout-3 decision 4 gives the approval queue its own custom UI. So the
card is where "which campaign is this?" has to be answerable, and the campaign
is the first related row the card renders at all.

That makes this slice two claims rather than one, and the second is the
expensive half:

  1. the campaign is on the card when the draft names one, and NO element is
     rendered when it does not. `drafts.campaign_id` is nullable by the
     adoption decision in `schema.sql`, so the guard in `queue.html` is what
     keeps an empty tag off every pre-campaign draft's card.
  2. the page does not grow a query per draft. `Campaigns.__str__` reads a row
     the draft only points at, so an unguarded `{{ draft.campaign }}` costs one
     query per card that names a campaign; `queue_page` loads the related row
     with `select_related('campaign')` instead. The page is UNPAGINATED — it
     renders every `waiting` and `approved` draft — so the cost is the whole
     open queue rather than a page of it. Measured by `QueueQueryCountTest`
     below, on 54 open drafts naming 53 distinct campaigns: 3 statements with
     the join and 56 without it. (The proposal measured the same shape against
     a live cluster of 62 open drafts: 4 statements against 65.)

⚠️ This module exists because the project's N+1 guard could not reach here.
`NoQueryPerRowTest.MODELS` in `tests/test_admin_read_surface.py` is a list of
admin changelist model names, and the queue is not an admin, so it sits
structurally outside that example — and the suite's only other query
measurements are over ORM calls rather than this page: the four queue
transitions in `tests/test_queue_transitions.py` and two model inserts in
`tests/test_admin_timestamp_defaults.py`. Before this file, nothing anywhere
pinned what `/queue/` costs. `QueueQueryCountTest` is the teeth: revert the
`select_related` and it fails.

⚠️ Every content claim is asserted on EXTRACTED elements, never on page text —
`tests/test_queue_target_url_link.py`'s own rule. A campaign name appears in no
other part of the card, but grepping would also pass against a name that
reached an attribute, a comment or a hidden input rather than the `.meta` row
the approver reads, and it could not tell an empty `<span class="tag"></span>`
from no element at all. So the examples go through `tags_in_meta_of()`, which
cuts the page into one card per draft and pulls the `.tag` texts out of its
meta row, and the whole tag list is compared: an element that should not be
there fails as loudly as a missing one.

The bulk drafts of the query-count example each name a DISTINCT campaign, for
the reason `_add_bulk_rows` already records in
`tests/test_admin_read_surface.py`: Django caches a related object per
instance, not per id, so same-campaign rows would still cost a query each —
but a row with a NULL `campaign_id` costs nothing, and seeding the measured
page with those would make the example pass over a live N+1.

The database is a scratch one built from `schema.sql` by `tests/_db.py` (see its
docstring for why neither test runner can host this), with the Django tables
`migrate` creates on top so the page's login gate has real users and sessions,
exactly as `tests/test_queue_transitions.py` does it. With no reachable Postgres
the rendering examples skip honestly; `ViewLoadsTheCampaignTest` reads the
view's source and never skips.
"""

import html
import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, run_probe

SCRATCH_DB = f'scout_django_queue_campaign_test_{os.getpid()}'

OPERATOR = 'queue-campaign-tests-operator'

# --- the fixture -----------------------------------------------------------

# key -> (campaign name, campaign status, the campaign tag the card must carry
# or None for "no campaign element at all").
#
# `Campaigns.__str__` is `f'{self.name} [{self.status}]'`, and the status half
# is kept deliberately: the approver seeing «paused» before they press Approve
# is the point of showing the campaign at all.
CAMPAIGNS = {
    'active': ('Design partners, December', 'active', 'Design partners, December [active]'),
    'paused': ('Fundraising seed', 'paused', 'Fundraising seed [paused]'),
    # A name that is markup. The card is a render surface, so the claim is that
    # the template escapes it rather than letting it become an element.
    'markup': ('<b>Spring</b> & co', 'active', '<b>Spring</b> & co [active]'),
    # The shape the guard exists for: a draft written before campaigns existed.
    'none': (None, None, None),
}

# The two labels every card already carried, in the order `queue.html` renders
# them: `LinkedIn` from the `channels` seed row (the card shows
# `get_network_display`, which reads the table), `comment` from
# DRAFT_KIND_CHOICES.
# Written out so the campaign tag is pinned in POSITION as well as in content —
# an extractor that found the tags of the wrong card would have to match these
# too.
BASE_TAGS = ['LinkedIn', 'comment']

# How many drafts the volume example adds. The queue is unpaginated, so any
# volume above the fixture's four rows is measured; this many makes a per-row
# query unmissable — without the join the measured page costs 56 statements
# instead of 3.
BULK_DRAFTS = 50
# `drafts.id` and `campaigns.id` are both `bigserial`, so the bulk rows cannot
# carry a prefixed id: they are keyed by `body` and by `name` instead.
BULK_PREFIX = 'bulk'

# --- page extraction -------------------------------------------------------

# One `<article class="card">` per draft; `.meta` is the row the two labels and
# the campaign sit in, and the hidden id input is how a card is tied to its
# draft.
CARD = re.compile(r'<article class="card.*?</article>', re.S)
META = re.compile(r'<div class="meta">(.*?)</div>', re.S)
TAG_SPAN = re.compile(r'<span class="tag">(.*?)</span>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')

VIEWS_PY = PROJECT_DIR / 'social' / 'views.py'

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

# One warm-up request, then the measured one: the session and user lookups are
# the same in both volumes, so what is left to vary is the number of cards.
# The shape is `QUERY_COUNT` in `tests/test_admin_read_surface.py`, which
# measures the admin's changelists the same way.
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
}}))
"""

# Module-level so the scratch database, its schema and `migrate` are paid for
# once; None when no Postgres answered, which the rendering examples skip on.
database = None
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
    """One `waiting` draft per campaign shape, each with a unique body."""
    for key, (name, status, _expected) in CAMPAIGNS.items():
        campaign_id = None
        if name is not None:
            campaign_id = database.sql(
                'insert into campaigns (name, status) values (%s, %s) returning id',
                (name, status),
            )[0]['id']
        row = database.sql(
            """insert into drafts (network, kind, status, body, campaign_id)
               values ('linkedin', 'comment', 'waiting', %s, %s)
               returning id""",
            (_body_for(key), campaign_id),
        )[0]
        ids[key] = row['id']


def _body_for(key):
    """A unique body per card. Cards are matched by id, not by body; this is
    here so a failure message says which shape it was looking at."""
    return f'draft for campaign check: {key}'


def _add_bulk_rows(volume):
    """`volume` more `waiting` drafts, each naming a campaign of its own.

    ⚠️ Every bulk draft POPULATES `campaign_id`, and no two name the same
    campaign. A draft with a NULL campaign renders no campaign and costs no
    per-row query, so seeding the measured page with those would let the
    example pass over a live N+1 — the reason `_add_bulk_rows` in
    `tests/test_admin_read_surface.py` gives for the same choice. Distinct
    campaigns because Django caches a related object per instance rather than
    per id: same-campaign rows would cost a query each anyway, and distinct
    ones keep the measurement honest if that ever changes.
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


def _count(table, column, pattern):
    return database.sql(
        f'select count(*) as n from {table} where {column} like %s', (pattern,)
    )[0]['n']


class QueueCampaignTestCase(unittest.TestCase):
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
        if QueueCampaignTestCase._page is None:
            rendered = self.probe(RENDER_QUEUE)
            self.assertEqual(rendered['status'], 200)
            QueueCampaignTestCase._page = rendered['html']
        return QueueCampaignTestCase._page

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
            'every seeded waiting draft must render a card the extractor can find',
        )
        return cards

    def meta_of(self, key):
        """The card's `.meta` row — where the campaign sits — as markup."""
        found = META.findall(self.cards()[key])
        self.assertEqual(len(found), 1, f'the {key} card must carry one meta row')
        return found[0]

    def tags_in_meta_of(self, key):
        """Every `.tag` text in that card's meta row, unescaped and in order."""
        return [html.unescape(text) for text in TAG_SPAN.findall(self.meta_of(key))]


class QueueCampaignCardTest(QueueCampaignTestCase):
    """What the card shows for a draft that names a campaign, and for one that
    does not."""

    def test_the_extractor_reads_the_tags_of_the_card_it_was_asked_for(self):
        # Positive control for every claim below: against a page the extractor
        # cannot read, or cards it mixes up, the absence claim would pass
        # vacuously and the presence claims would pass by accident.
        self.assertEqual(
            self.tags_in_meta_of('active'),
            BASE_TAGS + [CAMPAIGNS['active'][2]],
            'the card for a draft in an active campaign must carry exactly its own tags',
        )
        for key, draft_id in ids.items():
            with self.subTest(shape=key):
                self.assertIn(f'name="id" value="{draft_id}"', self.cards()[key])

    def test_the_campaign_is_on_the_card_of_every_draft_that_names_one(self):
        for key, (name, _status, expected) in CAMPAIGNS.items():
            if expected is None:
                continue
            with self.subTest(shape=key, campaign=name):
                self.assertIn(
                    expected,
                    self.tags_in_meta_of(key),
                    f'{key}: the card must name the campaign «{expected}»',
                )

    def test_a_paused_campaign_says_so_on_the_card(self):
        # The status half of `Campaigns.__str__` is the reason this is worth
        # showing at all: the approver reads «paused» before pressing Approve.
        self.assertIn(
            'Fundraising seed [paused]',
            self.tags_in_meta_of('paused'),
            'a paused campaign must be visible as paused, not just as a name',
        )

    def test_a_draft_with_no_campaign_renders_no_campaign_element(self):
        # Asserted as the WHOLE tag list, not as "the name is absent": the
        # unguarded template renders an empty `<span class="tag"></span>` on
        # this card, which no "not in" check over names would catch.
        self.assertEqual(
            self.tags_in_meta_of('none'),
            BASE_TAGS,
            'a draft that names no campaign must render the two labels and nothing more',
        )
        self.assertNotIn(
            '<span class="tag"></span>',
            self.cards()['none'],
            'a NULL campaign must render no element, not an empty one',
        )
        self.assertNotIn(
            'None', self.meta_of('none'), 'a NULL campaign must not print as "None"'
        )

    def test_no_card_on_the_page_carries_an_empty_tag(self):
        for key in ids:
            with self.subTest(shape=key):
                self.assertNotIn('<span class="tag"></span>', self.cards()[key])
                self.assertTrue(
                    all(tag.strip() for tag in self.tags_in_meta_of(key)),
                    'every rendered tag must carry text',
                )

    def test_a_campaign_name_that_is_markup_is_escaped_rather_than_rendered(self):
        meta = self.meta_of('markup')
        self.assertIn(
            CAMPAIGNS['markup'][2],
            self.tags_in_meta_of('markup'),
            'the stored name must read as itself',
        )
        self.assertIn('&lt;b&gt;', meta, 'the stored angle brackets belong escaped')
        self.assertNotIn(
            '<b>', meta, 'a campaign name must not be able to open an element on the card'
        )
        self.assertIn('&amp;', meta, 'and the ampersand is escaped too')


class QueueQueryCountTest(QueueCampaignTestCase):
    """The page's cost does not grow with the queue.

    This is the example the slice exists for: the campaign is the card's first
    related row, so without `select_related('campaign')` in `queue_page` every
    draft that names one costs an extra query — and `/queue/` is unpaginated,
    so that is every open draft. Reverting the `select_related` must fail here.
    """

    def test_a_full_queue_of_drafts_naming_distinct_campaigns_costs_the_same_queries(self):
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        _add_bulk_rows(BULK_DRAFTS)
        try:
            after = self.probe(QUERY_COUNT)
        finally:
            _remove_bulk_rows()

        self.assertEqual(after['status'], 200)
        # Positive control: the queue really did grow, so an equal query count
        # is a statement about this page and not about an insert that silently
        # did nothing.
        self.assertEqual(
            after['cards'],
            before['cards'] + BULK_DRAFTS,
            'the page must render a card for every added draft',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            'the queue grew a query per draft: '
            f'{before["queries"]} → {after["queries"]}\n'
            + '\n'.join(after['sql']),
        )
        self.assertEqual(
            _count('drafts', 'body', f'{BULK_PREFIX}: %'),
            0,
            'the volume drafts must be gone again, so the card examples read the fixture',
        )
        self.assertEqual(
            _count('campaigns', 'name', f'{BULK_PREFIX}: %'),
            0,
            'and the volume campaigns with them',
        )

    def test_the_drafts_query_joins_the_campaign_rather_than_fetching_it_per_card(self):
        # The cost claim above measures the count; this names the mechanism, so
        # a future page that happened to cost the same by caching could not be
        # mistaken for this one. The queue's own query is the only one that
        # READS open drafts — selected on its own `FROM`, because since slice
        # 11 a second statement on this page JOINS `drafts` (the card's history
        # statement, finding each message's campaign) and a test for "mentions
        # drafts" would count that join as a second read.
        measured = self.probe(QUERY_COUNT)
        drafts_queries = [sql for sql in measured['sql'] if 'FROM "drafts"' in sql]
        self.assertEqual(
            len(drafts_queries), 1, f'the page must read drafts once: {drafts_queries}'
        )
        self.assertIn(
            '"campaigns"',
            drafts_queries[0],
            'the drafts query must carry the campaign join',
        )


class ViewLoadsTheCampaignTest(unittest.TestCase):
    """`queue_page` asks for the campaign — and the person — with the drafts.

    No database.

    The measured example above is the one with teeth, but it skips without a
    local Postgres, and the line it defends is one word long. Pinned at the
    source level too, the precedent of `SingleSourcedRuleTest` in
    `tests/test_queue_target_url_link.py`, so a revert fails even on a run that
    cannot open a database.
    """

    def test_the_queue_view_selects_the_related_campaign_and_person(self):
        # Matched on the CALL rather than on the phrase: the line it defends
        # carries a comment that names `select_related('campaign')` and the
        # admin's `list_select_related`, so a bare substring search passes
        # against the comment alone on a tree where the call itself is gone —
        # measured, while reverting the call to check this example's teeth.
        self.assertRegex(
            VIEWS_PY.read_text(encoding='utf-8'),
            # The campaign, and — since slice 11, for the card's recipient —
            # the person: both are related rows the card renders.
            r"Drafts\.objects\s*\.?\s*select_related\(\s*'campaign'\s*,\s*'target_person'\s*\)",
            'queue_page must load the campaign and the person with the drafts it reads',
        )


if __name__ == '__main__':
    unittest.main()
