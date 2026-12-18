"""/admin/social/people/ says whose turn it is with a person.

Roadmap scout-95 is the outreach ledger, and the question it opens with is
"replies … and what is next". Until this slice the People changelist could not
answer "who is waiting on ME": a person who replied and was never answered
looked exactly like one we messaged who has not replied, because both carried a
message count and nothing about direction. (`?needs=me` on the queue means
drafts awaiting the approver — a different question, asked of a different
table.)

`PeopleAdmin` now carries a **turn** column and a **whose turn** sidebar
filter. Both read the same two annotations `PeopleAdmin.get_queryset` adds —
`last_direction` (the direction of the person's latest message, in the `-ts`
order every surface already uses) and `has_open_draft` (an `Exists` over
`drafts.target_person` in `queue.OPEN_STATUSES`) — so the cell and the filter
that selects it cannot disagree.

Nine claims, each the behaviour rather than a configuration tuple:

  1. the column names the four states from the data — Ann (our message, then
     their unanswered reply) reads *needs a reply*; Bob (ours, theirs, ours
     again) and Cy (ours only) read *waiting on them*; Dee (no messages at all,
     with a draft queued) reads *no messages yet*; Eve (their reply latest,
     with a draft queued) reads *reply being written*;
  2. a latest reply WITH an open draft reads differently from one without, and
     the admin's empty marker is none of the four: "no messages yet" is a
     measured state, not a missing value;
  3. a draft still in `draft` status — the agent composing it, absent from
     `/queue/` — does NOT count as a reply being written: "open" is the queue's
     own definition (`queue.OPEN_STATUSES`), so the operator's worklist keeps
     showing a person the queue holds nothing for;
  4. the filter offers the four states and each choice selects exactly the rows
     the column labels that way;
  5. the filter composes with the network filter beside it;
  6. an unknown value (`?turn=nonsense`, `?turn=`) narrows nothing and renders
     200 — a stale or hand-edited link must still show the changelist rather
     than a 500;
  7. the changelist costs the same statements at five people and at sixty, so
     neither annotation is a query per row;
  8. the column is declared with an English header and sorts by the annotation;
  9. the filter is the `SimpleListFilter` this slice adds, first on the
     changelist, and offers four distinct labels.

Two halves, the convention of the sibling modules:

  1. metadata, no database — the column, its ordering and the filter's
     declaration, read out of `admin.site._registry` in a probe subprocess
     (`django.setup()` needs no Postgres).
  2. rendered pages, against a scratch database built from `schema.sql` by
     `tests/_db.py`. With no reachable Postgres these skip honestly and the
     suite stays green.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on the page
text — a person's name and every related row's `__str__` ride the page in
breadcrumbs and `aria-label`s, so grepping the HTML for a state would pass
while the state sat in no visible column. `rows_of()` reads the cells and the
width control in `changelist()` keeps an admin that lost the column from
shifting every offset by one.

Mutant checks, each run by hand against this module (revert the mutation
afterwards):

  * **`'draft'` added to the open statuses**: claim 3 fails (Ann reads *reply
    being written* while her only draft is the agent's) and claim 1 fails with
    it — five failures across the column and both filter choices that select
    on the reply states;
  * **`has_open_draft=False` dropped from the `needs a reply` choice**: claim 4
    fails (`?turn=me` returns Ann and Eve) and nothing else does — the column
    still reads right, because the cell and the filter are two readings of one
    definition, which is why each needs its own example;
  * **the column returning the empty marker for a person with no messages**:
    claim 2 fails (Dee reads `-`, a measured state wearing the marker of a
    missing value) and claim 1 with it;
  * **the filter dropped from `list_filter`**: claim 9 fails, the rendered
    sidebar has no `whose turn` section at all (so claims 4, 5 and 6 fail from
    the other side), and `?turn=` then answers **302** — Django's redirect for a
    parameter no filter claims, which is exactly the refusal claim 6 exists to
    rule out;
  * **the column dropped from `list_display`**: every rendered example fails on
    the width control (`11 != 12`), before any state is read.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_whose_turn_test_{os.getpid()}'

OPERATOR = 'whose-turn-tests-operator'

# --- the fixture -----------------------------------------------------------

# Five people, one per state plus the one that needs both annotations to
# disagree with each other.
ANNA = 'li:anna'  # ours, then their unanswered reply -> needs a reply
BOB = 'li:bob'  # ours, theirs, ours -> waiting on them
CY = 'x:cy'  # ours only -> waiting on them (on `x`, so the filter composes)
DEE = 'li:dee'  # no messages, one waiting draft -> no messages yet
EVE = 'li:eve'  # theirs latest, one waiting draft -> reply being written

ANNA_NAME = 'Anna Petrova'
BOB_NAME = 'Boris Smirnov'
CY_NAME = 'Cy Ivers'
DEE_NAME = 'Dee Row'
EVE_NAME = 'Eve Lam'

# The four states, as the column words them.
NEEDS_A_REPLY = 'needs a reply'
REPLY_BEING_WRITTEN = 'reply being written'
WAITING_ON_THEM = 'waiting on them'
NO_MESSAGES_YET = 'no messages yet'

# The states the filter offers, in the sidebar's order, with the parameter
# value each one selects by.
CHOICES = [
    ('me', NEEDS_A_REPLY),
    ('writing', REPLY_BEING_WRITTEN),
    ('them', WAITING_ON_THEM),
    ('none', NO_MESSAGES_YET),
]

# The volume rows: enough to fill a page, so a per-row query would be
# unmissable. 5 fixture people + 55 = 60, on one page (the admin paginates at
# 100), so the measured render is the whole table.
VOLUME = 55
VOLUME_PERSON_PREFIX = 'zz-whose-turn-person-'
VOLUME_INTERACTION_PREFIX = 'zz-whose-turn-in-'

# --- probes ----------------------------------------------------------------

# No database: what the admin declares, read off the registry. A filter class
# is instantiated with an empty parameter dict and a None request, which is all
# `SimpleListFilter.__init__` needs to expose its title, its parameter name and
# its lookups — the same declarations the rendered sidebar is built from.
READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.contrib.admin.filters import SimpleListFilter
from django.db.utils import OperationalError
from social.models import People

model_admin = admin.site._registry[People]
turn = getattr(model_admin, 'turn', None)

filters = []
for entry in model_admin.list_filter:
    if not isinstance(entry, type):
        filters.append({'kind': 'field', 'name': entry})
        continue
    try:
        spec = entry(None, {}, People, model_admin)
    except OperationalError:
        # A filter whose choices are rows (`CampaignFilter` offers the campaigns
        # by name) cannot be instantiated with no database. Its class is still
        # declared, which is all the ordering example reads of it.
        filters.append({'kind': 'filter', 'class': entry.__name__, 'needs_database': True})
        continue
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
    'filters': filters,
    'turn': {
        'description': getattr(turn, 'short_description', None),
        'ordering': getattr(turn, 'admin_order_field', None),
    } if turn is not None else None,
}))
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS,
# which the settings deliberately keep to the two loopback names.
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

OPERATOR = 'whose-turn-tests-operator'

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
    # Cells only. A row's checkbox carries the model's __str__ in its
    # aria-label, so the page text is not evidence that a column exists.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def sidebar_of(body):
    # Every filter section with the choices it offers and which one is
    # selected. An empty list when the changelist filters nothing: a claim that
    # the sidebar offers a choice must fail there, not pass on a query string
    # the example composed for itself.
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
    reverse('admin:social_people_changelist') + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filters': sidebar_of(body),
}, ensure_ascii=False))
"""

