"""The add-on registry on the ops surface: its health and its last report, read-only.

`addons` was the last of the eight tables without a Django model, and for as
long as it was, the only way to READ the registry was `soc addons` — which
prints the eight registry columns and no figure. The roadmap's stated
deliverable is an add-on's health and last report, so "is it sending, when did
it last report, has it been failing" had no answer anywhere: measured for the
proposal, runner-a had two sends, one failure and one reply and `soc addons`
said nothing about any of them.

`AddonsAdmin` is that answer. It is VIEW-ONLY on the `DraftsAdmin` precedent,
because the registry's levers are `soc addon`'s and deliberately CLI-shaped
(`--enabled false` records a reason and a stamp together, an omitted flag
leaves its field alone), so a generic change form would write those columns
one at a time and none of those rules.

Twelve claims, each the behaviour rather than a configuration tuple:

  1. the changelist offers exactly the pinned columns, ordered by name as
     `soc addons` orders the registry;
  2. it grants no add, change or delete, offers no bulk action, and inherits
     neither of `social.admin`'s two mixins;
  3. a row states its own facts: the name, `active` or `paused`, a note
     preview (the empty marker for none), and its two limits in all three of
     their states — NULL reads the empty marker, `0` reads `0`, `n` reads `n`;
  4. an add-on's figures are the GATE's figures: `sent_24h` and `last_sent` are
     compared with `ADDON_PACE_SQL` itself, run verbatim out of `bin/soc.mjs`
     against the same rows — so "the number the operator reads is the number
     `soc approved` compares against the cap" is a comparison and not a hope;
  5. `failed`, `last_failed`, `replies` and `last_reply` read the other two
     reports, `soc failed` and `soc inbound`;
  6. an add-on with no report at all — the importer — reads `0` for each of
     its three counts and the empty marker for all three `last_*` columns,
     and a PAUSED one with none reads the same: a measurement, never a
     missing value and never another add-on's figure;
  7. the 24h window is real: a send 25 hours ago is out of `sent_24h` and is
     still `last_sent` when it is the newest, and it is cut on the DATABASE's
     clock through `drafts.sent_at` — never the text stamps, never Django's
     host clock — with no `status` filter, because that is exactly what
     `ADDON_PACE_SQL` reads;
  8. attribution decides whose figure a report enters: an `in`-direction row is
     not a send, one add-on's report never counts for another, and a row
     attributed to nobody appears in no figure at all;
  9. `failed` is a LAST-attempt record and not a history count: two attempts
     on one draft count once and name the newest, a draft that failed and then
     went out is still counted, and a failure is in no window;
 10. `last_reply` is `interactions.ts` AS STORED — shown with its `~` and
     never merged with the two `timestamptz` columns beside it;
 11. the whole pane costs the same statements at any number of add-ons — the
     figures' correlated subqueries riding one query, read per row nowhere;
 12. the detail page shows why and since when a paused add-on is paused, the
     full note, the limits, the registered stamp and the full reason of the
     last failure, offers no Save button, and every write door is refused.

⚠️ Claims about CONTENT are asserted on extracted CELLS, never on the page
text — the convention of `tests/test_admin_campaigns.py`, whose helpers this
module follows (a row carries the model's `__str__` in links and labels, so a
page-level grep passes while the value sits in no visible column). A row here
is exactly `list_display` cells wide: the admin offers no action, so there is
no action-checkbox cell to skip.

Two halves, the convention of the sibling modules:

  1. metadata, no database — the listing, each callable's header and ordering,
     and the three permissions, read out of `admin.site._registry` in a probe
     subprocess (`django.setup()` needs no Postgres).
  2. rendered pages, against a scratch database built from `schema.sql` by
     `tests/_db.py`.

⚠️ The reference for claims 4 and 7 is `ADDON_PACE_SQL`, read out of
`bin/soc.mjs` and executed against the scratch database by the test itself
(`_pace`). The pane is compared with the gate's own answer rather than with
itself, so a column that counted the right rows for the wrong reason — or a
later edit to either side that broke the mirror — fails here.

Mutant checks, each run by hand against this module (revert the mutation
afterwards):

  * **the 24h window removed** from `sent_24h`: four examples fail — the
    25-hour one reads `'2' != '1'`, the day-old-only one `'1' != '0'`, and
    both SQL-level ones lose `STATEMENT_TIMESTAMP()`;
  * **the window built on the text stamp** (`interactions.ts` cast) instead of
    `drafts.sent_at`: ten examples fail, the divergent-stamp one reading
    `'0' != '1'`;
  * **a `status = 'sent'` filter added** to the sent figures: the status-less
    stamp example fails against the gate (`'0' != '1'`);
  * **the `direction` filter dropped** from the sent figures: ONLY the
    SQL-level example can see it (`'"direction"' not found`) — the reply
    example passes without it, because a reply carries no draft and the join
    drops it on its own — which is why the filter is pinned on the statement
    and not on a fixture;
  * **attribution dropped** from the failed subquery (`Drafts.objects.filter
    (failed_at__isnull=False)`): nine examples fail — the importer and the
    paused add-on read runner-a's failure, count, stamp and reason;
  * **NULLS LAST dropped** from the failure ordering: the unstamped-record
    example fails (`'-'` where the stamped attempt's stamp belongs);
  * **the newest failure picked ascending**: the two-failed-drafts example
    fails (the five-hour stamp where the twenty-minute one belongs);
  * **`Coalesce` dropped** from a count: the three no-report readings show the
    empty marker where `0` belongs;
  * **both counts as join aggregates** (the `CampaignsAdmin` shape, over two
    reverse relations): runner-a's ONE failure reads `3` — its three
    interactions joined to its one failed draft — and four examples fail;
  * **`failed` read per row**: the cost example fails (`8 != 5`: each of the
    three fixture rows costs one more) while every figure still reads right,
    which is why a cost claim needs its own example;
  * **a write permission restored**: the permissions example fails and the
    refused doors answer 302 instead of 403;
  * **`PROTECT` back on `DO_NOTHING`** for the two keys this slice adds: the
    census in `tests/test_admin_delete_protects_references.py` fails on both,
    as it does for every other key;
  * **`last_reply` showing an instant**, **`state` always `active`**, and
    **`last_failure` returning None**: one example each fails (the tilde gone,
    `'active' != 'paused'`, and the word `None` where the marker belongs).

With no reachable Postgres the second half skips honestly and the suite stays
green, exactly as in `tests/test_queue_transitions.py`.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_addons_test_{os.getpid()}'

OPERATOR = 'addons-tests-operator'

SOC_MJS = _db.REPO_ROOT / 'bin' / 'soc.mjs'

# --- what the admin must offer ---------------------------------------------

# Pinned whole rather than by membership, the convention of
# `tests/test_admin_read_surface.py`: losing a column is as much a regression
# as never adding one. The ticket's order, which is also the operator's: who it
# is, what state it is in, what it is for, the two limits the gate enforces,
# and then what it has reported.
ADDONS_LISTING = {
    'list_display': [
        'name',
        'state',
        'note_preview',
        'daily_cap',
        'min_gap_min',
        'sent_24h',
        'last_sent',
        'failed',
        'last_failed',
        'replies',
        'last_reply',
    ],
    'ordering': ['name'],
    'readonly_fields': ['created_at', 'last_failure'],
}

# Every callable column, with the header it must carry and the annotation it
# must sort by. A callable has neither unless `@admin.display` gives it both,
# and the ordering must name its OWN annotation: sorting 'last failed' by
# `failed_total` would order add-ons by how many drafts came back, not by when.
ADDONS_COLUMNS = {
    'state': ('state', 'enabled'),
    'note_preview': ('note', 'note'),
    'sent_24h': ('sent, last 24h', 'sent_24h_total'),
    'last_sent': ('last sent', 'last_sent_at'),
    'failed': ('failed, last attempt', 'failed_total'),
    'last_failed': ('last failed', 'last_failed_at'),
    'replies': ('replies', 'replies_total'),
    'last_reply': ('last reply', 'last_reply_ts'),
}

# The admin offers no action (dropping the delete permission empties
# `get_actions`), so a row is exactly one cell per column: no checkbox offset.
ACTION_CHECKBOX = 0

# --- fixture ---------------------------------------------------------------

# The working add-on: two sends, one failure and one reply, the shape the
# proposal measured on real data.
RUNNER = 'runner-a'
RUNNER_NOTE = 'the LinkedIn runner: sends approved comments'
RUNNER_CAP = 20
RUNNER_GAP = 10
RUNNER_SENT_AGOS = ('2 hours', '30 minutes')
RUNNER_FAILED_REASON = 'rate limited by the network, waited an hour'
RUNNER_FAILED_AGO = '3 hours'
RUNNER_REPLY_TS = '2026-12-09 16:40'

# An enabled add-on that has never reported anything.
IMPORTER = 'importer'

# A paused one, with no report either: the empty marker beside the reason and
# the stamp `soc addon --enabled false --reason` recorded, and a MEASURED zero
# of a daily cap beside no gap at all.
PAUSED = 'paused-b'
PAUSED_REASON = 'kept hitting the login wall'
PAUSED_AT = '2026-12-01 10:00:00+00'

INTERACTION_PREFIX = 'li-addons-test-'

# --- probes ----------------------------------------------------------------

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Addons


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()

model_admin = admin.site._registry[Addons]
print(json.dumps({
    'list_display': list(model_admin.list_display),
    'list_filter': list(model_admin.list_filter),
    'search_fields': list(model_admin.search_fields),
    'ordering': list(model_admin.ordering or []),
    'readonly_fields': list(model_admin.readonly_fields),
    'mro': [cls.__name__ for cls in type(model_admin).__mro__],
    'add': model_admin.has_add_permission(request),
    'change': model_admin.has_change_permission(request),
    'delete': model_admin.has_delete_permission(request),
    'view': model_admin.has_view_permission(request),
    'actions': sorted(model_admin.get_actions(request)),
    'columns': {
        name: {
            'description': getattr(column, 'short_description', None),
            'ordering': getattr(column, 'admin_order_field', None),
        }
        for name in model_admin.list_display
        for column in (getattr(model_admin, name, None),)
        if callable(column)
    },
}))
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS,
# which the settings deliberately keep to the two loopback names. It is also
# what makes `response.context` available.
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

OPERATOR = 'addons-tests-operator'

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub(' ', fragment)).strip()


def rows_of(body):
    # Cells only: a row's link carries the model's __str__, so the page text
    # is not evidence that a column exists.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_addons_changelist'))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    # The changelist as a whole, for the claim that it offers no action.
    'action_input': 'name="action"' in body,
    'checkbox': 'name="_selected_action"' in body,
}, ensure_ascii=False))
"""

