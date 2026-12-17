"""/admin/social/people/ says who is overdue a follow-up: a `follow-up due` filter and a `last sent` column.

Roadmap scout-95 is the outreach ledger. `WhoseTurnFilter`'s «waiting on them»
has no age, keeps a person whose follow-up is already queued, and ignores
contact points, so it cannot answer "who do I chase this week". The console
already can: `soc waiting-on-them [--quiet-days N]` (`bin/soc.mjs`,
`commands['waiting-on-them']`, pinned by `test/soc-waiting-on-them.test.mjs`).
This slice brings the People admin to parity, with the same population and the
same age clock, and no schema change.

`PeopleAdmin` now carries a **last sent** column and a **follow-up due**
sidebar filter. Both read the `last_sent_at` annotation (`_last_sent_at`, a
correlated `Max` over the person's SENT drafts' `drafts.sent_at`), and the
filter also reads the two annotations `WhoseTurnFilter` reads. Claims, each the
behaviour rather than a configuration tuple (they mirror scenarios a-g of the
console test):

  1. `any` selects exactly the soc population: our message is the latest, no
     `waiting`/`approved` draft is addressed to the person (a `draft`-status
     one does not hide them), and no contact point of theirs is `bounced` or
     `opted_out` (an `active` one does not hide them);
  2. a later inbound message removes the person, a waiting or an approved
     draft hides them, a bounced or an opted-out contact point hides them;
  3. `7`/`14`/`30` keep only people whose newest sent draft is that many days
     old or more; a person with an out message and NO sent draft (null age) is
     kept by `any` and excluded by every number, and their `last sent` cell is
     the admin's empty marker, never 0 or today;
  4. several sent drafts neither multiply rows nor change the age: the age is
     the MAX `sent_at`, the row count is one;
  5. the age is `drafts.sent_at`, never the free-text `interactions.ts` (the
     fixture gives the people deliberately misleading `ts` values);
  6. the boundary is inclusive (`<=`) and the clock is the DATABASE's `Now()`,
     never Python's `timezone.now()`;
  7. the filter composes with the `campaign` and `network` filters and with
     `?turn=` (`turn=me` plus `due` is empty, no error);
  8. an unknown value (`?due=abc`, `?due=`) narrows nothing and renders 200;
  9. the changelist costs the same number of statements at a dozen people and
     at sixty-seven, and the `last sent` column sorts by the annotation;
 10. the declarations: the filter is the `SimpleListFilter` right after
     `WhoseTurnFilter`, and the column has an English header and an ordering.

Two halves, the convention of the sibling modules: metadata with no database
(a probe subprocess), and rendered pages against a scratch database built from
`schema.sql` by `tests/_db.py`, skipping honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text
(a person's name rides the page in breadcrumbs and `aria-label`s).

Mutant checks, each run by hand against this module (revert afterwards):

  * **contact-point exclusion dropped** from `FollowUpDueFilter.queryset`:
    the bounced and opted-out people come back, so the population and the
    contact-point examples fail;
  * **open-draft exclusion dropped** (`has_open_draft=False` removed): the
    waiting and approved people come back, so the population and the
    open-draft examples fail;
  * **`<` instead of `<=`**: the boundary example fails (the person whose
    newest sent draft is exactly 7 days old on the database transaction clock
    disappears);
  * **age from `interactions.ts`** (the filter comparing the latest out
    message's stamp instead of `last_sent_at`): the numeric-choice examples
    and the free-text-stamp example fail, because the fixture's stamps
    contradict `sent_at`;
  * **Python clock instead of `Now()`** (`timezone.now() - timedelta`): the
    clock example fails (the result moves with the patched Python clock).
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_follow_up_due_test_{os.getpid()}'

# --- the fixture -----------------------------------------------------------
# Ages are whole days before the DATABASE's now(), so the fixture says "sent
# 10 days ago" on the same clock the filter reads.

OLD = 'li:old'  # out, sent 40 days ago, in campaign C1             -> every choice
MID = 'li:mid'  # out, sent 10 days ago                              -> any, 7
NEW = 'li:new'  # out, sent 2 days ago                               -> any
NULL_AGE = 'li:null_age'  # out message, NO sent draft               -> any only
MULTI = 'li:multi'  # out, sent 3, 20 and 50 days ago (newest = 3)   -> any only
DRAFTONLY = 'li:draftonly'  # out, sent 45 days ago, a `draft`-status draft -> every choice
ACTIVE_CP = 'li:active_cp'  # out, sent 16 days ago, an `active` contact point -> any, 7, 14
XPERSON = 'x:xperson'  # out, sent 41 days ago, on network x         -> every choice
WAITING = 'li:waiting'  # out, sent 40 days ago, a `waiting` draft   -> hidden
APPROVED = 'li:approved'  # out, sent 40 days ago, an `approved` draft -> hidden
REPLIED = 'li:replied'  # out, sent 40 days ago, a LATER inbound message -> hidden
BOUNCED = 'li:bounced'  # out, sent 40 days ago, an active AND a bounced contact point -> hidden
OPTED_OUT = 'li:opted_out'  # out, sent 40 days ago, an opted_out contact point -> hidden

NAMES = {
    OLD: 'Olga Old',
    MID: 'Mid Mikhail',
    NEW: 'Nina New',
    NULL_AGE: 'Nullo Age',
    MULTI: 'Mara Multi',
    DRAFTONLY: 'Dmitri Draftonly',
    ACTIVE_CP: 'Alex Active',
    XPERSON: 'Xenia Xperson',
    WAITING: 'Wanda Waiting',
    APPROVED: 'Arkady Approved',
    REPLIED: 'Rita Replied',
    BOUNCED: 'Boris Bounced',
    OPTED_OUT: 'Oleg Optedout',
}
EVERYONE = sorted(NAMES)

ANY_AGE = sorted([OLD, MID, NEW, NULL_AGE, MULTI, DRAFTONLY, ACTIVE_CP, XPERSON])
BY_DAYS = {
    '7': sorted([OLD, MID, DRAFTONLY, ACTIVE_CP, XPERSON]),
    '14': sorted([OLD, DRAFTONLY, ACTIVE_CP, XPERSON]),
    '30': sorted([OLD, DRAFTONLY, XPERSON]),
}

# (value, label) in the sidebar's order.
CHOICES = [
    ('any', 'any age'),
    ('7', 'quiet 7+ days'),
    ('14', 'quiet 14+ days'),
    ('30', 'quiet 30+ days'),
]

VOLUME = 55
VOLUME_PERSON_PREFIX = 'zz-follow-up-person-'
VOLUME_INTERACTION_PREFIX = 'zz-follow-up-in-'

# `PeopleAdmin.list_display`, one cell per column after the action checkbox.
PEOPLE_COLUMNS = [
    'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status', 'turn',
    'last_sent', 'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state',
    'created_at', 'addon_name',
]
ACTION_CHECKBOX = 1
EMPTY_MARKER = '-'

# --- probes ----------------------------------------------------------------

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.contrib.admin.filters import SimpleListFilter
from django.db.utils import OperationalError
from social.models import People

model_admin = admin.site._registry[People]
last_sent = getattr(model_admin, 'last_sent', None)

filters = []
for entry in model_admin.list_filter:
    if not isinstance(entry, type):
        filters.append({'kind': 'field', 'name': entry})
        continue
    try:
        spec = entry(None, {}, People, model_admin)
    except OperationalError:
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
    'last_sent': {
        'description': getattr(last_sent, 'short_description', None),
        'ordering': getattr(last_sent, 'admin_order_field', None),
    } if last_sent is not None else None,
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

OPERATOR = 'follow-up-due-tests-operator'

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
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def sidebar_of(body):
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

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_people_changelist') + os.environ.get('PROBE_QUERY', '')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': len(rows_of(response.content.decode('utf-8'))),
}))
"""