# One warm-up request, then the measured one: the session and user lookups are
# the same in both volumes, so what is left to vary is the row count.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_people_changelist')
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
    username='whose-turn-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- the changelist's own columns ------------------------------------------

# `PeopleAdmin.list_display` as this slice leaves it: one cell per column plus
# the action checkbox, which the admin renders first because it offers an
# action. Both the width control and `cell()` read this, so a changelist one
# cell narrower cannot pass on a neighbouring column's value.
PEOPLE_COLUMNS = [
    'id',
    'name',
    'profile_link',
    'network',
    'reached_on',
    'headline_preview',
    'segment',
    'status',
    'turn',
    'last_sent',
    'interaction_count',
    'first_seen',
    'researched_at',
    'job_hunting_state',
    'created_at',
    'addon_name',
]
ACTION_CHECKBOX = 1

# --- scratch database lifecycle -------------------------------------------

database = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded from schema.sql.
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        _reseed()
        # Positive control on the harness itself: without it an empty or
        # half-loaded database would let the examples below pass for the wrong
        # reason.
        for table in ('people', 'campaigns', 'drafts', 'interactions'):
            assert table in database.tables(), f'schema.sql did not load {table}'
        assert sorted(row['id'] for row in _people()) == sorted([ANNA, BOB, CY, DEE, EVE])
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _reseed():
    """The fixture as every example expects to find it.

    Rebuilt rather than patched back up: the volume example adds rows under
    their own keys, so "undo the rows I changed" cannot describe what a page
    rendered over them.
    """
    # Referencing tables first; none of `schema.sql`'s `REFERENCES` clauses
    # carries an `ON DELETE`, so the order is the database's requirement.
    for table in ('interactions', 'drafts', 'people'):
        database.sql(f'delete from {table}')

    for person_id, name, network in (
        (ANNA, ANNA_NAME, 'linkedin'),
        (BOB, BOB_NAME, 'linkedin'),
        (CY, CY_NAME, 'x'),
        (DEE, DEE_NAME, 'linkedin'),
        (EVE, EVE_NAME, 'linkedin'),
    ):
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, network),
        )

    # Ann: our message, then a reply of hers that nothing of ours answers.
    _message('i-anna-out', '2026-11-01 09:00', 'linkedin', 'out', ANNA)
    _message('i-anna-in', '2026-11-01 10:00', 'linkedin', 'in', ANNA)
    # …and a draft of ours that is still being composed: the third state's
    # boundary, which claim 3 reads.
    _draft('draft', ANNA, 'still being written by the agent')

    # Bob: the exchange ends with our message.
    _message('i-bob-out', '2026-11-01 09:00', 'linkedin', 'out', BOB)
    _message('i-bob-in', '2026-11-01 10:00', 'linkedin', 'in', BOB)
    _message('i-bob-out-2', '2026-11-01 11:00', 'linkedin', 'out', BOB)

    # Cy: one message of ours and nothing back.
    _message('i-cy-out', '2026-11-01 09:00', 'x', 'out', CY)

    # Dee: no messages at all, and one draft waiting for the approver — the
    # draft must not turn "no messages yet" into anything else.
    _draft('waiting', DEE, 'a first draft to someone never written to')

    # Eve: their reply is the latest message, and a draft of ours is queued.
    _message('i-eve-out', '2026-11-01 09:00', 'linkedin', 'out', EVE)
    _message('i-eve-in', '2026-11-01 10:00', 'linkedin', 'in', EVE)
    _draft('waiting', EVE, 'the reply being written to eve')