# Every header the add-ons changelist renders, in rendered order, with its
# sort link followed: `?o=` numbers the columns Django actually rendered.
SORT_EVERY_COLUMN = HTTP_PRELUDE + """
client = operator_client()
url = reverse('admin:social_addons_changelist')
head = client.get(url).content.decode('utf-8').split('<thead>')[1].split('</thead>')[0]

order = []
headers = {}
for header in re.findall(r'<th[^>]*>.*?</th>', head, re.S):
    column = re.search(r'column-(\\w+)', header)
    if column is None:
        continue  # the action checkbox carries no column- class
    link = re.search(r'href="(\\?o=[^"]*)"', header)
    order.append(column.group(1))
    headers[column.group(1)] = {
        'label': text_of(header),
        'sortable': 'sortable' in header.split('>', 1)[0],
        'status': client.get(url + entities.unescape(link.group(1))).status_code if link else None,
    }
print(json.dumps({'order': order, 'headers': headers}, ensure_ascii=False))
"""

# The change page: every readonly row as its field name, label and shown
# value, plus the two facts that make it a view: no Save button, and no
# `<input>`/`<select>`/`<textarea>` inside the model form at all.
RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
from tests._formfields import form_payload

response = operator_client().get(
    reverse('admin:social_addons_change', args=[os.environ['PROBE_ADDON']])
)
body = response.content.decode('utf-8')
fields = {}
for found in re.finditer(
    r'<div class="form-row field-(\\w+)">.*?<label[^>]*>(.*?)</label>'
    r'\\s*<div class="readonly">(.*?)</div>',
    body,
    re.S,
):
    fields[found.group(1)] = {
        'label': text_of(found.group(2)),
        'value': text_of(found.group(3)),
    }