# The filter's queryset, evaluated without a page, so the clock can be steered.
# `PROBE_DUE` is the filter value; `PROBE_PYTHON_NOW` (optional) is a year the
# PYTHON clock is patched to, which an implementation reading `timezone.now()`
# would obey and one reading the database's `Now()` ignores.
FILTER_IDS = """
import json
import os
import datetime
import django
django.setup()
from django.contrib import admin
from django.test import RequestFactory
from django.utils import timezone
from social import admin as social_admin
from social.models import People

year = os.environ.get('PROBE_PYTHON_NOW')
if year:
    fixed = datetime.datetime(int(year), 1, 1, tzinfo=datetime.timezone.utc)
    timezone.now = lambda: fixed

model_admin = admin.site._registry[People]
request = RequestFactory().get('/')
queryset = model_admin.get_queryset(request)
spec = social_admin.FollowUpDueFilter(
    request, {'due': [os.environ['PROBE_DUE']]}, People, model_admin
)
filtered = spec.queryset(request, queryset)
print(json.dumps({
    'ids': sorted(p.id for p in filtered),
    'sql': str(filtered.query),
}))
"""

# The boundary, on a frozen database clock. `Now()` compiles to
# `STATEMENT_TIMESTAMP()`, which moves between statements, so an equality
# cannot be built against it from outside. Inside one transaction
# `transaction_timestamp()` is frozen, so the probe swaps the filter's `Now`
# for that function (still the DATABASE clock), inserts people whose newest
# sent draft is exactly 7 days, one second under and one second over, evaluates
# the filter, and rolls everything back.
BOUNDARY = """
import json
import django
django.setup()
from django.contrib import admin
from django.db import connection, transaction
from django.db.models import DateTimeField, Func
from django.test import RequestFactory
from social import admin as social_admin
from social.models import People


class Rollback(Exception):
    pass


social_admin.Now = lambda: Func(function='transaction_timestamp', output_field=DateTimeField())

model_admin = admin.site._registry[People]
request = RequestFactory().get('/')
result = {}
try:
    with transaction.atomic():
        with connection.cursor() as cursor:
            for person, offset in (
                ('b:exactly', '0 seconds'),
                ('b:one_second_short', '1 second'),
                ('b:one_second_over', '-1 second'),
            ):
                cursor.execute(
                    "insert into people (id, name, network) values (%s, %s, 'linkedin')",
                    [person, person],
                )
                cursor.execute(
                    "insert into interactions (id, ts, network, direction, kind, person) "
                    "values (%s, '2026-11-01 09:00', 'linkedin', 'out', 'dm', %s)",
                    ['i-' + person, person],
                )
                cursor.execute(
                    "insert into drafts (network, kind, status, target_person, body, sent_at) "
                    "values ('linkedin', 'dm', 'sent', %s, 'b', "
                    "transaction_timestamp() - interval '7 days' + %s::interval)",
                    [person, offset],
                )
        for value in ('7', 'any'):
            spec = social_admin.FollowUpDueFilter(
                request, {'due': [value]}, People, model_admin
            )
            ids = [p.id for p in spec.queryset(request, model_admin.get_queryset(request))]
            result[value] = sorted(i for i in ids if i.startswith('b:'))
        raise Rollback
except Rollback:
    pass
print(json.dumps(result))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='follow-up-due-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- scratch database lifecycle -------------------------------------------

database = None
CAMPAIGN_ID = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        _reseed()
        for table in ('people', 'campaigns', 'drafts', 'interactions', 'contact_points'):
            assert table in database.tables(), f'schema.sql did not load {table}'
        assert sorted(row['id'] for row in _people()) == EVERYONE
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _reseed():
    """The fixture as every example expects to find it (rebuilt, not patched back)."""
    global CAMPAIGN_ID
    for table in ('interactions', 'drafts', 'contact_points', 'campaigns', 'people'):
        database.sql(f'delete from {table}')

    CAMPAIGN_ID = database.sql(
        "insert into campaigns (name) values ('follow-up c1') returning id"
    )[0]['id']

    for person_id, name in NAMES.items():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, 'x' if person_id == XPERSON else 'linkedin'),
        )

    # Misleading free-text stamps on purpose: `interactions.ts` must never be the
    # age. The people sent LONG ago carry the newest `ts` and the recent ones the
    # oldest, so an age taken from `ts` selects the opposite set.
    for person_id, days_ago, ts in (
        (OLD, 40, '2099-01-01 00:00'),
        (MID, 10, '2001-01-01 00:00'),
        (NEW, 2, '2001-01-01 00:00'),
        (MULTI, 3, '2001-01-01 00:00'),
        (DRAFTONLY, 45, '2099-01-01 00:00'),
        (ACTIVE_CP, 16, '2099-01-01 00:00'),
        (XPERSON, 41, '2099-01-01 00:00'),
        (WAITING, 40, '2099-01-01 00:00'),
        (APPROVED, 40, '2099-01-01 00:00'),
        (REPLIED, 40, '2026-11-01 09:00'),
        (BOUNCED, 40, '2099-01-01 00:00'),
        (OPTED_OUT, 40, '2099-01-01 00:00'),
    ):
        network = 'x' if person_id == XPERSON else 'linkedin'
        _message(f'i-{person_id}-out', ts, network, 'out', person_id)
        _sent(person_id, days_ago, CAMPAIGN_ID if person_id == OLD else None)
    # No sent draft at all: an unknown age.
    _message(f'i-{NULL_AGE}-out', '2026-11-01 09:00', 'linkedin', 'out', NULL_AGE)
    # Several sent drafts: the age is the newest (the 3 days above).
    _sent(MULTI, 20)
    _sent(MULTI, 50)

    # The open-draft rule: `draft` does not hide, `waiting` and `approved` do.
    _draft('draft', DRAFTONLY)
    _draft('waiting', WAITING)
    _draft('approved', APPROVED)
    # A later inbound message removes the person.
    _message(f'i-{REPLIED}-in', '2026-11-02 09:00', 'linkedin', 'in', REPLIED)
    # The contact-point rule: bounced and opted_out hide, active does not.
    _contact(ACTIVE_CP, 'active')
    _contact(BOUNCED, 'active')
    _contact(BOUNCED, 'bounced')
    _contact(OPTED_OUT, 'opted_out')


def _message(interaction_id, ts, network, direction, person):
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           values (%s, %s, %s, %s, 'dm', %s)""",
        (interaction_id, ts, network, direction, person),
    )