def _message(interaction_id, ts, network, direction, person):
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           values (%s, %s, %s, %s, %s, %s)""",
        (interaction_id, ts, network, direction, 'reply' if direction == 'in' else 'dm', person),
    )


def _draft(status, person, body):
    database.sql(
        """insert into drafts (network, kind, status, target_person, body)
           values ('linkedin', 'dm', %s, %s, %s)""",
        (status, person, body),
    )


def _add_volume_rows(volume):
    """`volume` more people, each with one reply of theirs and one waiting
    draft of ours.

    ⚠️ Every volume row POPULATES both annotations the page reads: a person
    with no message reads NULL for free and would measure nothing, which is the
    warning `tests/test_admin_read_surface.py` carries on its own bulk helper.
    """
    database.sql(
        """insert into people (id, name, network)
           select %s || g, 'Volume ' || g, 'linkedin'
           from generate_series(1, %s) g""",
        (VOLUME_PERSON_PREFIX, volume),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           select %s || g, '2026-10-01 10:00', 'linkedin', 'in', 'reply', %s || g
           from generate_series(1, %s) g""",
        (VOLUME_INTERACTION_PREFIX, VOLUME_PERSON_PREFIX, volume),
    )
    database.sql(
        """insert into drafts (network, kind, status, target_person, body)
           select 'linkedin', 'dm', 'waiting', %s || g, 'volume draft ' || g
           from generate_series(1, %s) g""",
        (VOLUME_PERSON_PREFIX, volume),
    )