print(json.dumps({
    'status': response.status_code,
    'save_button': 'name="_save"' in body,
    # An input the operator could type into: none may exist on this page.
    'inputs': sorted(form_payload(body, 'addons_form')),
    'fields': fields,
}, ensure_ascii=False))
"""

# One write attempt: add, change or delete, GET or POST, answered as a status.
# A redirect would be a write that went through, so it is reported too.
ADMIN_REQUEST = HTTP_PRELUDE + """
route = os.environ['PROBE_ROUTE']
args = json.loads(os.environ.get('PROBE_ARGS', '[]'))
payload = json.loads(os.environ.get('PROBE_PAYLOAD', 'null'))

client = operator_client()
url = reverse(route, args=args)
response = client.post(url, payload) if payload is not None else client.get(url)
print(json.dumps({
    'status': response.status_code,
    'location': response.headers.get('Location'),
}))
"""

# The statements one add-ons-page request issues: the clock behind the 24h
# window is a fact about the SQL, and a behaviour-level example cannot see it
# — on one host the database's clock and Django's agree.
PAGE_STATEMENTS = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_addons_changelist')
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'statements': [query['sql'] for query in captured.captured_queries],
}, ensure_ascii=False))
"""

# The statements one add-ons-page request costs, after a warm-up request: the
# session and user lookups are the same at both volumes, so what is left to
# vary with the page is the changelist's own work.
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

# How the admin renders one instant, given as ISO 8601: the rendering is the
# admin's own, so a comparison is about WHICH stamp and not about formatting.
# An empty string asks for the empty marker.
DISPLAY_STAMP = HTTP_PRELUDE + """
from django.contrib.admin.utils import display_for_value
from django.utils.dateparse import parse_datetime

stamp = os.environ['PROBE_STAMP']
value = parse_datetime(stamp) if stamp else None
print(json.dumps(display_for_value(value, '-'), ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='addons-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- scratch database lifecycle -------------------------------------------

database = None
interaction_count = 0


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded from schema.sql.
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


def _interaction_id():
    global interaction_count
    interaction_count += 1
    return f'{INTERACTION_PREFIX}{interaction_count:03d}'


def _add_on(name, enabled=True, note=None, disabled_reason=None, disabled_at=None,
            daily_cap=None, min_gap_min=None):
    """Register an add-on; `disabled_*` are what `soc addon --enabled false` writes."""
    database.sql(
        """insert into addons (name, enabled, note, disabled_reason, disabled_at,
                              daily_cap, min_gap_min)
           values (%s, %s, %s, %s, %s, %s, %s)""",
        (name, enabled, note, disabled_reason, disabled_at, daily_cap, min_gap_min),
    )


def _draft(status='sent', body='a comment', sent_ago=None):
    """A draft; `sent_ago` is an interval the DATABASE subtracts (`now() - interval`).

    A hand-set offset, not a Python timestamp: the pane and the gate both
    measure `drafts.sent_at` against the database's own clock, so the seeded
    send stays on the intended side of the 24h line however long the suite
    runs.
    """
    if sent_ago is None:
        return database.sql(
            """insert into drafts (network, kind, status, body)
               values ('linkedin', 'comment', %s, %s) returning id""",
            (status, body),
        )[0]['id']
    return database.sql(
        """insert into drafts (network, kind, status, body, sent_at)
           values ('linkedin', 'comment', %s, %s, now() - %s::interval) returning id""",
        (status, body, sent_ago),
    )[0]['id']


def _out_report(draft_id, addon, ts='2026-12-09 10:00'):
    """The out-interaction `soc sent` writes for `draft_id`, filed by `addon`."""
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, text, draft_id, addon)
           values (%s, %s, 'linkedin', 'out', 'comment', 'sent', %s, %s)""",
        (_interaction_id(), ts, draft_id, addon),
    )