def _sent(person, days_ago, campaign=None):
    database.sql(
        """insert into drafts (network, kind, status, target_person, body, sent_at, campaign_id)
           values ('linkedin', 'dm', 'sent', %s, 'sent', now() - %s * interval '1 day', %s)""",
        (person, days_ago, campaign),
    )


def _draft(status, person):
    database.sql(
        """insert into drafts (network, kind, status, target_person, body)
           values ('linkedin', 'dm', %s, %s, 'open')""",
        (status, person),
    )


def _contact(person, status):
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, 'email', %s, %s)""",
        (person, f'{person}-{status}@example.test', status),
    )


def _add_volume_rows(volume):
    """`volume` more people, each in the population: an out message, a sent draft
    and a contact point, so every annotation and subquery has something to do."""
    database.sql(
        """insert into people (id, name, network)
           select %s || g, 'Volume ' || g, 'linkedin' from generate_series(1, %s) g""",
        (VOLUME_PERSON_PREFIX, volume),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           select %s || g, '2026-10-01 10:00', 'linkedin', 'out', 'dm', %s || g
           from generate_series(1, %s) g""",
        (VOLUME_INTERACTION_PREFIX, VOLUME_PERSON_PREFIX, volume),
    )
    database.sql(
        """insert into drafts (network, kind, status, target_person, body, sent_at)
           select 'linkedin', 'dm', 'sent', %s || g, 'v', now() - interval '40 days'
           from generate_series(1, %s) g""",
        (VOLUME_PERSON_PREFIX, volume),
    )
    database.sql(
        """insert into contact_points (person, channel, address, status)
           select %s || g, 'email', %s || g || '@example.test', 'active'
           from generate_series(1, %s) g""",
        (VOLUME_PERSON_PREFIX, VOLUME_PERSON_PREFIX, volume),
    )