def _remove_volume_rows():
    # `drafts.target_person` is a real foreign key, so the drafts go before the
    # people they name; `interactions.person` is free text and orders nothing.
    database.sql(
        'delete from drafts where target_person like %s', (f'{VOLUME_PERSON_PREFIX}%',)
    )
    database.sql(
        'delete from interactions where id like %s', (f'{VOLUME_INTERACTION_PREFIX}%',)
    )
    database.sql('delete from people where id like %s', (f'{VOLUME_PERSON_PREFIX}%',))


def _people():
    return database.sql('select id from people order by id')


# --- the metadata half -----------------------------------------------------


class WhoseTurnDeclarationTest(unittest.TestCase):
    """No database: the column and the filter the rendered half then exercises."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_turn_column_carries_an_english_header_and_sorts_by_the_annotation(self):
        self.assertIn('turn', self.declared['list_display'])
        turn = self.declared['turn']
        self.assertIsNotNone(turn, 'the changelist must offer a turn column')
        self.assertEqual(turn['description'], 'turn')
        self.assertEqual(
            turn['ordering'],
            'last_direction',
            'the column sorts by the annotation it reads, so the header is '
            'sortable without a per-row query',
        )

    def test_the_whose_turn_filter_is_first_on_the_changelist_and_is_a_simple_list_filter(self):
        # Whole and in order: "who is waiting on me" is the question the ledger
        # exists to answer, so it leads, the age-aware follow-up filter sits
        # right after it, the per-campaign narrowing follows (the two together are a campaign's reply worklist), and the
        # three descriptive filters stay beside them — the sidebar is how an
        # operator reaches them, `reached on` (contact points) right after the
        # plain `network` one and `contact point` (own network has none) right after it, then `same name` — the two research filters follow and the
        # add-on attribution filter closes the list.
        self.assertEqual(
            [
                entry['class'] if entry['kind'] == 'filter' else entry['name']
                for entry in self.declared['filters']
            ],
            [
                'WhoseTurnFilter', 'FollowUpDueFilter', 'CampaignFilter', 'network',
                'ContactChannelFilter', 'NoContactPointFilter', 'SameNameFilter', 'status', 'segment', 'ResearchedFilter', 'JobHuntingFilter', 'addon',
            ],
        )
        spec = self.declared['filters'][0]
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'whose turn')
        self.assertEqual(spec['parameter_name'], 'turn')

    def test_the_filter_offers_the_four_states_and_never_the_empty_marker(self):
        lookups = self.declared['filters'][0]['lookups']
        self.assertEqual(lookups, [[value, label] for value, label in CHOICES])
        labels = [label for _, label in lookups]
        self.assertEqual(
            len(set(labels)),
            4,
            'the four states must be four distinct labels, or a filter choice '
            'cannot say which one it selects',
        )
        self.assertNotIn(
            '-',
            labels,
            'the admin\'s empty marker means "nothing stored"; a measured state '
            'must not wear it',
        )


# --- the rendered half -----------------------------------------------------


class ChangelistTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, reseed after each example."""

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
        self.assertEqual(page['status'], 200, f'the people changelist must render ({query!r})')
        self.assertTrue(page['rows'], 'the people changelist rendered no row')
        # The extractor control: one cell per column, plus the action checkbox.
        expected = len(PEOPLE_COLUMNS) + ACTION_CHECKBOX
        for row in page['rows']:
            self.assertEqual(
                len(row), expected, f'a people row has {len(row)} cells, expected {expected}'
            )
        return page

    def cell(self, row, column):
        """One row's value for a `list_display` column."""
        return row[PEOPLE_COLUMNS.index(column) + ACTION_CHECKBOX]

    def row_with(self, page, person_id):
        matches = [r for r in page['rows'] if self.cell(r, 'id') == person_id]
        self.assertEqual(
            len(matches), 1, f'expected exactly one people row with id == {person_id!r}'
        )
        return matches[0]

    def turn_of(self, page, person_id):
        return self.cell(self.row_with(page, person_id), 'turn')

    def ids_of(self, page):
        return sorted(self.cell(row, 'id') for row in page['rows'])

    def whose_turn_section(self, page):
        sections = [s for s in page['filters'] if s['title'] == 'whose turn']
        self.assertEqual(
            len(sections),
            1,
            f'the sidebar renders no "whose turn" filter: {page["filters"]!r}',
        )
        return sections[0]

    def choice_for(self, page, label):
        """The one sidebar choice carrying `label`, as the operator clicks it."""
        matches = [c for c in self.whose_turn_section(page)['choices'] if c['label'] == label]
        self.assertEqual(len(matches), 1, f'the sidebar offers no {label!r} choice')
        return matches[0]