def _in_report(addon, ts, text='a reply to us'):
    """The in-interaction `soc inbound` writes, filed by `addon`."""
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, text, addon)
           values (%s, %s, 'linkedin', 'in', 'reply', %s, %s)""",
        (_interaction_id(), ts, text, addon),
    )


def _failed_attempt(draft_id, addon, reason, failed_ago):
    """What `soc failed` writes: the draft back to `waiting` with the trio."""
    database.sql(
        """update drafts set status = 'waiting', approved_at = null,
                             fail_reason = %s, failed_at = now() - %s::interval,
                             fail_addon = %s
           where id = %s""",
        (reason, failed_ago, addon, draft_id),
    )


def _seed():
    _add_on(
        RUNNER, note=RUNNER_NOTE, daily_cap=RUNNER_CAP, min_gap_min=RUNNER_GAP
    )
    for sent_ago in RUNNER_SENT_AGOS:
        _out_report(_draft(sent_ago=sent_ago), RUNNER)
    _failed_attempt(
        _draft(status='approved'), RUNNER, RUNNER_FAILED_REASON, RUNNER_FAILED_AGO
    )
    _in_report(RUNNER, RUNNER_REPLY_TS)
    _add_on(IMPORTER)
    _add_on(
        PAUSED, enabled=False, disabled_reason=PAUSED_REASON, disabled_at=PAUSED_AT,
        daily_cap=0,
    )


def _addon_row(name):
    rows = database.sql('select * from addons where name = %s', (name,))
    assert len(rows) == 1, f'add-on {name!r} must exist'
    return rows[0]


def _reports(name):
    return database.sql(
        'select id from interactions where addon = %s order by id', (name,)
    )


def _pace(name):
    """The gate's own answer for `name`: `ADDON_PACE_SQL`, run as `soc` runs it.

    Read out of `bin/soc.mjs` rather than retyped, so the reference is the
    constant the hand-out enforces — and so a later edit to it that the pane
    does not follow fails here instead of passing unnoticed. `$1` is the
    parameter `one()` binds there; `%s` is the same parameter as psycopg
    spells it.
    """
    source = SOC_MJS.read_text(encoding='utf-8')
    found = re.search(r'const ADDON_PACE_SQL = `(.*?)`;', source, re.S)
    assert found, 'bin/soc.mjs no longer declares ADDON_PACE_SQL as a template literal'
    statement = found.group(1).replace('$1', '%s')
    rows = database.sql(statement, (name,))
    assert len(rows) == 1, f'ADDON_PACE_SQL must answer one row: {rows}'
    return rows[0]


class Scenario:
    """The rows one example seeds for ONE add-on, removed together afterwards."""

    def __init__(self, case, name, **columns):
        self.name = name
        self.draft_ids = []
        _add_on(name, **columns)
        case.addCleanup(self.remove)

    def sent(self, sent_ago, ts='2026-12-09 10:00', status='sent'):
        draft_id = _draft(status=status, sent_ago=sent_ago)
        self.draft_ids.append(draft_id)
        _out_report(draft_id, self.name, ts)
        return draft_id

    def failed(self, reason, failed_ago):
        draft_id = _draft(status='approved')
        self.draft_ids.append(draft_id)
        _failed_attempt(draft_id, self.name, reason, failed_ago)
        return draft_id

    def reply(self, ts, text='a reply to us'):
        _in_report(self.name, ts, text)

    def remove(self):
        # Referencing rows first: none of the three `REFERENCES` here carries
        # an `ON DELETE`, so the database refuses the other order.
        database.sql('delete from interactions where addon = %s', (self.name,))
        database.sql('delete from drafts where id = any(%s)', (self.draft_ids,))
        database.sql('delete from addons where name = %s', (self.name,))


# --- the metadata half -----------------------------------------------------


class AddonsAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the add-ons admin offers, and what it may not do."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual(
            {key: self.admin[key] for key in ADDONS_LISTING},
            ADDONS_LISTING,
        )

    def test_the_pane_adds_no_filter_and_no_search(self):
        # A registry is a handful of rows the operator scans by name; the
        # default order already puts each one where its name says. Pinned so
        # a filter or a search box does not arrive by accident and widen the
        # page's cost, which claim 11 states absolutely.
        self.assertEqual(self.admin['list_filter'], [])
        self.assertEqual(self.admin['search_fields'], [])

    def test_every_callable_column_carries_its_header_and_sorts_by_its_own_figure(self):
        # A callable column has neither a header nor an ordering unless
        # `@admin.display` gives it both, and the ordering must be its OWN
        # annotation — a column sorting by a neighbour's reads right on one
        # row and wrong on the page.
        self.assertEqual(
            {name: (declared['description'], declared['ordering'])
             for name, declared in self.admin['columns'].items()},
            ADDONS_COLUMNS,
        )

    def test_it_grants_no_add_change_or_delete_and_offers_no_bulk_action(self):
        self.assertEqual(
            {action: self.admin[action] for action in ('add', 'change', 'delete')},
            {'add': False, 'change': False, 'delete': False},
            'a registry write through the admin bypasses `soc addon`, which is '
            'the one writer that keeps the reason, the stamp and the limits '
            'consistent',
        )
        self.assertEqual(
            self.admin['actions'], [], 'no bulk action over the registry either'
        )
        self.assertTrue(
            self.admin['view'], 'the listing and the detail page must still render'
        )

    def test_it_inherits_neither_mixin(self):
        # `EmptyTextIsNullAdmin` guards what a form cleans and this admin
        # builds none; `FrozenPrimaryKeyAdmin` would freeze `name` on a change
        # form that cannot be reached (the view-only exception
        # `tests/test_admin_primary_key_frozen.py` pins by name).
        self.assertNotIn('EmptyTextIsNullAdmin', self.admin['mro'])
        self.assertNotIn('FrozenPrimaryKeyAdmin', self.admin['mro'])


# --- the rendered half -----------------------------------------------------


class AddonsChangelistTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database, read one row's cells."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def changelist(self):
        page = self.probe(RENDER_CHANGELIST)
        self.assertEqual(page['status'], 200, 'the add-ons changelist must render')
        width = len(ADDONS_LISTING['list_display']) + ACTION_CHECKBOX
        for row in page['rows']:
            self.assertEqual(
                len(row),
                width,
                f'an add-ons row has {len(row)} cells, expected {width}: the cell offsets '
                'below would read a neighbouring column',
            )
        return page

    def row_of(self, name):
        rows = [row for row in self.changelist()['rows'] if self.cell(row, 'name') == name]
        self.assertEqual(len(rows), 1, f'expected exactly one row for {name!r}')
        return rows[0]

    def cell(self, row, column):
        return row[ADDONS_LISTING['list_display'].index(column) + ACTION_CHECKBOX]

    def cells(self, row, *columns):
        return tuple(self.cell(row, column) for column in columns)

    def shown(self, stamp):
        """The text the admin renders for one instant (`None` for the marker)."""
        iso = stamp.isoformat() if stamp is not None else ''
        return self.probe(DISPLAY_STAMP, PROBE_STAMP=iso)

    def scenario(self, name, **columns):
        return Scenario(self, name, **columns)


class RegistryRowTest(AddonsChangelistTestCase):
    """Claim 3: a row states its own facts."""

    def test_a_row_states_its_name_state_note_and_limits(self):
        row = self.row_of(RUNNER)
        self.assertEqual(self.cells(row, 'name', 'state'), (RUNNER, 'active'))
        self.assertEqual(self.cell(row, 'note_preview'), RUNNER_NOTE)
        self.assertEqual(
            self.cells(row, 'daily_cap', 'min_gap_min'), (str(RUNNER_CAP), str(RUNNER_GAP))
        )

    def test_a_paused_add_on_reads_paused_and_keeps_its_reason_out_of_the_row(self):
        # The state column says the word the gate uses; WHY it is paused is a
        # sentence that does not fit a scanning cell, and the detail page
        # carries it (claim 12).
        row = self.row_of(PAUSED)
        self.assertEqual(self.cell(row, 'state'), 'paused')
        self.assertNotIn(PAUSED_REASON, ' '.join(row))

    def test_no_note_shows_the_admin_empty_marker(self):
        row = self.row_of(IMPORTER)
        self.assertEqual(
            self.cell(row, 'note_preview'),
            '-',
            '"nothing stored" must not look like "stored and empty"',
        )

    def test_the_two_limits_show_all_three_of_their_states(self):
        # NULL is "no limit of this kind", `0` a measured zero, `n` the
        # ceiling — on both columns, in one column's worth of rendering.
        importer = self.row_of(IMPORTER)
        paused = self.row_of(PAUSED)
        self.assertEqual(self.cells(importer, 'daily_cap', 'min_gap_min'), ('-', '-'))
        self.assertEqual(self.cells(paused, 'daily_cap', 'min_gap_min'), ('0', '-'))
        self.assertEqual(
            self.cells(self.row_of(RUNNER), 'daily_cap', 'min_gap_min'),
            (str(RUNNER_CAP), str(RUNNER_GAP)),
        )
        self.assertNotEqual(
            self.cell(paused, 'daily_cap'),
            self.cell(importer, 'daily_cap'),
            'a cap of 0 and no cap must not render the same: one hands out '
            'nothing, the other everything',
        )

    def test_the_rows_are_ordered_by_name_as_soc_addons_orders_them(self):
        # `soc addons` reads `order by name`; the pane's default order is the
        # same roster, so the two readings of one registry list alike.
        names = [self.cell(row, 'name') for row in self.changelist()['rows']]
        self.assertEqual(names, sorted(names))

    def test_the_headers_are_english_words_that_sort_and_render(self):
        page = self.probe(SORT_EVERY_COLUMN)
        self.assertEqual(
            page['order'],
            ADDONS_LISTING['list_display'],
            'the columns belong in the pinned order',
        )
        for column, (label, _) in ADDONS_COLUMNS.items():
            with self.subTest(column=column):
                header = page['headers'][column]
                # The changelist template applies `capfirst` to every header,
                # so the rendered header is compared case-insensitively: the
                # claim is that it is these English words and not the key.
                self.assertEqual(header['label'].lower(), label)
                self.assertTrue(
                    header['sortable'],
                    f'{column} must be sortable: an unordered figure cannot answer '
                    '"which add-on is failing most?"',
                )
                self.assertEqual(
                    header['status'], 200, f'sorting by {column} must not break the page'
                )


class RegistryFiguresTest(AddonsChangelistTestCase):
    """Claims 4 and 5: what the add-on reported, as the gate itself reads it."""

    def test_the_send_figures_are_the_gates_own_figures(self):
        # `ADDON_PACE_SQL`, run verbatim against the same rows, is the
        # reference: the number the operator reads here is the number `soc
        # approved` compares against `daily_cap`, and the stamp is the one it
        # measures `min_gap_min` back from. Compared with the gate's answer
        # rather than with the pane's own annotation.
        pace = _pace(RUNNER)
        self.assertEqual(pace['sent_24h'], len(RUNNER_SENT_AGOS), 'premise: the fixture')
        row = self.row_of(RUNNER)
        self.assertEqual(self.cell(row, 'sent_24h'), str(pace['sent_24h']))
        self.assertEqual(
            self.cell(row, 'last_sent'),
            self.shown(pace['last_sent_at']),
            "and it must be the NEWEST send's stamp — the older one, another "
            "add-on's, and the empty marker all read differently",
        )

    def test_the_failure_figures_read_the_failed_report(self):
        # `soc failed` writes no row of its own: it stamps the draft and
        # names its author in `drafts.fail_addon`. One attempt, so one — and
        # its stamp, read from the row itself rather than from the pane.
        row = self.row_of(RUNNER)
        self.assertEqual(self.cell(row, 'failed'), '1')
        stamp = database.sql(
            'select failed_at from drafts where fail_addon = %s', (RUNNER,)
        )[0]['failed_at']
        self.assertEqual(self.cell(row, 'last_failed'), self.shown(stamp))

    def test_the_reply_figures_read_the_inbound_report(self):
        # The reply is an `in`-direction interaction attributed to the
        # add-on; `last_reply` is its text `ts` exactly as stored.
        row = self.row_of(RUNNER)
        self.assertEqual(self.cells(row, 'replies', 'last_reply'), ('1', RUNNER_REPLY_TS))


class NoReportsTest(AddonsChangelistTestCase):
    """Claim 6: nothing reported reads as a measurement and as "never"."""

    def test_an_add_on_with_no_report_reads_zero_and_the_empty_marker(self):
        for name in (IMPORTER, PAUSED):
            with self.subTest(add_on=name):
                row = self.row_of(name)
                self.assertEqual(self.cells(row, 'sent_24h', 'failed', 'replies'), ('0', '0', '0'))
                self.assertEqual(
                    self.cells(row, 'last_sent', 'last_failed', 'last_reply'),
                    ('-', '-', '-'),
                    '"never" must read as the admin\'s empty marker, not as a stamp '
                    'and not as another add-on\'s',
                )

    def test_no_figure_leaks_from_the_add_on_that_has_reports(self):
        # The premise that gives the example above its teeth: runner-a's two
        # sends, one failure and one reply ARE on the page, one row away from
        # the two add-ons that must show none of them — so their zeros are a
        # real attribution and not an empty table.
        self.assertEqual(
            self.cells(self.row_of(RUNNER), 'sent_24h', 'failed', 'replies'), ('2', '1', '1')
        )


class SendWindowTest(AddonsChangelistTestCase):
    """Claim 7 and 8: the window, its clock, and whose send it counts."""

    def test_a_send_25_hours_ago_is_outside_the_window_and_still_the_last_send(self):
        scenario = self.scenario('window-straddler')
        hour_old = scenario.sent('1 hour')
        scenario.sent('25 hours')
        row = self.row_of('window-straddler')
        self.assertEqual(
            self.cell(row, 'sent_24h'),
            '1',
            'the figure must count the hour-old send and not the day-old one: '
            'a column with no window reads 2 here',
        )
        # The stamp beside the figure is not windowed: "last sent" is still
        # the last send, and the gate measures its gap back from it. Compared
        # with the gate's own answer and with the hour-old draft's stored
        # instant — the older one, another add-on's, and the empty marker all
        # read differently.
        self.assertEqual(
            self.cell(row, 'last_sent'),
            self.shown(_pace('window-straddler')['last_sent_at']),
        )
        self.assertEqual(self.cell(row, 'last_sent'), self.shown(_sent_at(hour_old)))

    def test_an_add_on_whose_only_send_is_a_day_old_reads_zero_and_that_stamp(self):
        # The other half of the same window: a window applied to `last_sent`
        # too would read the empty marker here, and a pane that said "never"
        # about an add-on that sent yesterday would be lying about the gap.
        scenario = self.scenario('yesterday-only')
        day_old = scenario.sent('25 hours')
        row = self.row_of('yesterday-only')
        self.assertEqual(
            self.cells(row, 'sent_24h', 'last_sent'), ('0', self.shown(_sent_at(day_old)))
        )

    def test_the_window_reads_the_drafts_stamp_and_not_the_text_stamp(self):
        # `interactions.ts` is text holding a UTC-naive stamp; a cast reads it
        # in the SERVER's timezone (the rule `ADDON_PACE_SQL` states and
        # `schema.sql` repeats). The two columns are made to disagree: a draft
        # sent an hour ago whose out-interaction carries last month's text
        # stamp. The pane reads the draft's clock and counts it — a window on
        # the text column reads 0 — and so does the gate.
        scenario = self.scenario('late-report')
        scenario.sent('1 hour', ts='2026-11-01 10:00')
        row = self.row_of('late-report')
        self.assertEqual(self.cell(row, 'sent_24h'), '1')
        self.assertEqual(
            self.cell(row, 'sent_24h'),
            str(_pace('late-report')['sent_24h']),
            'and the gate agrees: the figure is the stamp on the draft, not the text',
        )

    def test_the_window_is_cut_on_the_databases_clock_not_the_django_hosts(self):
        # The gate compares `drafts.sent_at` with the database's `now()`
        # (`ADDON_PACE_SQL`), so the window here must be cut by the same
        # clock: `Now()`, which renders as the statement's own
        # `STATEMENT_TIMESTAMP()`. `timezone.now()` would render as a
        # timestamp literal computed in the web process — indistinguishable
        # in a test, where the two hosts share one clock, and wrong wherever
        # they drift. Read off the SQL the page sent.
        page = self.probe(PAGE_STATEMENTS)
        self.assertEqual(page['status'], 200)
        self.assertTrue(page['statements'], 'the changelist must issue statements')
        sent = [
            statement for statement in page['statements'] if 'sent_24h_total' in statement
        ]
        self.assertEqual(len(sent), 1, f'exactly one statement computes it: {page["statements"]}')
        statement = sent[0]
        self.assertIn(
            'STATEMENT_TIMESTAMP()',
            statement,
            f'the window must be cut by the database\'s own clock: {statement}',
        )
        self.assertNotIn(
            '+00:00',
            statement,
            'the window edge must not be a timestamp computed by Django',
        )

    def test_the_window_joins_the_draft_and_no_text_column(self):
        # The same statement, read for its SHAPE: the figure is counted over
        # `drafts.sent_at` reached through the out-interaction's draft, over
        # the OUT direction alone, and the statement names neither text stamp.
        # A pane that reached the figure through `interactions.ts` or
        # `ledger.at` would carry one. The direction is pinned here rather
        # than by behaviour because no fixture can tell it apart: a reply
        # carries no draft, so the join already drops it — the filter is kept
        # because the gate's own join states it.
        page = self.probe(PAGE_STATEMENTS)
        statement = next(s for s in page['statements'] if 'sent_24h_total' in s)
        window = re.search(
            r'\(SELECT COUNT\(\*\) AS "n" FROM "interactions".*?GROUP BY U\d+\."addon"\)',
            statement,
            re.S,
        )
        self.assertIsNotNone(window, f'the sent_24h subquery must be readable: {statement}')
        self.assertIn('"drafts"', window.group(0))
        self.assertIn('"sent_at"', window.group(0))
        self.assertIn('"direction"', window.group(0))
        self.assertIn("= 'out'", window.group(0))
        for text_stamp in ('"ts"', '"at"', '"ledger"'):
            with self.subTest(column=text_stamp):
                self.assertNotIn(
                    text_stamp, window.group(0), 'a text stamp must not stand in as the clock'
                )

    def test_the_gate_reads_no_status_and_neither_does_the_pane(self):
        # `ADDON_PACE_SQL` filters on the stamp alone, with no `status =
        # 'sent'` — unlike the campaign figures, which count `sent` drafts.
        # A draft that carries a `sent_at` its status does not vouch for
        # therefore counts at the gate, and a pane that filtered it out would
        # under-read the cap by exactly such a row. The reference comparison
        # is the claim; the literal is what makes a mutant that adds the
        # filter fail.
        scenario = self.scenario('stamp-without-status')
        scenario.sent('1 hour', status='waiting')
        row = self.row_of('stamp-without-status')
        self.assertEqual(self.cell(row, 'sent_24h'), '1')
        self.assertEqual(
            self.cell(row, 'sent_24h'), str(_pace('stamp-without-status')['sent_24h'])
        )

    def test_a_reply_is_not_a_send(self):
        # Only the OUT direction counts toward the cap: the gate's join says
        # `i.direction = 'out'`, and one send plus one reply must read 1, not
        # 2. (The join would drop a reply on its own — a reply carries no
        # draft — so this example states the visible fact; the filter itself
        # is pinned on the SQL by the example above.)
        scenario = self.scenario('replied')
        scenario.sent('1 hour')
        scenario.reply('2026-12-09 16:40')
        row = self.row_of('replied')
        self.assertEqual(self.cells(row, 'sent_24h', 'replies'), ('1', '1'))
        self.assertEqual(self.cell(row, 'sent_24h'), str(_pace('replied')['sent_24h']))

    def test_a_send_by_another_add_on_counts_for_neither(self):
        # The fixture's runner-a rows sit on the same page as this add-on's,
        # so an attribution dropped from a subquery reads here.
        scenario = self.scenario('other-runner')
        scenario.sent('1 hour')
        row = self.row_of('other-runner')
        self.assertEqual(self.cells(row, 'sent_24h', 'failed', 'replies'), ('1', '0', '0'))

    def test_a_report_attributed_to_nobody_appears_in_no_figure(self):
        # `addon IS NULL` is the honest reading for every report filed before
        # attribution existed or without the flag, and it belongs to no
        # add-on: it enters none of the figures and it mints no row of its
        # own. The pane's figures therefore fall short of the fleet's by
        # exactly such reports — which is why none of them is a total.
        names = sorted(
            addon['name'] for addon in database.sql('select name from addons')
        )
        nobody = _draft(sent_ago='1 hour')
        _out_report(nobody, None, ts='2026-12-09 10:00')
        # Cleanups run last-registered first, and `interactions.draft_id`
        # carries no `ON DELETE`: the interaction goes before its draft.
        self.addCleanup(database.sql, 'delete from drafts where id = %s', (nobody,))
        self.addCleanup(database.sql, 'delete from interactions where draft_id = %s', (nobody,))
        # Premise: the send really is inside the window, so a figure that
        # reached it would show it.
        self.assertEqual(
            database.sql(
                """select count(*) as n from interactions i join drafts d on d.id = i.draft_id
                   where i.addon is null and i.direction = 'out'
                     and d.sent_at > now() - interval '24 hours'"""
            )[0]['n'],
            1,
        )
        page = self.changelist()
        self.assertEqual(
            sorted(self.cell(row, 'name') for row in page['rows']),
            names,
            'no row may stand for "nobody"',
        )
        for row in page['rows']:
            name = self.cell(row, 'name')
            with self.subTest(add_on=name):
                # The gate cannot see the unattributed row either, so its
                # answer is the number the pane must show: a subquery that
                # reached `addon IS NULL` reads one more here.
                self.assertEqual(self.cell(row, 'sent_24h'), str(_pace(name)['sent_24h']))


class FailureRecordTest(AddonsChangelistTestCase):
    """Claim 9: `failed` is the last attempt's record, not a history."""

    def test_two_attempts_on_one_draft_count_once_and_name_the_newest(self):
        # `soc failed` keeps ONE record per draft — `fail_reason`,
        # `failed_at`, `fail_addon` — and the next report overwrites it. Two
        # attempts on one draft are therefore one failed draft whose reason
        # and stamp are the second's: a history count would read 2.
        scenario = self.scenario('twice-failed')
        draft_id = scenario.failed('the network was down', '5 hours')
        _failed_attempt(draft_id, 'twice-failed', 'rate limited', '20 minutes')
        row = self.row_of('twice-failed')
        self.assertEqual(
            self.cell(row, 'failed'),
            '1',
            'the second attempt replaced the first on the same draft: there is '
            'one record, not two',
        )
        # The stamp is the SECOND attempt's, read off the row itself: an
        # ordering that let the first report stand would still read "5 hours".
        self.assertEqual(self.cell(row, 'last_failed'), self.shown(_failed_at(draft_id)))

    def test_a_failure_is_in_no_window(self):
        # Unlike the send figure, `failed` has no 24h window: a failure is
        # "these came back", and one from a week ago is still a draft that
        # came back until something clears the record — which nothing does.
        scenario = self.scenario('old-failure')
        draft_id = scenario.failed('login wall', '7 days')
        row = self.row_of('old-failure')
        self.assertEqual(self.cell(row, 'failed'), '1')
        self.assertEqual(self.cell(row, 'last_failed'), self.shown(_failed_at(draft_id)))

    def test_with_two_failed_drafts_the_newest_attempt_is_named(self):
        # The record is per DRAFT, so two drafts that both came back are two
        # — and "last failed" is the newer attempt's stamp, the one an
        # operator reading the pane would look for first.
        scenario = self.scenario('twice-on-two')
        scenario.failed('rate limited', '5 hours')
        newest = scenario.failed('the network was down', '20 minutes')
        row = self.row_of('twice-on-two')
        self.assertEqual(self.cell(row, 'failed'), '2')
        self.assertEqual(self.cell(row, 'last_failed'), self.shown(_failed_at(newest)))

    def test_a_record_with_no_stamp_does_not_stand_in_as_the_latest(self):
        # Nothing in this project writes a failure without its stamp, but a
        # hand edit can, and PostgreSQL sorts NULLs FIRST in a descending
        # order: without the explicit NULLS LAST, an unstamped record would
        # stand in as the newest attempt and read "never" beside a real one.
        scenario = self.scenario('unstamped-record')
        stamped = scenario.failed('rate limited', '1 hour')
        unstamped = _draft(status='waiting')
        scenario.draft_ids.append(unstamped)
        database.sql(
            """update drafts set fail_reason = %s, fail_addon = %s
               where id = %s""",
            ('written by hand, no stamp', 'unstamped-record', unstamped),
        )
        row = self.row_of('unstamped-record')
        self.assertEqual(self.cell(row, 'failed'), '2')
        self.assertEqual(
            self.cell(row, 'last_failed'),
            self.shown(_failed_at(stamped)),
            'the stamped attempt is the latest; an unstamped record is not "newer"',
        )

    def test_a_draft_that_failed_and_then_went_out_is_still_counted(self):
        # Nothing clears the record on re-approval or on a later send —
        # `soc sent` sets the status, the stamp and the link and touches
        # nothing else — so one draft is both sent and "last attempt failed":
        # two figures, one draft. The pane reads each where it lives rather
        # than guessing that the later send retired the failure.
        scenario = self.scenario('failed-then-sent')
        draft_id = scenario.failed('rate limited', '4 hours')
        database.sql(
            """update drafts set status = 'sent', sent_at = now() - interval '1 hour'
               where id = %s""",
            (draft_id,),
        )
        _out_report(draft_id, 'failed-then-sent')
        row = self.row_of('failed-then-sent')
        self.assertEqual(self.cells(row, 'sent_24h', 'failed'), ('1', '1'))
        self.assertEqual(self.cell(row, 'last_failed'), self.shown(_failed_at(draft_id)))