def _remove_volume_rows():
    like = f'{VOLUME_PERSON_PREFIX}%'
    database.sql('delete from contact_points where person like %s', (like,))
    database.sql('delete from drafts where target_person like %s', (like,))
    database.sql(
        'delete from interactions where id like %s', (f'{VOLUME_INTERACTION_PREFIX}%',)
    )
    database.sql('delete from people where id like %s', (like,))


def _people():
    return database.sql('select id from people order by id')


# --- the metadata half -----------------------------------------------------


class FollowUpDueDeclarationTest(unittest.TestCase):
    """No database: the column and the filter the rendered half then exercises."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_last_sent_column_has_an_english_header_and_sorts_by_the_annotation(self):
        self.assertIn('last_sent', self.declared['list_display'])
        column = self.declared['last_sent']
        self.assertIsNotNone(column, 'the changelist must offer a last sent column')
        self.assertEqual(column['description'], 'last sent')
        self.assertEqual(column['ordering'], 'last_sent_at')

    def test_the_follow_up_filter_sits_right_after_whose_turn_and_is_a_simple_list_filter(self):
        order = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        self.assertEqual(order[:2], ['WhoseTurnFilter', 'FollowUpDueFilter'])
        spec = self.declared['filters'][1]
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'follow-up due')
        self.assertEqual(spec['parameter_name'], 'due')
        self.assertEqual(spec['lookups'], [[value, label] for value, label in CHOICES])


# --- the rendered half -----------------------------------------------------


class ChangelistTestCase(unittest.TestCase):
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
        expected = len(PEOPLE_COLUMNS) + ACTION_CHECKBOX
        for row in page['rows']:
            self.assertEqual(
                len(row), expected, f'a people row has {len(row)} cells, expected {expected}'
            )
        return page

    def cell(self, row, column):
        return row[PEOPLE_COLUMNS.index(column) + ACTION_CHECKBOX]

    def ids_of(self, page):
        # A list, not a set: a person listed twice must show as two.
        return sorted(self.cell(row, 'id') for row in page['rows'])

    def ordered_ids(self, page):
        return [self.cell(row, 'id') for row in page['rows']]

    def due(self, value, extra=''):
        return self.changelist(f'?due={value}{extra}')

    def due_section(self, page):
        sections = [s for s in page['filters'] if s['title'] == 'follow-up due']
        self.assertEqual(
            len(sections), 1, f'the sidebar renders no "follow-up due" filter: {page["filters"]!r}'
        )
        return sections[0]


class FollowUpDuePopulationTest(ChangelistTestCase):
    def test_any_age_selects_exactly_the_people_the_console_command_lists(self):
        # One row per person, the whole set: waiting, approved, replied, bounced
        # and opted-out people are absent, the draft-status and active-contact
        # people are present, and the null-age person is kept.
        self.assertEqual(self.ids_of(self.due('any')), ANY_AGE)

    def test_a_draft_status_draft_and_an_active_contact_point_do_not_hide_a_person(self):
        found = self.ids_of(self.due('any'))
        self.assertIn(DRAFTONLY, found)
        self.assertIn(ACTIVE_CP, found)

    def test_a_waiting_draft_an_approved_draft_and_a_later_reply_each_remove_the_person(self):
        found = self.ids_of(self.due('any'))
        for person in (WAITING, APPROVED, REPLIED):
            with self.subTest(person=person):
                self.assertNotIn(person, found)

    def test_a_bounced_and_an_opted_out_contact_point_each_remove_the_person(self):
        found = self.ids_of(self.due('any'))
        # BOUNCED also has an active contact point: one bad address is enough.
        for person in (BOUNCED, OPTED_OUT):
            with self.subTest(person=person):
                self.assertNotIn(person, found)

    def test_a_number_keeps_only_people_quiet_that_many_days_or_more(self):
        for value, expected in BY_DAYS.items():
            with self.subTest(days=value):
                self.assertEqual(self.ids_of(self.due(value)), expected)

    def test_a_person_with_no_sent_draft_is_kept_by_any_and_excluded_by_every_number(self):
        self.assertIn(NULL_AGE, self.ids_of(self.due('any')))
        for value in BY_DAYS:
            with self.subTest(days=value):
                self.assertNotIn(NULL_AGE, self.ids_of(self.due(value)))

    def test_several_sent_drafts_make_one_row_aged_by_the_newest(self):
        # MULTI sent 3, 20 and 50 days ago: one row under `any`, and the newest
        # (3 days) decides, so not even `7` keeps it. A min-based age would put it
        # under 30, a join would list it three times.
        self.assertEqual(self.ids_of(self.due('any')).count(MULTI), 1)
        for value in BY_DAYS:
            with self.subTest(days=value):
                self.assertNotIn(MULTI, self.ids_of(self.due(value)))

    def test_the_age_is_the_sent_at_of_the_draft_and_not_the_free_text_message_stamp(self):
        # The fixture gives NEW (sent 2 days ago) a 2001 message stamp and OLD
        # (sent 40 days ago) a 2099 one. Aged by `interactions.ts` the answers swap.
        found = self.ids_of(self.due('30'))
        self.assertIn(OLD, found)
        self.assertNotIn(NEW, found)
        self.assertNotIn(MID, found)


class FollowUpDueColumnTest(ChangelistTestCase):
    def test_the_column_is_empty_for_a_person_never_sent_to_and_dated_for_the_rest(self):
        page = self.due('any')
        cells = {self.cell(row, 'id'): self.cell(row, 'last_sent') for row in page['rows']}
        self.assertEqual(cells[NULL_AGE], EMPTY_MARKER)
        for person in ANY_AGE:
            if person != NULL_AGE:
                with self.subTest(person=person):
                    self.assertNotEqual(cells[person], EMPTY_MARKER)

    def test_the_column_sorts_by_the_newest_sent_at_with_never_sent_people_at_the_ends(self):
        # `o=` indexes the displayed columns, the action checkbox being column 0.
        index = PEOPLE_COLUMNS.index('last_sent') + ACTION_CHECKBOX
        ascending = self.ordered_ids(self.due('any', f'&o={index}'))
        descending = self.ordered_ids(self.due('any', f'&o=-{index}'))
        # Oldest newest-send first: 45, 41, 40, 16, 10, 3, 2 days ago.
        dated = [DRAFTONLY, XPERSON, OLD, ACTIVE_CP, MID, MULTI, NEW]
        # Postgres puts NULL last ascending and first descending.
        self.assertEqual(ascending, dated + [NULL_AGE])
        self.assertEqual(descending, [NULL_AGE] + list(reversed(dated)))


class FollowUpDueFilterTest(ChangelistTestCase):
    def test_the_sidebar_offers_any_age_and_three_thresholds(self):
        page = self.changelist()
        choices = self.due_section(page)['choices']
        self.assertEqual(
            [choice['label'] for choice in choices], ['All'] + [label for _, label in CHOICES]
        )
        for value, label in CHOICES:
            with self.subTest(label=label):
                matches = [c for c in choices if c['label'] == label]
                self.assertEqual(len(matches), 1)
                self.assertEqual(matches[0]['href'], f'?due={value}')

    def test_the_active_choice_is_marked_selected(self):
        for value, label in CHOICES:
            with self.subTest(label=label):
                page = self.due(value)
                selected = [c['label'] for c in self.due_section(page)['choices'] if c['selected']]
                self.assertEqual(selected, [label])

    def test_it_composes_with_the_campaign_and_network_filters(self):
        self.assertEqual(self.ids_of(self.due('any', f'&campaign={CAMPAIGN_ID}')), [OLD])
        self.assertEqual(self.ids_of(self.due('any', '&network__exact=x')), [XPERSON])
        self.assertEqual(self.ids_of(self.due('30', '&network__exact=x')), [XPERSON])
        self.assertEqual(
            self.ids_of(self.due('7', '&network__exact=linkedin')),
            sorted(set(BY_DAYS['7']) - {XPERSON}),
        )

    def test_it_composes_with_the_whose_turn_filter(self):
        # Needs-a-reply and a follow-up due are opposite states of one person, so
        # together they select nobody, and the page still renders.
        self.assertEqual(self.ids_of(self.due('any', '&turn=me')), [])
        self.assertEqual(self.ids_of(self.due('30', '&turn=them')), BY_DAYS['30'])
        # The ageless «waiting on them» choice stays wider: it keeps the people
        # this filter hides (queued follow-up, bounced, opted out).
        wider = self.ids_of(self.changelist('?turn=them'))
        self.assertTrue(set(ANY_AGE) < set(wider), 'the ageless choice must stay wider')
        self.assertTrue({WAITING, APPROVED, BOUNCED, OPTED_OUT} <= set(wider))

    def test_an_unknown_value_narrows_nothing_and_does_not_break_the_page(self):
        for query in ('?due=abc', '?due=', '?due=8', '?due=0'):
            with self.subTest(query=query):
                page = self.changelist(query)
                self.assertEqual(self.ids_of(page), EVERYONE)
                self.assertEqual(
                    [c['label'] for c in self.due_section(page)['choices'] if c['selected']],
                    [],
                    'no choice may read as active for a value that selects nothing',
                )

    def test_the_changelist_costs_the_same_queries_with_sixty_more_people(self):
        for query in ('?due=any', '?due=7', ''):
            with self.subTest(query=query):
                before = self.probe(QUERY_COUNT, PROBE_QUERY=query)
                _add_volume_rows(VOLUME)
                try:
                    after = self.probe(QUERY_COUNT, PROBE_QUERY=query)
                finally:
                    _remove_volume_rows()
                self.assertEqual(before['status'], 200)
                # Positive control: the volume reached the page, so an equal
                # query count says something about the page.
                self.assertEqual(after['rows'], before['rows'] + VOLUME)
                self.assertEqual(
                    after['queries'],
                    before['queries'],
                    f'the changelist grew a query per row: {before["queries"]} → {after["queries"]}',
                )


class FollowUpDueClockTest(ChangelistTestCase):
    def test_the_boundary_is_inclusive_on_the_database_clock(self):
        found = self.probe(BOUNDARY)
        # Exactly 7 days and 1 second past are quiet 7+ days; 1 second short is not.
        self.assertEqual(found['7'], ['b:exactly', 'b:one_second_over'])
        self.assertEqual(found['any'], ['b:exactly', 'b:one_second_over', 'b:one_second_short'])

    def test_the_age_follows_the_database_clock_and_not_the_python_one(self):
        baseline = self.probe(FILTER_IDS, PROBE_DUE='7')
        self.assertEqual(baseline['ids'], BY_DAYS['7'])
        for year in ('2000', '2100'):
            with self.subTest(python_clock=year):
                moved = self.probe(FILTER_IDS, PROBE_DUE='7', PROBE_PYTHON_NOW=year)
                self.assertEqual(
                    moved['ids'],
                    baseline['ids'],
                    'the filter moved with the Python clock: the age must be the database `Now()`',
                )


if __name__ == '__main__':
    unittest.main()