class WhoseTurnColumnTest(ChangelistTestCase):
    def test_the_column_names_whose_turn_it_is_for_every_person(self):
        page = self.changelist()
        self.assertEqual(self.turn_of(page, ANNA), NEEDS_A_REPLY)
        self.assertEqual(self.turn_of(page, BOB), WAITING_ON_THEM)
        self.assertEqual(self.turn_of(page, CY), WAITING_ON_THEM)
        self.assertEqual(self.turn_of(page, DEE), NO_MESSAGES_YET)
        self.assertEqual(self.turn_of(page, EVE), REPLY_BEING_WRITTEN)

    def test_a_latest_reply_with_an_open_draft_reads_differently_from_one_without(self):
        # Both have their reply as the latest message; only one has a draft of
        # ours waiting for the approver. That difference is the whole column.
        page = self.changelist()
        self.assertEqual(self.turn_of(page, EVE), REPLY_BEING_WRITTEN)
        self.assertEqual(self.turn_of(page, ANNA), NEEDS_A_REPLY)
        self.assertNotEqual(
            self.turn_of(page, EVE),
            self.turn_of(page, ANNA),
            'a person whose reply is being answered must not read like one whose '
            'reply is not',
        )

    def test_no_measured_state_wears_the_admin_empty_marker(self):
        # "no messages yet" is a state of a person nobody has written to, and
        # the marker `-` says "nothing stored": the two must not be the same
        # cell, or an operator reads a measured person as a broken row.
        page = self.changelist()
        for person_id in (ANNA, BOB, CY, DEE, EVE):
            with self.subTest(person=person_id):
                self.assertNotEqual(
                    self.turn_of(page, person_id),
                    '-',
                    'a measured turn must not render as the empty marker',
                )
        self.assertEqual(self.turn_of(page, DEE), NO_MESSAGES_YET)

    def test_a_draft_the_agent_is_still_composing_does_not_count_as_a_reply_being_written(self):
        # Ann's only draft is in `draft` status: the agent is composing it, the
        # approval queue does not show it, and the operator can do nothing with
        # it. "Open" is the queue's definition, so her cell stays the worklist.
        self.assertEqual(
            database.sql(
                'select count(*) as n from drafts where target_person = %s and status = %s',
                (ANNA, 'draft'),
            )[0]['n'],
            1,
            'premise: Ann has one draft, and it is still being composed',
        )
        page = self.changelist()
        self.assertEqual(
            self.turn_of(page, ANNA),
            NEEDS_A_REPLY,
            'a draft in `draft` status is not on the queue, so it must not read '
            'as a reply being written',
        )