class LastReplyAsStoredTest(AddonsChangelistTestCase):
    """Claim 10: `last_reply` is the text stamp, shown as stored."""

    def test_an_approximate_stamp_is_shown_with_its_tilde(self):
        # `interactions.ts` is sometimes approximate (a leading `~`), and the
        # pane shows what is stored rather than tidying it into a date: it is
        # the same text the interactions changelist orders by.
        scenario = self.scenario('approximate')
        scenario.reply('~2026-11-20 08:00')
        row = self.row_of('approximate')
        self.assertEqual(self.cells(row, 'replies', 'last_reply'), ('1', '~2026-11-20 08:00'))

    def test_the_newest_reply_is_the_greatest_text(self):
        # Ordered the way the interactions changelist is (`-ts`): a `Max` over
        # the text column, which is not an instant and is not compared with
        # the two `timestamptz` columns beside it.
        scenario = self.scenario('chatter')
        scenario.reply('2026-12-01 09:30')
        scenario.reply('2026-12-03 18:00')
        scenario.reply('2026-12-02 12:00')
        row = self.row_of('chatter')
        self.assertEqual(self.cells(row, 'replies', 'last_reply'), ('3', '2026-12-03 18:00'))


class AddonsCostTest(AddonsChangelistTestCase):
    """Claim 11: six figures ride one query, whatever the page holds."""

    def test_the_pane_costs_the_same_statements_at_a_page_of_add_ons(self):
        # 5 is what the page costs at any volume — the session, the user, the
        # count, the count again and the page — and it is stated absolutely
        # as well as compared, because a slice that paid for its own lookups
        # would show the same before/after equality one statement higher.
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        self.assertEqual(
            before['queries'],
            5,
            'the add-ons changelist must cost the five statements a page of '
            'rows costs with nothing to resolve, the six figures riding the '
            'main query',
        )
        for index in range(8):
            scenario = self.scenario(f'bulk-{index}')
            scenario.sent('2 hours')
            scenario.failed('rate limited', '1 hour')
            scenario.reply('2026-12-09 16:40')

        after = self.probe(QUERY_COUNT)
        self.assertEqual(after['status'], 200)
        self.assertGreater(
            after['rows'],
            before['rows'],
            'the page must really hold more add-ons, or an equal count says nothing',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'the add-ons changelist grew a query per row: {before["queries"]} → '
            f'{after["queries"]}',
        )