class WhoseTurnFilterTest(ChangelistTestCase):
    def test_the_sidebar_offers_the_four_states_and_all(self):
        page = self.changelist()
        choices = self.whose_turn_section(page)['choices']
        self.assertEqual(
            [choice['label'] for choice in choices],
            ['All'] + [label for _, label in CHOICES],
        )
        # Each choice is a link carrying its own parameter, not a label the
        # example composed: following it is what the next example does.
        for value, label in CHOICES:
            with self.subTest(label=label):
                self.assertEqual(self.choice_for(page, label)['href'], f'?turn={value}')

    def test_each_choice_selects_exactly_the_rows_the_column_labels(self):
        page = self.changelist()
        expected = {
            NEEDS_A_REPLY: [ANNA],
            REPLY_BEING_WRITTEN: [EVE],
            WAITING_ON_THEM: [BOB, CY],
            NO_MESSAGES_YET: [DEE],
        }
        for label, person_ids in expected.items():
            with self.subTest(label=label):
                choice = self.choice_for(page, label)
                found = self.changelist(choice['href'])
                self.assertEqual(self.ids_of(found), sorted(person_ids))
                # And the choice that produced the page is the one the sidebar
                # marks, so the operator can see which filter is active.
                selected = [
                    c['label'] for c in self.whose_turn_section(found)['choices'] if c['selected']
                ]
                self.assertEqual(selected, [label])

    def test_the_filter_composes_with_the_network_filter(self):
        # Two of the three "waiting on them" people are on `linkedin` and one on
        # `x`, so the network filter alone proves the composition narrowed.
        page = self.changelist()
        href = self.choice_for(page, WAITING_ON_THEM)['href']
        alone = self.changelist(href)
        self.assertEqual(self.ids_of(alone), sorted([BOB, CY]), 'premise: both are offered')
        composed = self.changelist(f'{href}&network__exact=x')
        self.assertEqual(
            self.ids_of(composed),
            [CY],
            'the turn filter and the network filter must narrow together, not one '
            'replacing the other',
        )

    def test_an_unknown_value_narrows_nothing_and_does_not_break_the_page(self):
        everyone = sorted([ANNA, BOB, CY, DEE, EVE])
        for query in ('?turn=nonsense', '?turn=mine', '?turn='):
            with self.subTest(query=query):
                page = self.changelist(query)
                self.assertEqual(self.ids_of(page), everyone)
                self.assertEqual(
                    [c['label'] for c in self.whose_turn_section(page)['choices'] if c['selected']],
                    [],
                    'no choice may read as active for a value that selects nothing',
                )

    def test_the_changelist_costs_the_same_queries_at_five_people_and_at_sixty(self):
        before = self.probe(QUERY_COUNT)
        _add_volume_rows(VOLUME)
        try:
            after = self.probe(QUERY_COUNT)
        finally:
            _remove_volume_rows()

        self.assertEqual(before['status'], 200)
        # Positive control: the volume really did reach the page, so an equal
        # query count is a statement about the page and not about an insert
        # that silently did nothing.
        self.assertEqual(before['rows'], 5)
        self.assertEqual(after['rows'], 5 + VOLUME)
        self.assertEqual(
            after['queries'],
            before['queries'],
            'the changelist grew a query per row: '
            f'{before["queries"]} → {after["queries"]}',
        )


if __name__ == '__main__':
    unittest.main()