class AddonsDetailPageTest(AddonsChangelistTestCase):
    """Claim 12: the detail page explains a pause, and nothing writes."""

    def render(self, name):
        page = self.probe(RENDER_CHANGE_PAGE, PROBE_ADDON=name)
        self.assertEqual(page['status'], 200, f'the {name} detail page must render')
        return page

    def value(self, page, field):
        self.assertIn(field, page['fields'], f'{field} must be laid out on the page')
        return page['fields'][field]['value']

    def test_a_paused_add_on_shows_why_and_since_when(self):
        page = self.render(PAUSED)
        self.assertEqual(self.value(page, 'disabled_reason'), PAUSED_REASON)
        self.assertEqual(self.value(page, 'disabled_at'), self.shown(_as_stamp(PAUSED_AT)))
        self.assertEqual(self.value(page, 'name'), PAUSED)

    def test_the_detail_page_shows_the_whole_row(self):
        # The note in full (the changelist carries a preview), both limits in
        # their three states, and the registered stamp — which `editable=False`
        # takes out of the default fieldsets and `readonly_fields` puts back.
        page = self.render(RUNNER)
        self.assertEqual(self.value(page, 'note'), RUNNER_NOTE)
        self.assertEqual(self.value(page, 'daily_cap'), str(RUNNER_CAP))
        self.assertEqual(self.value(page, 'min_gap_min'), str(RUNNER_GAP))
        created = self.shown(_addon_row(RUNNER)['created_at'])
        self.assertEqual(self.value(page, 'created_at'), created)

    def test_the_last_failure_is_shown_in_full(self):
        # The changelist's `last_failed` is a stamp; the reason is a sentence,
        # and it is shown whole rather than previewed — `soc failed` stores
        # whatever the add-on said and that sentence is what explains a
        # paused add-on.
        page = self.render(RUNNER)
        self.assertEqual(self.value(page, 'last_failure'), RUNNER_FAILED_REASON)

    def test_the_empty_marker_stands_in_for_no_failure_and_no_pause(self):
        page = self.render(IMPORTER)
        for field in ('disabled_reason', 'disabled_at', 'last_failure'):
            with self.subTest(field=field):
                self.assertEqual(
                    self.value(page, field),
                    '-',
                    '"never" must read as the empty marker — a readonly METHOD that '
                    'returned None would render the word "None"',
                )

    def test_the_page_offers_no_input_and_no_save_button(self):
        for name in (RUNNER, PAUSED):
            with self.subTest(add_on=name):
                page = self.render(name)
                self.assertFalse(
                    page['save_button'], 'a view-only page must offer nothing to save'
                )
                self.assertEqual(
                    page['inputs'],
                    ['csrfmiddlewaretoken'],
                    'the model form must hold nothing an operator could type into: '
                    f'{page["inputs"]}',
                )

    def test_every_write_door_is_refused_and_writes_nothing(self):
        before = {name: _addon_row(name) for name in (RUNNER, PAUSED)}
        reports_before = {name: _reports(name) for name in (RUNNER, PAUSED)}
        attempts = (
            ('add', 'admin:social_addons_add', [], {'name': 'smuggled', 'enabled': 'on'}),
            ('change', 'admin:social_addons_change', [PAUSED], {'enabled': 'on'}),
            ('delete', 'admin:social_addons_delete', [PAUSED], {'post': 'yes'}),
        )
        for what, route, args, payload in attempts:
            with self.subTest(door=what):
                result = self.probe(
                    ADMIN_REQUEST,
                    PROBE_ROUTE=route,
                    PROBE_ARGS=json.dumps(args),
                    PROBE_PAYLOAD=json.dumps(payload),
                )
                self.assertEqual(
                    result['status'],
                    403,
                    f'the {what} door must be refused outright, not redirected or rendered',
                )
        for name in (RUNNER, PAUSED):
            self.assertEqual(_addon_row(name), before[name], f'{name} must be unchanged')
            self.assertEqual(_reports(name), reports_before[name])
        self.assertEqual(
            database.sql('select name from addons where name = %s', ('smuggled',)),
            [],
            'the refused add must have written no row',
        )

    def test_the_changelist_offers_no_bulk_action(self):
        # `get_actions` empties with the delete permission, so the page
        # renders no action form at all — and a POST naming the stock bulk
        # delete anyway finds no action to run and leaves the row alone.
        page = self.changelist()
        self.assertFalse(page['action_input'], 'no action selector over the registry')
        self.assertFalse(page['checkbox'], 'no row checkbox to select one with')
        before = _addon_row(PAUSED)
        result = self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE='admin:social_addons_changelist',
            PROBE_PAYLOAD=json.dumps(
                {'action': 'delete_selected', '_selected_action': [PAUSED], 'post': 'yes'}
            ),
        )
        self.assertEqual(result['status'], 200, 'no action to run: the page simply re-renders')
        self.assertEqual(_addon_row(PAUSED), before, 'the add-on must survive')


# --- helpers used by the rendered examples ---------------------------------


def _sent_at(draft_id):
    """A seeded draft's stored `sent_at`, the instant the pane must show.

    Read off the row rather than recomputed as `now() - interval`: the seed
    evaluated that expression at INSERT time, and the same expression read
    later names an instant a few seconds on — enough to cross a minute and
    render differently. The row's own value is the instant, exactly.
    """
    rows = database.sql('select sent_at from drafts where id = %s', (draft_id,))
    return rows[0]['sent_at']


def _failed_at(draft_id):
    """A seeded draft's stored `failed_at`, for the same reason as `_sent_at`."""
    rows = database.sql('select failed_at from drafts where id = %s', (draft_id,))
    return rows[0]['failed_at']


def _as_stamp(text):
    """A stamp written into a fixture as text (`disabled_at`), as a datetime."""
    return database.sql('select %s::timestamptz as stamp', (text,))[0]['stamp']


if __name__ == '__main__':
    unittest.main()
