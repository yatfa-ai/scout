"""The campaign spine on the ops surface: a pane of its own, a column on drafts, and
how much work each campaign holds.

`campaigns` is the first table this project added after adopting the `social`
database. Three writers create a campaign: the admin's add form, `soc
campaign`'s upsert (which creates a campaign on the first use of a new name)
and `bin/import.mjs`, reinstating exported rows on restore. `social/queue.py`
writes status, body and skip reason only, `DraftsAdmin` is view-only, and
`soc add --campaign <id>` creates nothing, it *names* a campaign that exists.
So the campaigns changelist and its add form are the whole of the campaign ops
surface (knowledge scout-3 decision 3), and the question the spine exists to
answer — "which campaign is this draft part of?" — is answered on the drafts
changelist.

Twelve claims, each the behaviour rather than a configuration tuple:

  1. the campaigns changelist renders a campaign's own columns, and its
     `status` filter narrows to one lifecycle state — the operator's way to
     put a finished campaign out of sight without deleting it;
  2. the drafts changelist shows which campaign a draft belongs to, and its
     `campaign` filter narrows the queue to one campaign;
  3. deleting a campaign a draft still names is REFUSED with the draft named,
     not answered with Django's bare `Server Error (500)`. `drafts.campaign_id`
     carries no `ON DELETE` in `schema.sql`, exactly like the six keys before
     it, and `Drafts.campaign` is `models.PROTECT` for the same reason —
     scout-77's defect class, one column later;
  4. an emptied `purpose` stores NULL rather than `''`, because `purpose` is
     the campaign's one nullable text column and `CampaignsAdmin` is a write
     surface;
  5. each row states how much work the campaign holds — total drafts, drafts
     awaiting a human decision (`status = 'waiting'`) and drafts sent — and
     counts only that campaign's own drafts. Those are annotated figures, so
     they are the kind of column a green cost guard says nothing about:
     `tests/test_admin_read_surface.py::NoQueryPerRowTest` already pins the
     campaigns page's query count, and a column answering the wrong question
     passes it;
  6. the two sending-policy fields are on the change form, a negative or
     non-numeric limit is refused as a FORM error (so the database's CHECK is
     never reached as an `IntegrityError` page), and a blank stores NULL
     rather than `0` — the three states the two columns are built on;
  7. the same two limits are COLUMNS on the pane, beside a rolling 24h send
     count and the last send's stamp: a cap of `0` reads `0` while no limit
     reads the admin's empty marker; the 24h figure counts only `sent` drafts
     inside the window (the lifetime `Sent` counts all of them), and the
     window is cut on the database's clock; 'last sent' is the newest `sent`
     draft's stamp, or the empty marker for a campaign that never sent; and
     the whole set costs no query per campaign — the same one-join claim as
     the progress figures, re-measured because these two ride a filtered
     aggregate;
  8. each row states how many distinct PEOPLE were contacted in it (a SENT draft
     or an outbound message naming it) and how many of them have an inbound
     interaction that names the campaign or none (`_replied_in`; a reply naming
     another campaign does not count) — counted once per person however many drafts, messages and
     replies there are, never for a draft that has not gone out,
     and at a cost that does not grow with the page;
  9. a `needs a reply` column states, per campaign, how many of those people are
     waiting on us (their message is the latest and no open draft of ours is
     addressed to them), and a positive figure links to the People changelist at
     `?campaign=<id>&turn=me`, whose row count equals it; `people contacted`
     links to `?campaign=<id>` the same way and `people replied` stays plain;
 10. the People changelist's `campaign` filter keeps exactly the people addressed
     by a SENT draft of that campaign or an outbound message that names it,
     and an unknown value narrows nothing (slice 24 adds the message half; see
     `CampaignImportedContactsTest`);
 11. `ramp (days)` and `cap now` are columns beside `daily cap`: `cap now` is the
     cap `soc approved` applies today (`daily_cap` stepped up in 24h days from the
     campaign's first SENT draft, on the database's clock; no ramp reads the cap
     itself, no cap reads the empty marker, a cap of 0 reads 0), the rule living
     once in `social/campaign_cap.py` (`CampaignCapRuleTest` is its pure half);
 12. the campaign's send window (`send_tz`, `send_from_hour`, `send_until_hour`,
     `send_days`) is on the change form and in a `send window` column: a zone the
     database does not know, hours without a zone or without each other, and from
     >= until are FORM errors, an empty day selection stores NULL (never `'{}'`,
     which would make the campaign never send), and an unedited save leaves a
     window-less campaign window-less (`CampaignSendWindowTest`).

Claim 4 is asserted here on the rendered form, and `campaigns.purpose` is also
in the whole-set census of `tests/test_admin_empty_text_is_null.py`, which is
what catches the *next* nullable column rather than this one.

Two halves, the convention of the sibling modules:

  1. metadata, no database — the listing, the preview column's header and
     ordering, and which mixins the admin inherits, read out of
     `admin.site._registry` in a probe subprocess (`django.setup()` needs no
     Postgres). `FrozenPrimaryKeyAdmin` is deliberately absent: its
     discriminator is `pk.formfield() is None`, which is true of a
     `BigAutoField`, so on a surrogate key it is a no-op (that half is pinned
     in `tests/test_admin_primary_key_frozen.py`, where the whole key census
     lives).
  2. rendered pages and writes, against a scratch database built from
     `schema.sql` by `tests/_db.py`.

⚠️ Claims about CONTENT are asserted on extracted CELLS, never on the page
text: a changelist row carries the model's `__str__` in its checkbox's
`aria-label`, so grepping the HTML for a campaign's name returns true while the
name sits in no visible column — the same false pass
`tests/test_admin_read_surface.py` is built to rule out. Each row's width is
checked against `list_display` first, because a cell is addressed by its column
index plus the action-checkbox offset.

With no reachable Postgres the second half skips honestly and the suite stays
green, exactly as in `tests/test_queue_transitions.py`.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_campaigns_test_{os.getpid()}'

OPERATOR = 'campaign-tests-operator'

# --- what the admin must offer ---------------------------------------------

# Pinned whole rather than by membership, the convention of
# `tests/test_admin_read_surface.py`: losing a column is as much a regression
# as never adding one.
CAMPAIGNS_LISTING = {
    'list_display': [
        'id',
        'name',
        'status',
        'purpose_preview',
        'draft_count',
        'awaiting_decision_count',
        'sent_count',
        'skipped_count',
        'people_contacted',
        'people_replied',
        'people_needing_reply',
        'daily_cap',
        'ramp_days',
        'cap_now',
        'min_gap_min',
        'send_window',
        'sent_24h',
        'last_sent',
        'created_at',
    ],
    'list_filter': ['status'],
    'search_fields': ['name', 'purpose'],
    'ordering': ['-created_at'],
}

# Django renders the action checkbox as a row's first cell on any changelist
# that offers an action, and `CampaignsAdmin` offers the bulk delete.
ACTION_CHECKBOX = 1

# `DraftsAdmin` offers none — dropping its delete permission empties
# `get_actions` — so a drafts row is one cell narrower.
DRAFTS_LIST_DISPLAY = [
    'id', 'network', 'kind', 'status', 'campaign', 'target_person', 'created_at', 'sent_at',
    'last_failure', 'rejection_reason',
]
DRAFTS_ACTION_CHECKBOX = 0

# --- fixture ---------------------------------------------------------------

# The campaign under test: two drafts name it, so deleting it must be refused
# and the campaign filter has something to narrow to.
LIVE_CAMPAIGN = 'Design partners, December'
LIVE_PURPOSE = 'find five teams that live in approvals'

# A second campaign, `paused`: the status filter is only a real claim with a
# row on each side of it.
PAUSED_CAMPAIGN = 'Conference follow-ups'
PAUSED_PURPOSE = None

PERSON = 'li:anna'
PERSON_NAME = 'Anna Petrova'

# Two drafts in the live campaign and one in none: `drafts.campaign_id` is
# nullable, so the empty marker is part of the rendering.
IN_CAMPAIGN_BODIES = (
    'a comment on their post about approvals',
    'a connection request with a note',
)
WITHOUT_CAMPAIGN_BODY = 'a draft written before campaigns existed'

# A third campaign, seeded by the progress examples alone (the pane and drafts
# examples above read the two-campaign fixture), holding one draft in each
# status the schema allows plus a second `waiting` and two more `sent`. The
# three figures it must show are distinct numbers, so a column reading a
# neighbour's annotation — or losing its `filter=` and collapsing into the
# total — reads wrong rather than coincidentally right.
PROGRESS_CAMPAIGN = 'Webinar invitations'
PROGRESS_DRAFT_STATUSES = (
    'draft',
    'waiting',
    'waiting',
    'approved',
    'sent',
    'sent',
    'sent',
    'skipped',
)
PROGRESS_TOTAL = len(PROGRESS_DRAFT_STATUSES)  # 8
PROGRESS_WAITING = PROGRESS_DRAFT_STATUSES.count('waiting')  # 2
PROGRESS_APPROVED = PROGRESS_DRAFT_STATUSES.count('approved')  # 1
PROGRESS_SENT = PROGRESS_DRAFT_STATUSES.count('sent')  # 3

# The three figures, in the order `list_display` renders them.
PROGRESS_COLUMNS = ('draft_count', 'awaiting_decision_count', 'sent_count')

# The People changelist's columns, for reading its rows by cell. The metadata of
# that changelist is pinned in `tests/test_admin_whose_turn.py`; this module only
# follows the links the campaigns pane draws into it.
PEOPLE_COLUMNS = [
    'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status', 'turn', 'last_sent',
    'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state', 'created_at',
    'addon_name',
]

# --- probes ----------------------------------------------------------------

READ_ADMIN = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Campaigns

model_admin = admin.site._registry[Campaigns]
column = getattr(model_admin, 'purpose_preview')
print(json.dumps({
    'list_display': list(model_admin.list_display),
    'list_filter': list(model_admin.list_filter),
    'search_fields': list(model_admin.search_fields),
    'ordering': list(model_admin.ordering or []),
    'mro': [cls.__name__ for cls in type(model_admin).__mro__],
    'purpose_preview': {
        'description': getattr(column, 'short_description', None),
        'ordering': getattr(column, 'admin_order_field', None),
    },
    'sent_24h': {
        'description': getattr(model_admin.sent_24h, 'short_description', None),
        'ordering': getattr(model_admin.sent_24h, 'admin_order_field', None),
    },
    'last_sent': {
        'description': getattr(model_admin.last_sent, 'short_description', None),
        'ordering': getattr(model_admin.last_sent, 'admin_order_field', None),
    },
    'people_contacted': {
        'description': getattr(model_admin.people_contacted, 'short_description', None),
        'ordering': getattr(model_admin.people_contacted, 'admin_order_field', None),
    },
    'people_replied': {
        'description': getattr(model_admin.people_replied, 'short_description', None),
        'ordering': getattr(model_admin.people_replied, 'admin_order_field', None),
    },
    'people_needing_reply': {
        'description': getattr(model_admin.people_needing_reply, 'short_description', None),
        'ordering': getattr(model_admin.people_needing_reply, 'admin_order_field', None),
    },
    'cap_now': {
        'description': getattr(model_admin.cap_now, 'short_description', None),
        'ordering': getattr(model_admin.cap_now, 'admin_order_field', None),
    },
    'send_window': {
        'description': getattr(model_admin.send_window, 'short_description', None),
        'ordering': getattr(model_admin.send_window, 'admin_order_field', None),
    },
}))
"""

# The four send-window fields as the model declares them: the column each maps,
# whether it admits NULL and BLANK, and which range validators it carries (the
# form's half of the database's CHECKs).
READ_SEND_WINDOW_FIELDS = """
import json
import django
django.setup()
from django.contrib.postgres.fields import ArrayField
from social.models import Campaigns

out = {}
for name in ('send_tz', 'send_from_hour', 'send_until_hour', 'send_days'):
    field = Campaigns._meta.get_field(name)
    out[name] = {
        'db_column': field.column,
        'null': field.null,
        'blank': field.blank,
        'default': field.has_default(),
        'type': type(field).__name__,
        'base': type(field.base_field).__name__ if isinstance(field, ArrayField) else None,
        'validators': sorted(
            [type(v).__name__, v.limit_value] for v in field.validators
            if hasattr(v, 'limit_value')
        ),
    }
print(json.dumps(out))
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS,
# which the settings deliberately keep to the two loopback names. It is also
# what makes `response.context` available, so the delete page's obstacle list
# can be read structurally instead of grepped out of the page.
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

from tests._formfields import form_payload

OPERATOR = 'campaign-tests-operator'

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
    # Cells only. A row's checkbox carries the model's __str__ in its
    # aria-label, so the page text is not evidence that a column exists.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def context_list(response, key):
    # None when the response rendered no such context (a redirect has none).
    try:
        value = response.context[key]
    except (KeyError, TypeError, AttributeError):
        return None
    return [str(item) for item in (value or [])]
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_%s_changelist' % os.environ['PROBE_MODEL'])
    + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
}, ensure_ascii=False))
"""

# Every header the campaigns changelist renders, in rendered order, with its
# sort link followed. Read off the page rather than built from a column index:
# `?o=` numbers the columns Django actually rendered, which includes the action
# checkbox, so a hand-built index would be a second guess at the offset this
# module already keeps in one place.
SORT_EVERY_COLUMN = HTTP_PRELUDE + """
client = operator_client()
url = reverse('admin:social_campaigns_changelist')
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

# The statements one campaigns-page request costs, after a warm-up request:
# the session and user lookups are the same at both volumes, so what is left
# to vary with the page is the changelist's own work. `NoQueryPerRowTest` in
# `tests/test_admin_read_surface.py` makes the same comparison for its seven
# changelists; this one states the absolute count too, because the sending
# columns are a *filtered* aggregate and must ride the join already paid for.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_campaigns_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': len(rows_of(response.content.decode('utf-8'))),
}, ensure_ascii=False))
"""

# The anchors one campaigns row carries in its three people cells, as the
# operator clicks them: the cell text alone cannot say where a figure leads.
FIGURE_LINKS = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_campaigns_changelist'))
body = response.content.decode('utf-8')
table = body.split('<tbody>')[1].split('</tbody>')[0]
out = {}
for row in ROW.findall(table):
    name = re.search(r'<td class="field-name">(.*?)</td>', row, re.S)
    links = {}
    for column in ('skipped_count', 'people_contacted', 'people_replied', 'people_needing_reply'):
        cell = re.search(r'<td class="field-%s">(.*?)</td>' % column, row, re.S)
        links[column] = [entities.unescape(h) for h in re.findall(r'href="([^"]*)"', cell.group(1))]
    out[text_of(name.group(1))] = links
print(json.dumps(out, ensure_ascii=False))
"""

# The header and sort field of the slice-26 columns, read off the admin objects.
READ_SKIPPED_COLUMNS = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Campaigns, Drafts

campaigns = admin.site._registry[Campaigns].skipped_count
drafts = admin.site._registry[Drafts].rejection_reason
print(json.dumps({
    'campaigns': [campaigns.short_description, campaigns.admin_order_field],
    'drafts': [drafts.short_description, drafts.admin_order_field],
}))
"""

# The People sidebar's `campaign` section, read off the rendered page: each
# choice's label, link and whether the sidebar marks it as the active one.
FILTER_SIDEBAR = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_people_changelist') + os.environ['PROBE_QUERY']
)
body = response.content.decode('utf-8')
choices = []
for title, section in re.findall(
    r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', body, re.S
):
    if title != 'campaign':
        continue
    for attrs, item in re.findall(r'<li([^>]*)>(.*?)</li>', section, re.S):
        link = re.search(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', item, re.S)
        choices.append({
            'label': text_of(link.group(2)),
            'href': entities.unescape(link.group(1)),
            'selected': 'selected' in attrs,
        })
print(json.dumps({'status': response.status_code, 'choices': choices}, ensure_ascii=False))
"""

# The text the 'last sent' cell must read for one campaign: the newest
# `sent_at` among that campaign's `sent` drafts, rendered the way the admin
# renders a datetime. Derived from `drafts` by its own query — never from the
# annotation under test — so the page cell is compared with the instant the
# column claims to show, and not with itself; the rendering is the admin's own
# so the comparison is about WHICH stamp, not about date formatting.
NEWEST_SENT_STAMP = HTTP_PRELUDE + """
from django.contrib.admin.utils import display_for_value
from django.db.models import Max
from social.models import Drafts

newest = Drafts.objects.filter(
    campaign_id=int(os.environ['PROBE_CAMPAIGN']), status='sent'
).aggregate(newest=Max('sent_at'))['newest']
print(json.dumps(display_for_value(newest, '-'), ensure_ascii=False))
"""

# Every statement one campaigns-page request issues, verbatim as the driver
# sent it: the clock behind the 24h window is a fact about the SQL, and a
# behaviour-level example cannot see it — on one host the database's clock and
# Django's agree.
PAGE_STATEMENTS = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_campaigns_changelist')
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'statements': [query['sql'] for query in captured.captured_queries],
}, ensure_ascii=False))
"""

# One admin request, GET or POST. An IntegrityError is caught and reported as
# the 500 it is on the surface, so a `DO_NOTHING` key fails with a readable
# message rather than a subprocess traceback.
ADMIN_REQUEST = HTTP_PRELUDE + """
route = os.environ['PROBE_ROUTE']
args = json.loads(os.environ.get('PROBE_ARGS', '[]'))
payload = json.loads(os.environ.get('PROBE_PAYLOAD', 'null'))

url = reverse(route, args=args)
client = operator_client()
try:
    response = client.post(url, payload) if payload is not None else client.get(url)
except Exception as error:
    print(json.dumps({
        'status': 500,
        'exception': f'{type(error).__name__}: {error}',
        'confirm_button': None,
        'protected': None,
    }))
else:
    body = response.content.decode('utf-8')
    print(json.dumps({
        'status': response.status_code,
        'exception': None,
        # The confirm button itself, read out of the rendered page: a
        # page-level grep for the refusal's wording is not evidence.
        'confirm_button': 'name="post"' in body,
        'protected': context_list(response, 'protected'),
    }, ensure_ascii=False))
"""

# Render the change form, put `overrides` back into what it rendered, submit:
# what a browser sends, rather than a hand-built payload that would prove
# nothing about what the page offered (`tests/_formfields.py`).
RENDER_AND_POST = HTTP_PRELUDE + """
args = json.loads(os.environ['PROBE_ARGS'])
overrides = json.loads(os.environ['PROBE_OVERRIDES'])

client = operator_client()
url = reverse(os.environ['PROBE_ROUTE'], args=args)
page = client.get(url)
rendered = form_payload(page.content.decode('utf-8'), 'campaigns_form')

payload = dict(rendered)
payload.update(overrides)
# A browser sends the name of the button the operator clicked, and no other.
payload['_save'] = 'Save'
response = client.post(url, payload)
print(json.dumps({
    'get_status': page.status_code,
    'rendered_fields': list(rendered),
    'status': response.status_code,
}, ensure_ascii=False))
"""

# The same submission, reporting the page's own complaints. A refused admin
# save is a 200 with the form re-rendered, not an error status, so the error
# text is what tells a refusal from a save — and here it is the claim: the
# sending limits must be refused as FORM errors, never reach the database's
# CHECK as an `IntegrityError` page.
RENDER_AND_POST_ERRORS = HTTP_PRELUDE + """
ERRORLIST = re.compile(r'<ul class="errorlist[^"]*"[^>]*>(.*?)</ul>', re.S)
ITEM = re.compile(r'<li[^>]*>(.*?)</li>', re.S)


def errors_of(body):
    out = []
    for block in ERRORLIST.findall(body):
        for item in ITEM.findall(block):
            text = ' '.join(TAG.sub(' ', item).split())
            if text:
                out.append(text)
    return out


args = json.loads(os.environ['PROBE_ARGS'])
overrides = json.loads(os.environ['PROBE_OVERRIDES'])

client = operator_client()
url = reverse(os.environ['PROBE_ROUTE'], args=args)
page = client.get(url)
rendered = form_payload(page.content.decode('utf-8'), 'campaigns_form')

payload = dict(rendered)
payload.update(overrides)
# A browser sends nothing for a checkbox the operator unticked; `drop` is how a
# test unticks one that the page rendered ticked.
for key in json.loads(os.environ.get('PROBE_DROP', '[]')):
    payload.pop(key, None)
payload['_save'] = 'Save'
response = client.post(url, payload)
print(json.dumps({
    'get_status': page.status_code,
    'rendered_fields': list(rendered),
    'rendered': rendered,
    'status': response.status_code,
    'errors': errors_of(response.content.decode('utf-8')) if response.status_code == 200 else [],
}, ensure_ascii=False))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='campaign-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# --- scratch database lifecycle -------------------------------------------

database = None
live_id = None
paused_id = None
draft_ids = []
free_draft_id = None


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


def _seed():
    global live_id, paused_id, free_draft_id
    database.sql(
        'insert into people (id, name, network) values (%s, %s, %s)',
        (PERSON, PERSON_NAME, 'linkedin'),
    )
    live_id = database.sql(
        'insert into campaigns (name, purpose) values (%s, %s) returning id',
        (LIVE_CAMPAIGN, LIVE_PURPOSE),
    )[0]['id']
    paused_id = database.sql(
        """insert into campaigns (name, purpose, status)
           values (%s, %s, 'paused') returning id""",
        (PAUSED_CAMPAIGN, PAUSED_PURPOSE),
    )[0]['id']
    for body in IN_CAMPAIGN_BODIES:
        draft_ids.append(
            database.sql(
                """insert into drafts (network, kind, status, target_person, campaign_id, body)
                   values ('linkedin', 'comment', 'waiting', %s, %s, %s) returning id""",
                (PERSON, live_id, body),
            )[0]['id']
        )
    free_draft_id = database.sql(
        """insert into drafts (network, kind, status, body)
           values ('linkedin', 'post', 'waiting', %s) returning id""",
        (WITHOUT_CAMPAIGN_BODY,),
    )[0]['id']


def _campaign(campaign_id):
    rows = database.sql('select * from campaigns where id = %s', (campaign_id,))
    assert len(rows) == 1, f'campaign {campaign_id} must exist'
    return rows[0]


# --- the metadata half -----------------------------------------------------


class CampaignsAdminIsRegisteredTest(unittest.TestCase):
    """No database: what the campaigns admin offers, and what it inherits."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admin = json.loads(result.stdout)

    def test_the_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual(
            {key: self.admin[key] for key in CAMPAIGNS_LISTING},
            CAMPAIGNS_LISTING,
        )

    def test_the_purpose_column_carries_a_header_and_sorts_by_its_column(self):
        # It is an admin callable (`_preview` of a free-text column), so it
        # has neither unless the display decorator gives it both.
        self.assertEqual(self.admin['purpose_preview']['description'], 'purpose')
        self.assertEqual(self.admin['purpose_preview']['ordering'], 'purpose')

    def test_the_rolling_figures_carry_headers_and_sort_by_their_annotations(self):
        # A callable column has neither unless `@admin.display` gives it both,
        # and the ordering must name the annotation rather than a neighbour:
        # sorting 'last sent' by `sent_24h_total` would order campaigns by how
        # much they sent, not by when.
        for column, label, ordering in (
            ('sent_24h', 'sent, last 24h', 'sent_24h_total'),
            ('last_sent', 'last sent', 'last_sent_at'),
        ):
            with self.subTest(column=column):
                self.assertEqual(self.admin[column]['description'], label)
                self.assertEqual(
                    self.admin[column]['ordering'],
                    ordering,
                    f'{column} must sort by its own annotation',
                )

    def test_the_cap_now_column_carries_an_english_header_and_is_not_sortable(self):
        # A callable column has no header unless `@admin.display` gives it one,
        # and sorting it is out of scope for this slice: an `ordering` naming
        # a neighbouring annotation would sort by the wrong thing silently.
        self.assertEqual(self.admin['cap_now']['description'], 'cap now')
        self.assertIsNone(self.admin['cap_now']['ordering'])

    def test_the_reply_figures_carry_headers_and_sort_by_their_own_annotations(self):
        # Sorting 'people replied' by `contacted_total` would order campaigns by
        # how many people they wrote to, not by how many answered.
        for column, label, ordering in (
            ('people_contacted', 'people contacted', 'contacted_total'),
            ('people_replied', 'people replied', 'replied_total'),
            ('people_needing_reply', 'needs a reply', 'awaiting_reply_total'),
        ):
            with self.subTest(column=column):
                self.assertEqual(self.admin[column]['description'], label)
                self.assertEqual(self.admin[column]['ordering'], ordering)

    def test_the_send_window_column_has_a_header_and_is_not_sortable(self):
        # Sorting by a neighbouring annotation would order campaigns by the
        # wrong thing silently, and a window is a state, not a number.
        self.assertEqual(self.admin['send_window']['description'], 'send window')
        self.assertIsNone(self.admin['send_window']['ordering'])

    def test_the_four_send_window_fields_are_declared_like_their_columns(self):
        result = run_probe(
            READ_SEND_WINDOW_FIELDS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        fields = json.loads(result.stdout)
        for name, type_name, validators in (
            ('send_tz', 'TextField', []),
            ('send_from_hour', 'IntegerField', [['MaxValueValidator', 23], ['MinValueValidator', 0]]),
            ('send_until_hour', 'IntegerField', [['MaxValueValidator', 24], ['MinValueValidator', 1]]),
            ('send_days', 'ArrayField', []),
        ):
            with self.subTest(field=name):
                field = fields[name]
                self.assertEqual(field['db_column'], name)
                self.assertEqual(field['type'], type_name)
                self.assertTrue(field['null'], 'NULL is "no rule": the column has no default')
                self.assertTrue(field['blank'], 'a blank form value must be accepted')
                self.assertFalse(field['default'], 'a default would invent a rule')
                self.assertEqual(field['validators'], validators)
        self.assertEqual(fields['send_days']['base'], 'TextField')

    def test_it_inherits_the_empty_text_guard_and_not_the_frozen_key_one(self):
        # `purpose` is nullable, so an emptied textarea must store NULL; the
        # key is a `bigserial` that reaches no form, so there is nothing for
        # `FrozenPrimaryKeyAdmin` to freeze and inheriting it would only
        # suggest otherwise.
        self.assertIn('EmptyTextIsNullAdmin', self.admin['mro'])
        self.assertNotIn('FrozenPrimaryKeyAdmin', self.admin['mro'])


# --- the rendered half -----------------------------------------------------


class CampaignChangelistTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def changelist(self, model, query='', width=None):
        page = self.probe(RENDER_CHANGELIST, PROBE_MODEL=model, PROBE_QUERY=query)
        self.assertEqual(page['status'], 200, f'the {model} changelist must render')
        for row in page['rows']:
            self.assertEqual(
                len(row),
                width,
                f'{model} row has {len(row)} cells, expected {width}: the cell offsets '
                f'below would read a neighbouring column',
            )
        return page['rows']

    def campaign_rows(self, query=''):
        return self.changelist(
            'campaigns', query, width=len(CAMPAIGNS_LISTING['list_display']) + ACTION_CHECKBOX
        )

    def draft_rows(self, query=''):
        return self.changelist(
            'drafts', query, width=len(DRAFTS_LIST_DISPLAY) + DRAFTS_ACTION_CHECKBOX
        )

    def campaign_cell(self, row, column):
        return row[CAMPAIGNS_LISTING['list_display'].index(column) + ACTION_CHECKBOX]

    def draft_cell(self, row, column):
        return row[DRAFTS_LIST_DISPLAY.index(column) + DRAFTS_ACTION_CHECKBOX]


class CampaignsPaneTest(CampaignChangelistTestCase):
    """Claim 1: a pane of its own, filterable by the campaign's own status."""

    def test_each_campaign_is_a_row_with_its_name_status_and_purpose(self):
        rows = self.campaign_rows()
        by_name = {self.campaign_cell(row, 'name'): row for row in rows}
        self.assertEqual(sorted(by_name), sorted([LIVE_CAMPAIGN, PAUSED_CAMPAIGN]))

        live = by_name[LIVE_CAMPAIGN]
        self.assertEqual(self.campaign_cell(live, 'status'), 'active')
        self.assertEqual(self.campaign_cell(live, 'purpose_preview'), LIVE_PURPOSE)
        self.assertEqual(self.campaign_cell(live, 'id'), str(live_id))
        self.assertTrue(
            self.campaign_cell(live, 'created_at'),
            'the created stamp stays a changelist column: `editable=False` takes a field '
            'out of the detail page, not out of the listing',
        )

    def test_a_campaign_with_no_purpose_shows_the_admin_empty_marker(self):
        # `campaigns.purpose` is nullable, and "nothing stored" must not look
        # like "stored and empty".
        rows = self.campaign_rows()
        paused = next(
            row for row in rows if self.campaign_cell(row, 'name') == PAUSED_CAMPAIGN
        )
        self.assertEqual(self.campaign_cell(paused, 'purpose_preview'), '-')

    def test_the_status_filter_narrows_the_list_to_one_lifecycle_state(self):
        paused = self.campaign_rows('?status__exact=paused')
        self.assertEqual(
            [self.campaign_cell(row, 'name') for row in paused],
            [PAUSED_CAMPAIGN],
            'filtering by status must leave only the campaigns in it',
        )
        active = self.campaign_rows('?status__exact=active')
        self.assertEqual([self.campaign_cell(row, 'name') for row in active], [LIVE_CAMPAIGN])


class CampaignProgressFiguresTest(CampaignChangelistTestCase):
    """Claim 5: how much work the campaign holds, and whose turn it is.

    ⚠️ The cost half of these columns is pinned elsewhere
    (`tests/test_admin_read_surface.py::NoQueryPerRowTest`, which already
    carries `campaigns`): a reverse aggregate fires one query per row even
    when the related set is empty, so reverting the annotation to
    `obj.drafts_set.count()` fails there. That guard is blind to *which*
    drafts a figure counts — with the annotation in place and only the
    `CAMPAIGNS_LISTING` pin updated, a column counting `approved` instead of
    `waiting` passes the whole suite — which is what these examples are for.

    The third campaign is seeded per example rather than in `_seed`, so the
    pane and drafts examples above keep reading the two-campaign fixture they
    assert on whole.
    """

    def setUp(self):
        # Skips without a database before anything is inserted.
        super().setUp()
        self.progress_id = database.sql(
            'insert into campaigns (name) values (%s) returning id', (PROGRESS_CAMPAIGN,)
        )[0]['id']
        self.addCleanup(self._remove_progress_campaign)
        for position, status in enumerate(PROGRESS_DRAFT_STATUSES):
            database.sql(
                """insert into drafts (network, kind, status, campaign_id, body)
                   values ('linkedin', 'comment', %s, %s, %s)""",
                (status, self.progress_id, f'a {status} draft ({position})'),
            )

    def _remove_progress_campaign(self):
        # Drafts first: `campaign_id` is `PROTECT`ed, which is claim 3.
        database.sql('delete from drafts where campaign_id = %s', (self.progress_id,))
        database.sql('delete from campaigns where id = %s', (self.progress_id,))

    def figures(self, name):
        """The three progress cells of the campaign called `name`, as strings."""
        row = next(
            row for row in self.campaign_rows() if self.campaign_cell(row, 'name') == name
        )
        return tuple(self.campaign_cell(row, column) for column in PROGRESS_COLUMNS)

    def test_a_campaign_states_its_total_waiting_and_sent_drafts(self):
        # Every status counts in the total; only `waiting` in the middle
        # figure and only `sent` in the last. Dropping a `filter=` makes that
        # figure equal the total.
        self.assertEqual(
            self.figures(PROGRESS_CAMPAIGN),
            (str(PROGRESS_TOTAL), str(PROGRESS_WAITING), str(PROGRESS_SENT)),
        )

    def test_the_awaiting_decision_figure_counts_waiting_and_not_approved(self):
        # `social/queue.py`'s `OPEN_STATUSES` is ('waiting', 'approved'), but
        # an `approved` draft waits on an add-on to send it, not on a person,
        # so this column is strictly `waiting`. The seeded campaign holds
        # both, and the three readings are different numbers.
        awaiting = self.figures(PROGRESS_CAMPAIGN)[1]
        self.assertEqual(awaiting, str(PROGRESS_WAITING))
        self.assertNotEqual(
            awaiting,
            str(PROGRESS_APPROVED),
            'counting `approved` would name an add-on\'s turn a person\'s',
        )
        self.assertNotEqual(
            awaiting,
            str(PROGRESS_WAITING + PROGRESS_APPROVED),
            'folding both open statuses together would overstate what needs a decision',
        )

    def test_a_campaign_with_no_drafts_states_zero_rather_than_the_empty_marker(self):
        # `Count` of an empty relation is already 0, so no `Coalesce` is
        # needed — and "no work filed yet" must read as a measurement rather
        # than as the admin's "-" for a missing value.
        self.assertEqual(self.figures(PAUSED_CAMPAIGN), ('0', '0', '0'))

    def test_each_campaigns_figures_count_only_its_own_drafts(self):
        # The live campaign's two `waiting` drafts and the campaign-less one
        # must stay out of the seeded campaign's figures, and vice versa. Its
        # `sent` reads 0 while its total does not: a real zero beside real
        # work, which is what a shared join would destroy.
        self.assertEqual(
            self.figures(LIVE_CAMPAIGN),
            (str(len(IN_CAMPAIGN_BODIES)), str(len(IN_CAMPAIGN_BODIES)), '0'),
        )
        self.assertEqual(
            self.figures(PROGRESS_CAMPAIGN),
            (str(PROGRESS_TOTAL), str(PROGRESS_WAITING), str(PROGRESS_SENT)),
        )

    def test_each_figure_is_an_english_header_that_sorts_and_renders(self):
        page = self.probe(SORT_EVERY_COLUMN)
        self.assertEqual(
            page['order'],
            CAMPAIGNS_LISTING['list_display'],
            'the figures belong between the purpose and the created stamp',
        )
        for column, label in zip(PROGRESS_COLUMNS, ('drafts', 'awaiting decision', 'sent')):
            with self.subTest(column=column):
                header = page['headers'][column]
                # Django's `result_headers` capitalizes the first letter of
                # whatever `@admin.display(description=…)` gave it, so the
                # rendered header is compared case-insensitively — the claim
                # is that it is these English words, not the annotation name.
                self.assertEqual(header['label'].lower(), label)
                self.assertTrue(
                    header['sortable'],
                    f'{column} must be sortable: an unordered figure cannot answer '
                    f'"which campaign has the most waiting on me?"',
                )
                self.assertEqual(
                    header['status'], 200, f'sorting by {column} must not break the page'
                )


class CampaignSendingColumnsTest(CampaignChangelistTestCase):
    """Claim 7: the sending limits and the rolling send figures are columns.

    `bin/soc.mjs#commands.approved` withholds approved work once a campaign is
    at `daily_cap` sends in 24 hours or inside `min_gap_min` of its last send,
    and before this slice none of that was readable here: the pane carried the
    two limits nowhere and its `sent` figure was a lifetime count, so a
    campaign capped at 5 with 5 sends today looked exactly like an unlimited
    one while `soc approved` quietly held its drafts.

    ⚠️ Updating the `CAMPAIGNS_LISTING` pin makes room for these cells and
    proves nothing about them: with it alone, a column counting every draft
    that ever carried a `sent_at` — the whole history instead of the window —
    passes the suite, because nothing else reads a campaign with sends on both
    sides of the line; and so does a `last sent` that answers None for every
    campaign, because the empty marker is the right cell for one that never
    sent. So each example seeds its own campaign around the distinction the
    cell must draw — the window's edge, the newest stamp, a stamp on a draft
    that is not `sent` — and reads the cell, never the page text. The one
    claim no cell can carry is WHICH clock cuts the window, the database's and
    Django's agreeing on one host; that one is read off the SQL the page sent.

    Seeded per example rather than in `_seed`, like the progress figures: the
    pane and drafts examples above keep reading the two-campaign fixture they
    assert on whole.
    """

    def campaign(self, name, **limits):
        """A campaign called `name` carrying `limits`, removed afterwards."""
        campaign_id = database.sql(
            """insert into campaigns (name, purpose, daily_cap, min_gap_min, ramp_days)
               values (%s, %s, %s, %s, %s) returning id""",
            (
                name,
                f'the {name} campaign',
                limits.get('daily_cap'),
                limits.get('min_gap_min'),
                limits.get('ramp_days'),
            ),
        )[0]['id']
        self.addCleanup(self._remove_campaign, campaign_id)
        return campaign_id

    def draft(self, campaign_id, status, sent_ago=None):
        """A `status` draft of `campaign_id`, sent `sent_ago` before now.

        `sent_ago` is an interval the DATABASE subtracts (`now() - interval`),
        not a Python timestamp: both surfaces measure `drafts.sent_at` against
        the database's own clock, and a hand-set offset keeps the seeded send
        on the intended side of the 24h line however long the suite runs.
        """
        body = f'a {status} draft'
        if sent_ago is None:
            database.sql(
                """insert into drafts (network, kind, status, campaign_id, body)
                   values ('linkedin', 'comment', %s, %s, %s)""",
                (status, campaign_id, body),
            )
        else:
            database.sql(
                """insert into drafts (network, kind, status, campaign_id, body, sent_at)
                   values ('linkedin', 'comment', %s, %s, %s, now() - %s::interval)""",
                (status, campaign_id, body, sent_ago),
            )

    def _remove_campaign(self, campaign_id):
        # Drafts first: `campaign_id` is `PROTECT`ed, which is claim 3.
        database.sql('delete from drafts where campaign_id = %s', (campaign_id,))
        database.sql('delete from campaigns where id = %s', (campaign_id,))

    def row_of(self, name):
        return next(row for row in self.campaign_rows() if self.campaign_cell(row, 'name') == name)

    def newest_sent_stamp(self, campaign_id):
        """The text the 'last sent' cell must read for this campaign.

        `max(sent_at)` over the campaign's `sent` rows, straight from
        `drafts` and rendered as the admin renders a datetime (the
        `NEWEST_SENT_STAMP` probe) — a different query than the annotation
        under test, so the cell is compared with the instant the column
        claims to show rather than with itself.
        """
        return self.probe(NEWEST_SENT_STAMP, PROBE_CAMPAIGN=str(campaign_id))

    def test_the_24h_figure_counts_only_the_sends_inside_the_last_day(self):
        campaign_id = self.campaign('Sends on both sides of the window')
        self.draft(campaign_id, 'sent', '1 hour')
        self.draft(campaign_id, 'sent', '25 hours')
        row = self.row_of('Sends on both sides of the window')
        self.assertEqual(
            self.campaign_cell(row, 'sent_24h'),
            '1',
            'the 24h figure must count the hour-old send and not the day-old one: '
            'a window of `sent_at IS NOT NULL` would read 2 here',
        )
        self.assertEqual(
            self.campaign_cell(row, 'sent_count'),
            '2',
            'while the lifetime figure keeps counting both',
        )
        # The stamp beside those two figures, in its FILLED state. The
        # never-sent example below reads only the empty marker, which a
        # column answering None for every campaign — sent or not — satisfies
        # just as well.
        last_sent = self.campaign_cell(row, 'last_sent')
        self.assertNotEqual(
            last_sent,
            '-',
            'a campaign that sent must show its last send, not the never-sent marker',
        )
        self.assertEqual(
            last_sent,
            self.newest_sent_stamp(campaign_id),
            "and it must be the NEWEST send's stamp, the instant the minimum gap "
            'is measured back from — not the older one, and not another row\'s',
        )

    def test_only_sent_drafts_count_even_when_an_unsent_draft_carries_a_stamp(self):
        # Both new aggregates look at `sent_at` on `sent` rows only — the same
        # `where status = 'sent'` the hand-out reads its two figures through
        # (`bin/soc.mjs#commands.approved`). Nothing in `schema.sql` ties the
        # status to the stamp, so a row may carry a `sent_at` without being a
        # send, and that stamp must neither count toward the cap nor stand in
        # as the last send. No other example notices either `filter=` gone:
        # every unsent draft it seeds has a NULL `sent_at`, which `Max` skips
        # and a filtered `Count` never sees. Drop the `Count`'s and the 24h
        # figure reads 2; drop the `Max`'s and the half-hour-old stamp stands
        # in as the last send.
        campaign_id = self.campaign('A stamp without a send')
        self.draft(campaign_id, 'sent', '2 hours')
        self.draft(campaign_id, 'skipped', '30 minutes')
        row = self.row_of('A stamp without a send')
        self.assertEqual(
            self.campaign_cell(row, 'sent_24h'),
            '1',
            'the 24h figure counts sends, not stamps: the unsent draft is inside '
            'the window and must stay out of the figure',
        )
        self.assertEqual(
            self.campaign_cell(row, 'sent_count'), '1', 'and out of the lifetime figure'
        )
        self.assertEqual(
            self.campaign_cell(row, 'last_sent'),
            self.newest_sent_stamp(campaign_id),
            'the last send is the two-hour-old `sent` draft, not the newer stamp on '
            'a draft that never went out',
        )

    def test_the_window_is_cut_on_the_databases_clock_not_the_django_hosts(self):
        # The hand-out compares `drafts.sent_at` with the database's `now()`
        # (`bin/soc.mjs#commands.approved`), so the window here must be cut by
        # the same clock: `Now()`, which renders as the statement's own
        # `STATEMENT_TIMESTAMP()`. `timezone.now()` would render as a
        # timestamp literal computed in the web process — indistinguishable
        # from the right clock in a test, where the two hosts share one, and
        # wrong wherever they drift. So the claim is read off the SQL the page
        # sent, the way `tests/test_queue_transitions.py::OneGuardedStatementTest`
        # reads the clock `approved_at` is stamped with.
        page = self.probe(PAGE_STATEMENTS)
        self.assertEqual(page['status'], 200)
        self.assertTrue(page['statements'], 'the changelist must issue statements')
        window = [
            statement for statement in page['statements'] if 'sent_24h_total' in statement
        ]
        self.assertEqual(
            len(window),
            1,
            'exactly one statement must compute the 24h figure: '
            f'{page["statements"]}',
        )
        statement = window[0]
        self.assertTrue(
            'STATEMENT_TIMESTAMP()' in statement.upper(),
            'the window must be cut by the database\'s own clock, against the '
            f'database\'s own `drafts.sent_at`: {statement}',
        )
        self.assertNotIn(
            '+00:00',
            statement,
            'the window edge must not be a timestamp computed by Django: '
            f'{statement}',
        )

    def test_a_campaign_that_never_sent_reads_zero_and_a_blank_last_sent(self):
        campaign_id = self.campaign('Waiting room')
        self.draft(campaign_id, 'waiting')
        row = self.row_of('Waiting room')
        self.assertEqual(
            self.campaign_cell(row, 'sent_24h'),
            '0',
            'a campaign whose only draft is not sent has sent nothing in any window',
        )
        self.assertEqual(
            self.campaign_cell(row, 'sent_count'), '0', 'and nothing at all, ever'
        )
        self.assertEqual(
            self.campaign_cell(row, 'last_sent'),
            '-',
            '"never sent" must read as the admin\'s empty marker, not as a stamp',
        )

    def test_a_cap_of_zero_is_a_measurement_and_no_cap_is_the_empty_marker(self):
        # NULL is "no limit of this kind" and 0 is "hand this campaign
        # nothing"; the two must not collapse into one cell, and both campaigns
        # are rendered on the same page so the two cells are one column's.
        self.campaign('Cap measured at zero', daily_cap=0)
        self.campaign('Gap measured at zero', min_gap_min=0)
        cap_row = self.row_of('Cap measured at zero')
        gap_row = self.row_of('Gap measured at zero')
        self.assertEqual(self.campaign_cell(cap_row, 'daily_cap'), '0')
        self.assertEqual(self.campaign_cell(cap_row, 'min_gap_min'), '-')
        self.assertEqual(self.campaign_cell(gap_row, 'daily_cap'), '-')
        self.assertEqual(self.campaign_cell(gap_row, 'min_gap_min'), '0')
        self.assertNotEqual(
            self.campaign_cell(cap_row, 'daily_cap'),
            self.campaign_cell(gap_row, 'daily_cap'),
            'a cap of 0 and no cap must not render the same',
        )

    def test_the_new_columns_are_english_headers_that_sort_and_render(self):
        page = self.probe(SORT_EVERY_COLUMN)
        for column, label in (
            ('daily_cap', 'daily cap'),
            ('ramp_days', 'ramp (days)'),
            ('min_gap_min', 'minimum gap (minutes)'),
            ('sent_24h', 'sent, last 24h'),
            ('last_sent', 'last sent'),
        ):
            with self.subTest(column=column):
                header = page['headers'][column]
                # The changelist template applies `capfirst` to every header —
                # a model field's verbose_name ('daily cap') and a callable's
                # `description` alike — so the rendered header is compared
                # case-insensitively: the claim is that it is these English
                # words and not the column's key.
                self.assertEqual(header['label'].lower(), label)
                self.assertTrue(
                    header['sortable'],
                    f'{column} must be sortable: an unordered limit cannot answer '
                    f'"which campaign is capped most tightly?"',
                )
                self.assertEqual(
                    header['status'], 200, f'sorting by {column} must not break the page'
                )

    def test_the_columns_cost_the_same_statements_at_a_page_of_campaigns(self):
        # The cost half of claim 7: a filtered aggregate is a
        # `FILTER (WHERE …)` on the join the progress figures already pay for,
        # not a join of its own, so the statement count must not move with the
        # page. 5 is what the page costs at any volume — session, user, the
        # count, the count again and the page — and it is stated absolutely as
        # well as compared, because a slice that pays for its own lookups
        # would show the same before/after equality one statement higher.
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        self.assertEqual(
            before['queries'],
            5,
            'the campaigns changelist must cost the five statements the progress '
            'figures were measured at, with the sending columns riding the same join',
        )
        ids = []
        for index in range(8):
            ids.append(
                database.sql(
                    'insert into campaigns (name, daily_cap, ramp_days) values (%s, 30, 5) returning id',
                    (f'Volume campaign {index}',),
                )[0]['id']
            )
        for campaign_id in ids:
            self.draft(campaign_id, 'sent', '2 hours')
        self.addCleanup(self._remove_campaigns, ids)

        after = self.probe(QUERY_COUNT)
        self.assertEqual(after['status'], 200)
        self.assertGreater(
            after['rows'],
            before['rows'],
            'the page must really hold more campaigns, or an equal count says nothing',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'the campaigns changelist grew a query per row: {before["queries"]} → '
            f'{after["queries"]}',
        )

    def cap_cells(self, name):
        row = self.row_of(name)
        return (
            self.campaign_cell(row, 'daily_cap'),
            self.campaign_cell(row, 'ramp_days'),
            self.campaign_cell(row, 'cap_now'),
        )

    def test_the_cap_now_header_is_an_english_header(self):
        page = self.probe(SORT_EVERY_COLUMN)
        self.assertEqual(page['headers']['cap_now']['label'].lower(), 'cap now')
        self.assertEqual(page['order'].index('ramp_days') + 1, page['order'].index('cap_now'))
        self.assertEqual(page['order'].index('daily_cap') + 1, page['order'].index('ramp_days'))

    def test_no_ramp_reads_an_empty_ramp_and_a_cap_now_equal_to_the_daily_cap(self):
        self.campaign('Capped without a ramp', daily_cap=30)
        self.assertEqual(self.cap_cells('Capped without a ramp'), ('30', '-', '30'))

    def test_a_ramp_without_a_daily_cap_reads_the_empty_marker_for_cap_now(self):
        # No cap is no limit: the ramp has nothing to step up.
        self.campaign('Ramp on no cap', ramp_days=5)
        self.assertEqual(self.cap_cells('Ramp on no cap'), ('-', '5', '-'))

    def test_a_ramped_campaign_steps_up_in_whole_24h_days_from_its_first_send(self):
        # 30 over 5 days is 6, 12, 18, 24, 30. Every send is at least two
        # minutes off a 24h boundary, so the examples cannot flake on the clock.
        for name, first_send, expected in (
            ('Ramp, first send just now', '1 minute', '6'),
            ('Ramp, first send 23h58m ago', '23 hours 58 minutes', '6'),
            ('Ramp, first send 24h02m ago', '24 hours 2 minutes', '12'),
            ('Ramp, first send 49h ago', '49 hours', '18'),
            ('Ramp, first send 100h ago', '100 hours', '30'),
            # Past the ramp: `least(ramp_day, ramp_days)` holds it at the cap
            # (day 7 unclamped would read 42).
            ('Ramp, first send 150h ago', '150 hours', '30'),
        ):
            with self.subTest(first_send=first_send):
                campaign_id = self.campaign(name, daily_cap=30, ramp_days=5)
                self.draft(campaign_id, 'sent', first_send)
                self.assertEqual(self.cap_cells(name), ('30', '5', expected))

    def test_the_clock_runs_from_the_first_send_not_the_latest_and_not_the_campaign(self):
        # first send 49h ago (day 3 -> 18), latest 1h ago (day 1 -> 6 if the
        # newest were read). The campaign itself is created now, so a clock on
        # `created_at` would read day 1 too.
        campaign_id = self.campaign('Two sends', daily_cap=30, ramp_days=5)
        self.draft(campaign_id, 'sent', '49 hours')
        self.draft(campaign_id, 'sent', '1 hour')
        self.assertEqual(self.cap_cells('Two sends'), ('30', '5', '18'))

    def test_a_campaign_that_never_sent_is_on_day_one(self):
        name = 'Ramp, nothing sent'
        campaign_id = self.campaign(name, daily_cap=30, ramp_days=5)
        self.draft(campaign_id, 'waiting')
        self.assertEqual(self.cap_cells(name), ('30', '5', '6'))

    def test_only_sent_drafts_start_the_ramp_clock(self):
        # Old stamps on drafts that are not `sent` (the schema ties neither to
        # the other) must not start the clock: the only send is 1 hour old.
        campaign_id = self.campaign('Stamps without sends', daily_cap=30, ramp_days=5)
        self.draft(campaign_id, 'sent', '1 hour')
        self.draft(campaign_id, 'skipped', '100 hours')
        self.draft(campaign_id, 'approved', '100 hours')
        self.draft(campaign_id, 'waiting', '100 hours')
        self.assertEqual(self.cap_cells('Stamps without sends'), ('30', '5', '6'))

    def test_a_daily_cap_of_zero_with_a_ramp_is_a_measured_zero(self):
        campaign_id = self.campaign('Zero cap, ramped', daily_cap=0, ramp_days=5)
        self.draft(campaign_id, 'sent', '49 hours')
        self.assertEqual(self.cap_cells('Zero cap, ramped'), ('0', '5', '0'))

    def test_the_ramp_day_is_counted_on_the_databases_clock(self):
        # Read off the SQL, like the 24h window: the elapsed time must be cut
        # by the statement's own clock, never a timestamp Django computed.
        page = self.probe(PAGE_STATEMENTS)
        # The count statement carries the annotation too; the page's own is the
        # one that also selects the other figures.
        ramp = [
            s for s in page['statements'] if 'since_first_send' in s and 'sent_24h_total' in s
        ]
        self.assertEqual(len(ramp), 1, f'one statement must compute it: {page["statements"]}')
        self.assertIn('STATEMENT_TIMESTAMP()', ramp[0].upper())
        self.assertNotIn('+00:00', ramp[0])

    def _remove_campaigns(self, campaign_ids):
        database.sql('delete from drafts where campaign_id = any(%s)', (campaign_ids,))
        database.sql('delete from campaigns where id = any(%s)', (campaign_ids,))


class CampaignCapRuleTest(unittest.TestCase):
    """`social.campaign_cap.cap_now`, the one statement of the rule, with no database."""

    def rule(self):
        from datetime import timedelta
        from social import campaign_cap

        return campaign_cap, timedelta

    def test_thirty_over_five_days_is_six_twelve_eighteen_twenty_four_thirty(self):
        cap, delta = self.rule()
        self.assertEqual(
            [cap.cap_now(30, 5, delta(days=d, hours=1)) for d in range(5)],
            [6, 12, 18, 24, 30],
        )
        self.assertEqual(cap.cap_now(30, 5, delta(days=40)), 30, 'least() holds it at the cap')

    def test_a_day_boundary_is_exact_and_integer(self):
        cap, delta = self.rule()
        self.assertEqual(cap.cap_now(30, 5, delta(hours=24) - delta(microseconds=1)), 6)
        self.assertEqual(cap.cap_now(30, 5, delta(hours=24)), 12)

    def test_it_rounds_up_like_the_hand_out(self):
        cap, delta = self.rule()
        # ceil(10 * 1 / 3) = 4, ceil(10 * 2 / 3) = 7, ceil(10 * 3 / 3) = 10
        self.assertEqual(
            [cap.cap_now(10, 3, delta(days=d, hours=1)) for d in range(3)], [4, 7, 10]
        )

    def test_no_first_send_and_a_first_send_in_the_future_are_day_one(self):
        cap, delta = self.rule()
        self.assertEqual(cap.cap_now(30, 5, None), 6)
        self.assertEqual(cap.cap_now(30, 5, -delta(hours=3)), 6)

    def test_null_limits_and_zero(self):
        cap, delta = self.rule()
        self.assertIsNone(cap.cap_now(None, 5, delta(days=1)))
        self.assertIsNone(cap.cap_now(None, None, None))
        self.assertEqual(cap.cap_now(30, None, None), 30)
        self.assertEqual(cap.cap_now(0, 5, None), 0)
        self.assertEqual(cap.cap_now(0, None, None), 0)


class CampaignSkippedFigureTest(CampaignChangelistTestCase):
    """Slice 26: how many drafts a campaign declined, and why, from the two lists.

    A campaign holds drafts the approver declined (`status = 'skipped'`, the
    free-text reason in `skip_reason`), and before this the pane could not
    say how many and the Drafts list could not say why. Each example seeds a
    campaign around the distinction the cell must draw — a waiting or sent
    draft is not a skipped one, a skipped draft of ANOTHER campaign is not
    this one's — and reads the cell and the href, never the page text.
    Expected hrefs are written out literally, not built with the helper under
    test.

    Seeded per example and removed afterwards, so the pane and drafts examples
    above keep reading the two-campaign fixture they assert on whole.
    """

    def setUp(self):
        super().setUp()
        self.campaign_ids = []
        self.addCleanup(self._remove_campaigns)

    def _remove_campaigns(self):
        database.sql('delete from drafts where campaign_id = any(%s)', (self.campaign_ids,))
        database.sql('delete from campaigns where id = any(%s)', (self.campaign_ids,))

    def campaign(self, name):
        campaign_id = database.sql(
            'insert into campaigns (name) values (%s) returning id', (name,)
        )[0]['id']
        self.campaign_ids.append(campaign_id)
        return campaign_id

    def draft(self, campaign_id, status, reason=None):
        return database.sql(
            """insert into drafts (network, kind, status, campaign_id, body, skip_reason)
               values ('linkedin', 'comment', %s, %s, %s, %s) returning id""",
            (status, campaign_id, f'a {status} draft', reason),
        )[0]['id']

    def row_of(self, name):
        return next(row for row in self.campaign_rows() if self.campaign_cell(row, 'name') == name)

    def href_of(self, name):
        return self.probe(FIGURE_LINKS)[name]['skipped_count']

    def test_a_campaign_with_two_skipped_one_sent_and_one_waiting_reads_two(self):
        mine = self.campaign('Skip Mine')
        for status in ('skipped', 'skipped', 'sent', 'waiting'):
            self.draft(mine, status)
        self.assertEqual(self.campaign_cell(self.row_of('Skip Mine'), 'skipped_count'), '2')

    def test_waiting_approved_and_sent_drafts_are_not_skipped(self):
        # Drops the status filter from the Count and this reads 4, not 1.
        mine = self.campaign('Skip Status')
        for status in ('draft', 'waiting', 'approved', 'sent'):
            self.draft(mine, status)
        self.draft(mine, 'skipped')
        self.assertEqual(self.campaign_cell(self.row_of('Skip Status'), 'skipped_count'), '1')

    def test_a_skipped_draft_in_another_campaign_is_not_counted(self):
        mine, other = self.campaign('Skip Own'), self.campaign('Skip Other')
        self.draft(mine, 'skipped')
        self.draft(other, 'skipped')
        self.draft(other, 'skipped')
        self.assertEqual(self.campaign_cell(self.row_of('Skip Own'), 'skipped_count'), '1')
        self.assertEqual(self.campaign_cell(self.row_of('Skip Other'), 'skipped_count'), '2')

    def test_a_skipped_draft_stays_counted_in_the_drafts_figure(self):
        mine = self.campaign('Skip Total')
        self.draft(mine, 'skipped')
        self.draft(mine, 'waiting')
        row = self.row_of('Skip Total')
        self.assertEqual(self.campaign_cell(row, 'draft_count'), '2')
        self.assertEqual(self.campaign_cell(row, 'skipped_count'), '1')

    def test_the_figure_links_to_the_drafts_list_and_the_list_has_that_many_rows(self):
        mine, other = self.campaign('Skip Link'), self.campaign('Skip Link Other')
        skipped = [self.draft(mine, 'skipped', 'not a fit'), self.draft(mine, 'skipped')]
        self.draft(mine, 'sent')
        self.draft(mine, 'waiting')
        self.draft(other, 'skipped')
        self.assertEqual(
            self.href_of('Skip Link'),
            [f'/admin/social/drafts/?campaign__id__exact={mine}&status__exact=skipped'],
        )
        rows = self.draft_rows(f'?campaign__id__exact={mine}&status__exact=skipped')
        self.assertEqual(
            sorted(self.draft_cell(row, 'id') for row in rows),
            sorted(str(draft_id) for draft_id in skipped),
            'the list the figure opens is exactly the skipped drafts of this campaign',
        )
        self.assertEqual(
            len(rows), int(self.campaign_cell(self.row_of("Skip Link"), "skipped_count"))
        )

    def test_zero_skipped_renders_a_plain_zero_not_a_link(self):
        mine = self.campaign('Skip None')
        self.draft(mine, 'sent')
        self.assertEqual(self.campaign_cell(self.row_of('Skip None'), 'skipped_count'), '0')
        self.assertEqual(self.href_of('Skip None'), [])
        empty = self.campaign('Skip No Drafts')
        self.assertEqual(self.campaign_cell(self.row_of('Skip No Drafts'), 'skipped_count'), '0')
        self.assertEqual(self.href_of('Skip No Drafts'), [])

    def test_the_skipped_column_is_an_english_header_that_sorts_by_its_own_annotation(self):
        header = self.probe(SORT_EVERY_COLUMN)['headers']['skipped_count']
        self.assertEqual(header['label'].lower(), 'skipped')
        self.assertTrue(header['sortable'])
        self.assertEqual(header['status'], 200)
        admin_meta = self.probe(READ_SKIPPED_COLUMNS)
        self.assertEqual(admin_meta['campaigns'], ['skipped', 'skipped_total'])

    def test_the_drafts_list_shows_the_skip_reason_truncated_and_null_as_the_empty_marker(self):
        mine = self.campaign('Skip Reasons')
        long_reason = 'too far from our ICP ' * 10
        short = self.draft(mine, 'skipped', 'wrong   person\nfor this')
        long = self.draft(mine, 'skipped', long_reason)
        bare = self.draft(mine, 'skipped')
        cells = {
            self.draft_cell(row, 'id'): self.draft_cell(row, 'rejection_reason')
            for row in self.draft_rows(f'?campaign__id__exact={mine}')
        }
        self.assertEqual(cells[str(short)], 'wrong person for this')
        self.assertEqual(cells[str(long)], ' '.join(long_reason.split())[:90].rstrip() + '…')
        self.assertEqual(cells[str(bare)], '-', 'NULL is "nothing stored", the empty marker')

    def test_the_reason_column_is_an_english_header_that_sorts_by_skip_reason(self):
        self.assertEqual(
            self.probe(READ_SKIPPED_COLUMNS)['drafts'], ['rejection reason', 'skip_reason']
        )

    def test_searching_the_drafts_list_by_a_word_in_the_skip_reason_finds_it(self):
        mine = self.campaign('Skip Search')
        hit = self.draft(mine, 'skipped', 'competitor employee, zzquokka')
        self.draft(mine, 'skipped', 'something else entirely')
        self.draft(mine, 'waiting')
        rows = self.draft_rows('?q=zzquokka')
        self.assertEqual([self.draft_cell(row, 'id') for row in rows], [str(hit)])

    def test_the_changelist_costs_the_same_statements_at_one_and_at_many_campaigns(self):
        first = self.campaign('Skip Volume 0')
        self.draft(first, 'skipped', 'r')
        one = self.probe(QUERY_COUNT)
        self.assertEqual(one['status'], 200)
        for index in range(1, 9):
            campaign_id = self.campaign(f'Skip Volume {index}')
            self.draft(campaign_id, 'skipped', 'r')
            self.draft(campaign_id, 'sent')
        many = self.probe(QUERY_COUNT)
        self.assertEqual(many['status'], 200)
        self.assertGreater(many['rows'], one['rows'])
        self.assertEqual(many['queries'], one['queries'], 'no query per campaign for skipped')
        self.assertEqual(many['queries'], 5)


class ReplySeedingTestCase(CampaignChangelistTestCase):
    """People, campaigns, sent drafts and messages seeded per example and removed after.

    The shared fixture of the two reply classes below: `CampaignReplyFiguresTest`
    (who a campaign reached and who answered) and `CampaignReplyWorklistTest`
    (who in a campaign is waiting on us). Seeded per example, so the pane
    examples above keep reading the two-campaign fixture they assert on whole.
    """

    def setUp(self):
        super().setUp()
        self.campaign_ids = []
        self.person_ids = []
        self.interaction_ids = []
        self.addCleanup(self._remove_everything)

    def _remove_everything(self):
        # Drafts first: `campaign_id` and `target_person` are both `PROTECT`ed.
        if self.campaign_ids:
            database.sql('delete from drafts where campaign_id = any(%s)', (self.campaign_ids,))
        if self.interaction_ids:
            database.sql('delete from interactions where id = any(%s)', (self.interaction_ids,))
        if self.person_ids:
            database.sql('delete from people where id = any(%s)', (self.person_ids,))
        if self.campaign_ids:
            database.sql('delete from campaigns where id = any(%s)', (self.campaign_ids,))

    def campaign(self, name):
        campaign_id = database.sql(
            'insert into campaigns (name) values (%s) returning id', (name,)
        )[0]['id']
        self.campaign_ids.append(campaign_id)
        return campaign_id

    def person(self, key):
        person_id = f'reply-test:{key}'
        database.sql(
            "insert into people (id, name, network) values (%s, %s, 'linkedin')",
            (person_id, key),
        )
        self.person_ids.append(person_id)
        return person_id

    def draft(self, campaign_id, person_id, status='sent'):
        database.sql(
            """insert into drafts (network, kind, status, campaign_id, target_person, body)
               values ('linkedin', 'dm', %s, %s, %s, %s)""",
            (status, campaign_id, person_id, f'a {status} dm'),
        )

    def message(self, person_id, direction, ts='2026-01-01 00:00', campaign_id=None):
        interaction_id = f'reply-test-{direction}-{len(self.interaction_ids)}-{os.getpid()}'
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person, campaign_id)
               values (%s, %s, 'linkedin', %s, 'dm', %s, %s)""",
            (interaction_id, ts, direction, person_id, campaign_id),
        )
        self.interaction_ids.append(interaction_id)

    def inbound(self, person_id, ts='2026-01-01 00:00', campaign_id=None):
        self.message(person_id, 'in', ts, campaign_id)

    def outbound(self, person_id, ts='2026-01-01 00:00', campaign_id=None):
        self.message(person_id, 'out', ts, campaign_id)


class CampaignReplyFiguresTest(ReplySeedingTestCase):
    """Claim 8: how many PEOPLE a campaign reached, and how many of them answered.

    A reply is not tied to a campaign through `interactions.draft_id` or
    `in_reply_to` (`soc inbound` writes `direction='in'` rows without either),
    so the reply figure goes by person: `interactions.person` of an inbound
    row that names the campaign or none (`_replied_in`; the campaign-naming
    shapes are in `CampaignImportedContactsTest`), among the people contacted in
    the campaign (here through a SENT draft's `target_person`; the message half
    is `CampaignImportedContactsTest`). The cost guard
    cannot see which people a figure counts, so these examples seed the
    shapes that separate the right rule from its near neighbours: several
    sent drafts to one person, a draft that has not gone out, an inbound row
    with no person, and one person in two campaigns.

    Seeded per example, like the progress figures, so the pane examples above
    keep reading the two-campaign fixture they assert on whole.
    """

    def figures(self, name):
        """(people contacted, people replied) cells of the campaign called `name`."""
        row = next(
            row for row in self.campaign_rows() if self.campaign_cell(row, 'name') == name
        )
        return (
            self.campaign_cell(row, 'people_contacted'),
            self.campaign_cell(row, 'people_replied'),
        )

    def test_a_person_with_two_sent_drafts_and_two_replies_counts_once(self):
        alpha = self.campaign('Reply Alpha')
        ann = self.person('ann')
        self.draft(alpha, ann)
        self.draft(alpha, ann)
        self.inbound(ann)
        self.inbound(ann)
        self.assertEqual(
            self.figures('Reply Alpha'),
            ('1', '1'),
            'the figures count people: a plain Count would read 2 and 2',
        )

    def test_a_contacted_person_who_never_replied_raises_only_the_contacted_figure(self):
        alpha = self.campaign('Reply Alpha')
        ann, bob = self.person('ann'), self.person('bob')
        self.draft(alpha, ann)
        self.draft(alpha, bob)
        self.inbound(ann)
        self.assertEqual(self.figures('Reply Alpha'), ('2', '1'))

    def test_a_draft_that_has_not_gone_out_contacts_nobody_and_its_target_replying_changes_nothing(self):
        alpha = self.campaign('Reply Alpha')
        cy = self.person('cy')
        self.draft(alpha, cy, status='waiting')
        self.inbound(cy)
        self.assertEqual(
            self.figures('Reply Alpha'),
            ('0', '0'),
            'only a SENT draft addresses a person; a waiting one is a plan',
        )

    def test_a_person_contacted_in_two_campaigns_counts_in_each_with_one_reply(self):
        alpha, beta = self.campaign('Reply Alpha'), self.campaign('Reply Beta')
        dee = self.person('dee')
        self.draft(alpha, dee)
        self.draft(beta, dee)
        self.inbound(dee)
        self.assertEqual(self.figures('Reply Alpha'), ('1', '1'))
        self.assertEqual(self.figures('Reply Beta'), ('1', '1'))

    def test_an_outbound_interaction_is_not_a_reply(self):
        alpha = self.campaign('Reply Alpha')
        eve = self.person('eve')
        self.draft(alpha, eve)
        interaction_id = f'reply-test-out-{os.getpid()}'
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person)
               values (%s, '2026-01-01 00:00', 'linkedin', 'out', 'dm', %s)""",
            (interaction_id, eve),
        )
        self.interaction_ids.append(interaction_id)
        self.assertEqual(self.figures('Reply Alpha'), ('1', '0'))

    def test_a_campaign_with_no_drafts_reads_zero_and_zero_not_the_empty_marker(self):
        self.campaign('Reply Empty')
        self.assertEqual(self.figures('Reply Empty'), ('0', '0'))

    def test_an_inbound_row_with_no_person_changes_nothing(self):
        # `interactions.person` is nullable and carries no foreign key; a NULL
        # in the subquery must not erase every match (a NOT IN would) or
        # create one.
        alpha = self.campaign('Reply Alpha')
        fay, gus = self.person('fay'), self.person('gus')
        self.draft(alpha, fay)
        self.draft(alpha, gus)
        self.inbound(fay)
        before = self.figures('Reply Alpha')
        self.inbound(None)
        self.assertEqual(before, ('2', '1'))
        self.assertEqual(self.figures('Reply Alpha'), before)

    def test_the_reply_columns_sit_after_sent_and_sort_by_their_figures(self):
        page = self.probe(SORT_EVERY_COLUMN)
        self.assertEqual(page['order'], CAMPAIGNS_LISTING['list_display'])
        for column, label in (
            ('people_contacted', 'people contacted'),
            ('people_replied', 'people replied'),
        ):
            with self.subTest(column=column):
                header = page['headers'][column]
                self.assertEqual(header['label'].lower(), label)
                self.assertTrue(header['sortable'], f'{column} must be sortable')
                self.assertEqual(header['status'], 200)

        # Real orderings, not just a link that renders: three campaigns that
        # contacted 3, 2 and 1 people; people 0 and 1 reply, so the replied
        # figures are 2, 2 and 1.
        many, mid, few = (
            self.campaign('Reply Many'), self.campaign('Reply Mid'), self.campaign('Reply Few')
        )
        people = [self.person(f'p{index}') for index in range(3)]
        for person_id in people:
            self.draft(many, person_id)
        for person_id in people[:2]:
            self.draft(mid, person_id)
        self.draft(few, people[0])
        self.inbound(people[0])
        self.inbound(people[1])
        names = ('Reply Many', 'Reply Mid', 'Reply Few')

        def order_by(column, descending):
            index = CAMPAIGNS_LISTING['list_display'].index(column) + ACTION_CHECKBOX
            rows = self.campaign_rows(f'?o={"-" if descending else ""}{index}&q=Reply+')
            return [self.campaign_cell(row, 'name') for row in rows if self.campaign_cell(row, 'name') in names]

        self.assertEqual(order_by('people_contacted', True), ['Reply Many', 'Reply Mid', 'Reply Few'])
        self.assertEqual(order_by('people_contacted', False), ['Reply Few', 'Reply Mid', 'Reply Many'])
        # 'few' replied 1 against 2 and 2: last descending, first ascending.
        self.assertEqual(order_by('people_replied', True)[-1], 'Reply Few')
        self.assertEqual(order_by('people_replied', False)[0], 'Reply Few')

    def test_the_reply_columns_cost_the_same_statements_at_three_and_at_thirty_campaigns(self):
        def seed(count):
            for index in range(count):
                campaign_id = self.campaign(f'Reply Volume {len(self.campaign_ids)}')
                person_id = self.person(f'vol{len(self.person_ids)}')
                self.draft(campaign_id, person_id)
                self.inbound(person_id)

        seed(3)
        three = self.probe(QUERY_COUNT)
        self.assertEqual(three['status'], 200)
        seed(27)
        thirty = self.probe(QUERY_COUNT)
        self.assertEqual(thirty['status'], 200)
        self.assertGreater(thirty['rows'], three['rows'])
        self.assertEqual(
            thirty['queries'],
            three['queries'],
            'the IN (subquery) must stay inside the one statement: '
            f'{three["queries"]} → {thirty["queries"]} statements',
        )
        self.assertEqual(three['queries'], 5)


class CampaignReplyWorklistTest(ReplySeedingTestCase):
    """Claims 9 and 10: who in a campaign is waiting on us, one click away.

    The fixture is the four people the ticket names, all sent a draft by
    campaign A: Ann replied and was never answered, Bob replied and we answered,
    Cy replied and a reply to her is waiting in the queue, Dee never replied.
    Only Ann needs a reply, so the figure is 1 and the linked list is exactly
    Ann; each of the other three is a near miss that a wrong definition of
    "needs a reply" would count.
    """

    def setUp(self):
        super().setUp()
        self.a = self.campaign('Worklist A')
        self.ann, self.bob, self.cy, self.dee = (
            self.person(name) for name in ('ann', 'bob', 'cy', 'dee')
        )
        for person_id in (self.ann, self.bob, self.cy, self.dee):
            self.draft(self.a, person_id)
        self.inbound(self.ann, '2026-01-02 09:00')
        self.inbound(self.bob, '2026-01-02 09:00')
        self.outbound(self.bob, '2026-01-03 09:00')
        self.inbound(self.cy, '2026-01-02 09:00')
        self.draft(self.a, self.cy, status='waiting')

    def people(self, query=''):
        """The People changelist at `query`: its ids, which is what a click opens."""
        rows = self.changelist('people', query, width=len(PEOPLE_COLUMNS) + ACTION_CHECKBOX)
        return sorted(row[PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX] for row in rows)

    def links(self, name):
        return self.probe(FIGURE_LINKS)[name]

    def test_the_column_counts_the_contacted_people_who_are_waiting_on_us(self):
        row = next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == 'Worklist A')
        self.assertEqual(self.campaign_cell(row, 'people_contacted'), '4')
        self.assertEqual(self.campaign_cell(row, 'people_replied'), '3')
        self.assertEqual(
            self.campaign_cell(row, 'people_needing_reply'),
            '1',
            'Ann only: Bob was answered, Cy has a reply in the queue, Dee never wrote',
        )

    def test_the_figure_links_to_the_people_list_whose_rows_it_counts(self):
        href = self.links('Worklist A')['people_needing_reply']
        self.assertEqual(href, [f'/admin/social/people/?campaign={self.a}&turn=me'])
        found = self.people(href[0].split('/people/', 1)[1])
        self.assertEqual(found, [self.ann])
        row = next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == 'Worklist A')
        self.assertEqual(int(self.campaign_cell(row, 'people_needing_reply')), len(found))

    def test_people_contacted_links_to_the_campaigns_people_and_people_replied_stays_plain(self):
        links = self.links('Worklist A')
        self.assertEqual(links['people_contacted'], [f'/admin/social/people/?campaign={self.a}'])
        self.assertEqual(links['people_replied'], [], 'no People filter selects "has replied"')
        self.assertEqual(
            self.people(f'?campaign={self.a}'),
            sorted([self.ann, self.bob, self.cy, self.dee]),
            'the contacted link opens exactly the four people the figure counts',
        )

    def test_a_zero_figure_stays_plain_text_rather_than_a_link_to_an_empty_list(self):
        quiet = self.campaign('Worklist Quiet')
        eve = self.person('eve')
        self.draft(quiet, eve)
        self.inbound(eve)
        self.outbound(eve, '2030-01-01 00:00')
        row = next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == 'Worklist Quiet')
        self.assertEqual(self.campaign_cell(row, 'people_needing_reply'), '0')
        self.assertEqual(self.links('Worklist Quiet')['people_needing_reply'], [])

    def test_a_person_contacted_in_two_campaigns_who_wrote_once_needs_a_reply_in_both(self):
        b = self.campaign('Worklist B')
        self.draft(b, self.ann)
        for name in ('Worklist A', 'Worklist B'):
            row = next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == name)
            self.assertEqual(self.campaign_cell(row, 'people_needing_reply'), '1', name)
        self.assertEqual(self.people(f'?campaign={b}&turn=me'), [self.ann])

    def test_an_open_draft_in_another_campaign_still_means_the_reply_is_being_written(self):
        # "Needs a reply" is one definition across the app: an open draft to the
        # person from ANY campaign is the reply in progress.
        b = self.campaign('Worklist B')
        self.draft(b, self.ann, status='approved')
        row = next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == 'Worklist A')
        self.assertEqual(self.campaign_cell(row, 'people_needing_reply'), '0')
        self.assertEqual(self.people(f'?campaign={self.a}&turn=me'), [])

    def test_the_campaign_filter_returns_only_that_campaigns_sent_targets(self):
        eve, fay = self.person('eve'), self.person('fay')
        self.draft(self.a, eve, status='waiting')  # a plan, not contact
        other = self.campaign('Worklist Other')
        self.draft(other, fay)
        self.assertEqual(
            self.people(f'?campaign={self.a}'),
            sorted([self.ann, self.bob, self.cy, self.dee]),
            'Eve has only a waiting draft here and Fay is another campaign\'s target',
        )
        self.assertEqual(self.people(f'?campaign={other}'), [fay])

    def test_the_campaign_filter_offers_each_campaign_by_name_and_marks_the_active_one(self):
        page = self.probe(FILTER_SIDEBAR, PROBE_QUERY=f'?campaign={self.a}')
        self.assertEqual(page['status'], 200)
        choices = {c['label']: c for c in page['choices']}
        self.assertIn('Worklist A', choices)
        self.assertEqual(choices['Worklist A']['href'], f'?campaign={self.a}')
        self.assertEqual([c['label'] for c in page['choices'] if c['selected']], ['Worklist A'])

    def test_an_unknown_campaign_value_narrows_nothing_and_still_renders(self):
        everyone = [
            row['id'] for row in database.sql('select id from people order by id')
        ]
        for query in (
            '?campaign=notanumber',
            '?campaign=',
            '?campaign=-1',
            '?campaign=1.5',
            '?campaign=99999999999999999999',  # past a bigint: must not reach Postgres
            '?campaign=%C2%B2',  # a superscript two: `isdigit()` is true, `int()` fails
        ):
            with self.subTest(query=query):
                self.assertEqual(self.people(query), sorted(everyone))

    def test_a_campaign_id_that_names_no_campaign_selects_nobody(self):
        self.assertEqual(self.people('?campaign=999999999'), [])

    def test_the_campaign_and_turn_filters_compose(self):
        self.assertEqual(self.people(f'?campaign={self.a}&turn=them'), [self.bob])
        self.assertEqual(self.people(f'?campaign={self.a}&turn=none'), [self.dee])

    def test_the_new_column_sorts_by_its_figure_and_costs_no_query_per_row(self):
        page = self.probe(SORT_EVERY_COLUMN)
        header = page['headers']['people_needing_reply']
        self.assertEqual(header['label'].lower(), 'needs a reply')
        self.assertTrue(header['sortable'])
        self.assertEqual(header['status'], 200)

        quiet = self.campaign('Worklist Quiet')
        index = (
            CAMPAIGNS_LISTING['list_display'].index('people_needing_reply') + ACTION_CHECKBOX
        )
        names = ('Worklist A', 'Worklist Quiet')

        def order_by(sign):
            rows = self.campaign_rows(f'?o={sign}{index}&q=Worklist+')
            return [self.campaign_cell(r, 'name') for r in rows if self.campaign_cell(r, 'name') in names]

        self.assertEqual(order_by('-'), ['Worklist A', 'Worklist Quiet'])
        self.assertEqual(order_by(''), ['Worklist Quiet', 'Worklist A'])

        three = self.probe(QUERY_COUNT)
        for count in range(27):
            campaign_id = self.campaign(f'Worklist Volume {count}')
            person_id = self.person(f'vol{count}')
            self.draft(campaign_id, person_id)
            self.inbound(person_id)
        thirty = self.probe(QUERY_COUNT)
        self.assertGreater(thirty['rows'], three['rows'])
        self.assertEqual(thirty['queries'], three['queries'])
        self.assertEqual(thirty['queries'], 5)


class CampaignImportedContactsTest(ReplySeedingTestCase):
    """Slice 24: an imported past contact — an outbound message naming the campaign,
    no draft — is contacted in that campaign, once, and the People filter agrees.

    "Contacted in campaign C" is `_contacted_in`: a SENT draft of C addressed to
    the person OR an outbound `interactions` row with `campaign_id = C` for the
    person. Each example seeds one near miss of that definition; the last two
    pin that a figure equals the rows its link opens and that the widened set
    still costs a constant number of statements.
    """

    def row(self, name):
        return next(r for r in self.campaign_rows() if self.campaign_cell(r, 'name') == name)

    def figures(self, name):
        """(contacted, replied, needs a reply) cells of the campaign called `name`."""
        row = self.row(name)
        return tuple(
            self.campaign_cell(row, column)
            for column in ('people_contacted', 'people_replied', 'people_needing_reply')
        )

    def people(self, query=''):
        rows = self.changelist('people', query, width=len(PEOPLE_COLUMNS) + ACTION_CHECKBOX)
        return sorted(row[PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX] for row in rows)

    def test_an_imported_outbound_message_with_the_campaign_and_no_draft_is_contacted(self):
        alpha = self.campaign('Import Alpha')
        ann = self.person('ann')
        self.outbound(ann, campaign_id=alpha)
        self.assertEqual(self.figures('Import Alpha'), ('1', '0', '0'))
        self.assertEqual(self.people(f'?campaign={alpha}'), [ann])

    def test_a_person_with_a_sent_draft_and_an_outbound_message_in_the_campaign_counts_once(self):
        # What `soc sent` writes: the draft and an out-interaction carrying its campaign.
        alpha = self.campaign('Import Alpha')
        ann = self.person('ann')
        self.draft(alpha, ann)
        self.outbound(ann, campaign_id=alpha)
        self.outbound(ann, campaign_id=alpha)
        self.assertEqual(self.figures('Import Alpha'), ('1', '0', '0'))
        self.assertEqual(self.people(f'?campaign={alpha}'), [ann])

    def test_an_inbound_message_naming_the_campaign_contacts_nobody(self):
        alpha = self.campaign('Import Alpha')
        ann = self.person('ann')
        self.inbound(ann, campaign_id=alpha)
        self.assertEqual(self.figures('Import Alpha'), ('0', '0', '0'))
        self.assertEqual(self.people(f'?campaign={alpha}'), [])

    def test_an_outbound_message_naming_another_campaign_or_none_is_not_counted(self):
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann, bob = self.person('ann'), self.person('bob')
        self.outbound(ann, campaign_id=beta)
        self.outbound(bob)
        self.assertEqual(self.figures('Import Alpha'), ('0', '0', '0'))
        self.assertEqual(self.figures('Import Beta'), ('1', '0', '0'))
        self.assertEqual(self.people(f'?campaign={alpha}'), [])
        self.assertEqual(self.people(f'?campaign={beta}'), [ann])

    def test_an_outbound_message_whose_person_is_not_a_people_row_is_not_counted(self):
        alpha = self.campaign('Import Alpha')
        self.outbound(f'reply-test:nobody-{os.getpid()}', campaign_id=alpha)
        self.outbound(None, campaign_id=alpha)
        self.assertEqual(self.figures('Import Alpha'), ('0', '0', '0'))
        self.assertEqual(self.people(f'?campaign={alpha}'), [])

    def test_an_imported_contact_who_later_wrote_has_replied_and_needs_a_reply(self):
        alpha = self.campaign('Import Alpha')
        ann, bob = self.person('ann'), self.person('bob')
        self.outbound(ann, '2026-01-01 09:00', campaign_id=alpha)
        self.inbound(ann, '2026-01-02 09:00')  # a legacy reply naming no campaign
        self.outbound(bob, '2026-01-01 09:00', campaign_id=alpha)  # contacted, silent
        self.assertEqual(self.figures('Import Alpha'), ('2', '1', '1'))
        self.assertEqual(self.people(f'?campaign={alpha}&turn=me'), [ann])
        self.assertEqual(self.people(f'?campaign={alpha}'), sorted([ann, bob]))

    def test_a_reply_naming_one_campaign_counts_as_a_reply_in_that_campaign_only(self):
        # Slice 25: Ann is contacted in both and answers Beta's message.
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann = self.person('ann')
        self.outbound(ann, '2026-01-01 09:00', campaign_id=alpha)
        self.outbound(ann, '2026-01-01 09:00', campaign_id=beta)
        self.inbound(ann, '2026-01-02 09:00', campaign_id=beta)
        self.assertEqual(self.figures('Import Alpha')[:2], ('1', '0'))
        self.assertEqual(self.figures('Import Beta')[:2], ('1', '1'))

    def test_a_reply_naming_no_campaign_counts_in_every_campaign_its_sender_was_contacted_in(self):
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann = self.person('ann')
        self.outbound(ann, '2026-01-01 09:00', campaign_id=alpha)
        self.outbound(ann, '2026-01-01 09:00', campaign_id=beta)
        self.inbound(ann, '2026-01-02 09:00')
        self.assertEqual(self.figures('Import Alpha')[:2], ('1', '1'))
        self.assertEqual(self.figures('Import Beta')[:2], ('1', '1'))

    def test_a_reply_naming_a_campaign_its_sender_was_not_contacted_in_counts_nowhere(self):
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann = self.person('ann')
        self.outbound(ann, '2026-01-01 09:00', campaign_id=beta)
        self.inbound(ann, '2026-01-02 09:00', campaign_id=alpha)
        self.assertEqual(self.figures('Import Alpha')[:2], ('0', '0'))
        self.assertEqual(self.figures('Import Beta')[:2], ('1', '0'))

    def test_one_person_with_a_reply_per_campaign_counts_once_in_each(self):
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann = self.person('ann')
        self.outbound(ann, '2026-01-01 09:00', campaign_id=alpha)
        self.outbound(ann, '2026-01-01 09:00', campaign_id=beta)
        self.inbound(ann, '2026-01-02 09:00', campaign_id=alpha)
        self.inbound(ann, '2026-01-03 09:00', campaign_id=beta)
        self.assertEqual(self.figures('Import Alpha')[:2], ('1', '1'))
        self.assertEqual(self.figures('Import Beta')[:2], ('1', '1'))

    def test_each_linked_figure_equals_the_row_count_of_the_list_it_opens(self):
        alpha, beta = self.campaign('Import Alpha'), self.campaign('Import Beta')
        ann, bob, cy, dee = (self.person(name) for name in ('ann', 'bob', 'cy', 'dee'))
        self.outbound(ann, '2026-01-01 09:00', campaign_id=alpha)  # imported, replied
        self.inbound(ann, '2026-01-02 09:00')
        self.draft(alpha, bob)  # sent draft, replied and answered
        self.inbound(bob, '2026-01-02 09:00')
        self.outbound(bob, '2026-01-03 09:00', campaign_id=alpha)
        self.outbound(cy, campaign_id=alpha)  # imported, silent
        self.outbound(dee, campaign_id=beta)  # another campaign
        for name, campaign_id in (('Import Alpha', alpha), ('Import Beta', beta)):
            contacted, _, needs = self.figures(name)
            links = self.probe(FIGURE_LINKS)[name]
            with self.subTest(campaign=name):
                for column, figure, query in (
                    ('people_contacted', contacted, f'?campaign={campaign_id}'),
                    ('people_needing_reply', needs, f'?campaign={campaign_id}&turn=me'),
                ):
                    self.assertEqual(
                        len(self.people(query)),
                        int(figure),
                        f'{column}: the figure and the list it links to must agree',
                    )
                    self.assertEqual(bool(links[column]), figure != '0')
        self.assertEqual(self.figures('Import Alpha'), ('3', '2', '1'))

    def test_the_widened_figures_cost_the_same_statements_at_three_and_at_thirty_campaigns(self):
        def seed(count):
            for _ in range(count):
                campaign_id = self.campaign(f'Import Volume {len(self.campaign_ids)}')
                person_id = self.person(f'vol{len(self.person_ids)}')
                self.outbound(person_id, campaign_id=campaign_id)
                self.inbound(person_id)

        seed(3)
        three = self.probe(QUERY_COUNT)
        self.assertEqual(three['status'], 200)
        seed(27)
        thirty = self.probe(QUERY_COUNT)
        self.assertEqual(thirty['status'], 200)
        self.assertGreater(thirty['rows'], three['rows'])
        self.assertEqual(
            thirty['queries'],
            three['queries'],
            f'contacted-by-message must stay in the one statement: {three["queries"]} → '
            f'{thirty["queries"]} statements',
        )
        self.assertEqual(three['queries'], 5)


class DraftsNameTheirCampaignTest(CampaignChangelistTestCase):
    """Claim 2: "which campaign" is answerable from the drafts changelist."""

    def test_the_campaign_cell_is_the_campaign_a_draft_belongs_to(self):
        rows = self.draft_rows()
        in_campaign = [row for row in rows if self.draft_cell(row, 'id') != str(free_draft_id)]
        self.assertEqual(len(in_campaign), len(IN_CAMPAIGN_BODIES), 'premise: the seeded drafts')
        for row in in_campaign:
            with self.subTest(draft=self.draft_cell(row, 'id')):
                # `Campaigns.__str__` is 'name [status]'.
                self.assertEqual(
                    self.draft_cell(row, 'campaign'), f'{LIVE_CAMPAIGN} [active]'
                )

    def test_a_draft_in_no_campaign_shows_the_admin_empty_marker(self):
        # The adoption half of the column: `campaign_id` is nullable with no
        # default, so every draft written before campaigns existed reads as it
        # always did.
        rows = self.draft_rows()
        free = next(row for row in rows if self.draft_cell(row, 'id') == str(free_draft_id))
        self.assertEqual(self.draft_cell(free, 'campaign'), '-')

    def test_the_campaign_filter_narrows_the_queue_to_one_campaign(self):
        rows = self.draft_rows(f'?campaign__id__exact={live_id}')
        self.assertEqual(
            sorted(self.draft_cell(row, 'id') for row in rows),
            sorted(str(draft_id) for draft_id in draft_ids),
            'filtering by campaign must leave exactly the drafts that name it',
        )
        empty = self.draft_rows(f'?campaign__id__exact={paused_id}')
        self.assertEqual(empty, [], 'a campaign with no drafts filters to nothing')


class DeletingAReferencedCampaignIsRefusedTest(CampaignChangelistTestCase):
    """Claim 3: refused with the drafts named, not an HTTP 500.

    ⚠️ Read structurally, on the `protected` context list, rather than off the
    page text. Two refusals meet on this page and only one of them is this
    change's: `DraftsAdmin` is view-only, so Django ALSO reports drafts as a
    type the account may not delete (`perms_lacking`), and that is the
    sentence the template prints first. `protected` is what `PROTECT`
    contributes — the drafts themselves, each linked — and a `DO_NOTHING` key
    leaves it empty while the page still says "Cannot delete campaign". So a
    page-level grep for the refusal would pass against the defect.
    """

    def test_the_delete_page_refuses_and_names_the_drafts_in_the_way(self):
        result = self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE='admin:social_campaigns_delete',
            PROBE_ARGS=json.dumps([str(live_id)]),
        )
        self.assertEqual(result['status'], 200, result['exception'])
        self.assertFalse(
            result['confirm_button'],
            'the page must not promise a delete the database will refuse',
        )
        self.assertEqual(
            len(result['protected']),
            len(draft_ids),
            f'every draft naming the campaign must be named: {result["protected"]}',
        )

    def test_the_posted_delete_writes_nothing_and_does_not_crash(self):
        before = _campaign(live_id)

        result = self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE='admin:social_campaigns_delete',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_PAYLOAD=json.dumps({'post': 'yes'}),
        )

        # `PROTECT` puts the drafts in `protected`, and `_delete_view` then
        # re-renders rather than confirming: 200, no write, no exception. With
        # `DO_NOTHING` the collector would instead cascade into the drafts —
        # answering 403 here, because the view-only `DraftsAdmin` refuses
        # them, and reaching the database for an `IntegrityError` 500 on any
        # admin that could delete them (scout-77's measured defect).
        self.assertEqual(result['status'], 200, result['exception'])
        self.assertEqual(_campaign(live_id), before, 'the campaign must survive')
        self.assertEqual(
            len(database.sql('select id from drafts where campaign_id = %s', (live_id,))),
            len(draft_ids),
            'and so must the drafts that name it',
        )

    def test_an_unreferenced_campaign_still_deletes(self):
        # The control: without it "nothing crashes" would be satisfied by
        # refusing every delete. Reseeded afterwards, so the other examples
        # read the fixture they expect.
        spare_id = database.sql(
            "insert into campaigns (name) values ('A campaign nobody used') returning id"
        )[0]['id']
        try:
            result = self.probe(
                ADMIN_REQUEST,
                PROBE_ROUTE='admin:social_campaigns_delete',
                PROBE_ARGS=json.dumps([str(spare_id)]),
                PROBE_PAYLOAD=json.dumps({'post': 'yes'}),
            )
            self.assertEqual(result['status'], 302, result['exception'])
            self.assertEqual(
                database.sql('select id from campaigns where id = %s', (spare_id,)),
                [],
                'a campaign no draft names must still be deletable',
            )
        finally:
            database.sql('delete from campaigns where id = %s', (spare_id,))


class DeletingACampaignNamedByAMessageIsRefusedTest(CampaignChangelistTestCase):
    """Claim 3, the interactions case: a campaign only a MESSAGE names is protected too.

    `interactions.campaign_id` points at `campaigns(id)` like `drafts.campaign_id`,
    and a reply or an imported past contact has no draft, so the campaign here
    has NO draft naming it: the only thing in the way is the interaction. Read
    structurally on the `protected` list for the reason the class above gives.
    """

    MESSAGE_ID = 'campaign-delete-test-message'

    def setUp(self):
        super().setUp()
        self.spare_id = database.sql(
            "insert into campaigns (name) values ('A campaign only a message names') returning id"
        )[0]['id']
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text, campaign_id)
               values (%s, '2026-11-22 10:00', 'linkedin', 'in', 'reply', 'a reply', %s)""",
            (self.MESSAGE_ID, self.spare_id),
        )
        self.addCleanup(self._remove)

    def _remove(self):
        database.sql('delete from interactions where id = %s', (self.MESSAGE_ID,))
        database.sql('delete from campaigns where id = %s', (self.spare_id,))

    def test_the_delete_page_refuses_and_names_the_message_in_the_way(self):
        result = self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE='admin:social_campaigns_delete',
            PROBE_ARGS=json.dumps([str(self.spare_id)]),
        )
        self.assertEqual(result['status'], 200, result['exception'])
        self.assertFalse(
            result['confirm_button'],
            'the page must not promise a delete the database will refuse',
        )
        self.assertEqual(
            len(result['protected']),
            1,
            f'the one message naming the campaign must be named: {result["protected"]}',
        )

    def test_the_posted_delete_writes_nothing_and_does_not_crash(self):
        result = self.probe(
            ADMIN_REQUEST,
            PROBE_ROUTE='admin:social_campaigns_delete',
            PROBE_ARGS=json.dumps([str(self.spare_id)]),
            PROBE_PAYLOAD=json.dumps({'post': 'yes'}),
        )
        self.assertEqual(result['status'], 200, result['exception'])
        self.assertEqual(
            len(database.sql('select id from campaigns where id = %s', (self.spare_id,))),
            1,
            'the campaign must survive',
        )
        self.assertEqual(
            len(database.sql('select id from interactions where id = %s', (self.MESSAGE_ID,))),
            1,
            'and so must the message that names it',
        )


class AnEmptiedPurposeStoresNothingTest(CampaignChangelistTestCase):
    """Claim 4: the nullable column's "no value" state stays NULL."""

    def tearDown(self):
        if database is not None:
            database.sql(
                'update campaigns set purpose = %s where id = %s', (LIVE_PURPOSE, live_id)
            )

    def test_clearing_the_purpose_stores_null_rather_than_the_empty_string(self):
        result = self.probe(
            RENDER_AND_POST,
            PROBE_ROUTE='admin:social_campaigns_change',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_OVERRIDES=json.dumps({'purpose': ''}),
        )
        self.assertEqual(result['get_status'], 200, 'the change form must render')
        self.assertNotIn(
            'created_at',
            result['rendered_fields'],
            'the stamp is the database\'s to fill, so it must reach no form',
        )
        self.assertEqual(result['status'], 302, 'the save must redirect, not re-render')
        self.assertIsNone(
            _campaign(live_id)['purpose'],
            'an emptied purpose must store nothing: `\'\'` hides the row from the '
            '"no value" filter choice and sorts at the other end of the column',
        )


class CampaignSendingLimitsTest(CampaignChangelistTestCase):
    """Claim 6: the two sending-policy fields, and what each submission stores.

    `daily_cap` and `min_gap_min` are the campaign's own limits (enforced in
    `bin/soc.mjs#commands.approved`), and this form is where they are set. Both
    carry three states — NULL is "no limit of this kind", `0` is a measured
    zero, `n` is the ceiling — so a blank must store NULL rather than 0, and a
    value the database's CHECK would refuse must be refused by the FORM first:
    `MinValueValidator(0)` is what keeps a negative from reaching the CHECK as
    an `IntegrityError` page.
    """

    def tearDown(self):
        if database is not None:
            database.sql(
                'update campaigns set daily_cap = null, min_gap_min = null, ramp_days = null'
                ' where id = %s',
                (live_id,),
            )

    def test_a_negative_or_non_numeric_limit_is_a_form_error_and_stores_nothing(self):
        # Seed real limits first: a refusal that left NULL would be
        # indistinguishable from a refusal that stored nothing, and the claim
        # is the stronger one.
        database.sql(
            'update campaigns set daily_cap = 5, min_gap_min = 15 where id = %s', (live_id,)
        )
        before = _campaign(live_id)

        result = self.probe(
            RENDER_AND_POST_ERRORS,
            PROBE_ROUTE='admin:social_campaigns_change',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_OVERRIDES=json.dumps({'daily_cap': '-1', 'min_gap_min': 'abc'}),
        )
        self.assertEqual(result['get_status'], 200, 'the change form must render')
        for field in ('daily_cap', 'min_gap_min'):
            self.assertIn(
                field,
                result['rendered_fields'],
                f'{field} must be on the rendered change form: {result["rendered_fields"]}',
            )
        self.assertEqual(
            result['status'], 200, 'a refused save re-renders the form, it does not redirect'
        )
        errors = ' | '.join(result['errors'])
        self.assertIn('greater than or equal to 0', errors, result['errors'])
        self.assertIn('whole number', errors, result['errors'])
        self.assertEqual(
            _campaign(live_id), before, 'a refused save must store nothing: the old limits stay'
        )

    def test_a_blank_limit_stores_null_rather_than_zero_or_the_old_value(self):
        database.sql(
            'update campaigns set daily_cap = 5, min_gap_min = 15 where id = %s', (live_id,)
        )

        result = self.probe(
            RENDER_AND_POST_ERRORS,
            PROBE_ROUTE='admin:social_campaigns_change',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_OVERRIDES=json.dumps({'daily_cap': '', 'min_gap_min': ''}),
        )
        self.assertEqual(
            result['status'], 302, f'the save must redirect, not re-render: {result["errors"]}'
        )
        row = _campaign(live_id)
        self.assertIsNone(row['daily_cap'], 'a blank daily_cap must store NULL, not 0')
        self.assertIsNone(row['min_gap_min'], 'a blank min_gap_min must store NULL, not 0')



    def test_a_ramp_of_zero_or_text_is_a_form_error_and_blank_stores_null(self):
        # `ramp_days` has no measured-zero state: the database's CHECK is `>= 1`, so 0 must be
        # refused by the FORM (`MinValueValidator(1)`) and never reach it as an IntegrityError page.
        database.sql('update campaigns set ramp_days = 5 where id = %s', (live_id,))
        before = _campaign(live_id)

        for bad, message in (('0', 'greater than or equal to 1'), ('abc', 'whole number')):
            result = self.probe(
                RENDER_AND_POST_ERRORS,
                PROBE_ROUTE='admin:social_campaigns_change',
                PROBE_ARGS=json.dumps([str(live_id)]),
                PROBE_OVERRIDES=json.dumps({'ramp_days': bad}),
            )
            self.assertIn('ramp_days', result['rendered_fields'], result['rendered_fields'])
            self.assertEqual(result['status'], 200, f'ramp_days {bad!r} must re-render the form')
            self.assertIn(message, ' | '.join(result['errors']), result['errors'])
            self.assertEqual(
                _campaign(live_id), before, f'a refused ramp_days {bad!r} must store nothing'
            )

        result = self.probe(
            RENDER_AND_POST_ERRORS,
            PROBE_ROUTE='admin:social_campaigns_change',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_OVERRIDES=json.dumps({'ramp_days': ''}),
        )
        self.assertEqual(
            result['status'], 302, f'the save must redirect, not re-render: {result["errors"]}'
        )
        self.assertIsNone(_campaign(live_id)['ramp_days'], 'a blank ramp_days must store NULL, not 0')


WINDOW_COLUMNS = ('send_tz', 'send_from_hour', 'send_until_hour', 'send_days')
NO_WINDOW = {'send_tz': None, 'send_from_hour': None, 'send_until_hour': None, 'send_days': None}


def _window(campaign_id):
    row = _campaign(campaign_id)
    return {column: row[column] for column in WINDOW_COLUMNS}


class CampaignSendWindowTest(CampaignChangelistTestCase):
    """Claim 12: the send window, set and read back on the admin.

    The four columns are what `soc approved` reads to decide WHEN a campaign is
    handed out (`CAMPAIGN_SEND_WINDOW_SQL`). All four NULL is "no rule", and the
    form must never turn that into a rule by accident: `'{}'` in `send_days`
    matches no day, so a campaign whose NULL array was rewritten as `'{}'` by an
    unedited save would silently stop sending.
    """

    def tearDown(self):
        if database is not None:
            database.sql(
                'update campaigns set send_tz = null, send_from_hour = null,'
                ' send_until_hour = null, send_days = null where id in (%s, %s)',
                (live_id, paused_id),
            )

    def save(self, overrides, drop=()):
        result = self.probe(
            RENDER_AND_POST_ERRORS,
            PROBE_ROUTE='admin:social_campaigns_change',
            PROBE_ARGS=json.dumps([str(live_id)]),
            PROBE_OVERRIDES=json.dumps(overrides),
            PROBE_DROP=json.dumps(list(drop)),
        )
        self.assertEqual(result['get_status'], 200, 'the change form must render')
        # `send_days` is a checkbox set: unticked, a browser submits nothing, so it is
        # not among the rendered fields of a campaign without days.
        for column in WINDOW_COLUMNS[:3]:
            self.assertIn(column, result['rendered_fields'], result['rendered_fields'])
        return result

    def assertSaved(self, result):
        self.assertEqual(
            result['status'], 302, f'the save must redirect, not re-render: {result["errors"]}'
        )

    def assertRefused(self, result, message):
        self.assertEqual(result['status'], 200, 'a refused save re-renders the form')
        self.assertIn(message, ' | '.join(result['errors']), result['errors'])
        self.assertEqual(_window(live_id), NO_WINDOW, 'a refused save must store nothing')

    def test_an_unedited_save_of_a_window_less_campaign_leaves_all_four_null(self):
        # The array is the trap: an unticked checkbox set submits nothing, and
        # a naive `[]` would be stored as '{}' (`= any('{}')` is false, so the
        # campaign would never send). NULL = every day.
        self.assertEqual(_window(live_id), NO_WINDOW)
        self.assertSaved(self.save({}))
        self.assertEqual(_window(live_id), NO_WINDOW)

    def test_a_window_saved_in_any_order_is_stored_in_week_order_and_round_trips(self):
        self.assertSaved(
            self.save(
                {
                    'send_tz': 'Europe/Berlin',
                    'send_from_hour': '9',
                    'send_until_hour': '17',
                    'send_days': ['fri', 'mon', 'thu', 'tue', 'wed'],
                }
            )
        )
        stored = {
            'send_tz': 'Europe/Berlin',
            'send_from_hour': 9,
            'send_until_hour': 17,
            'send_days': ['mon', 'tue', 'wed', 'thu', 'fri'],
        }
        self.assertEqual(_window(live_id), stored)
        # What the page then renders is what a second, unedited save submits:
        # the stored window must survive it (the ticked boxes come back).
        again = self.save({})
        self.assertSaved(again)
        self.assertEqual(_window(live_id), stored)
        self.assertEqual(
            again['rendered']['send_days'],
            ['mon', 'tue', 'wed', 'thu', 'fri'],
            'the form must render the stored days ticked',
        )

    def test_clearing_every_day_stores_null_not_an_empty_array(self):
        database.sql(
            "update campaigns set send_tz = 'UTC', send_from_hour = 8, send_until_hour = 20,"
            " send_days = array['mon','tue'] where id = %s",
            (live_id,),
        )
        self.assertSaved(self.save({}, drop=['send_days']))
        self.assertEqual(
            _window(live_id),
            {'send_tz': 'UTC', 'send_from_hour': 8, 'send_until_hour': 20, 'send_days': None},
            'no day ticked must store NULL (every day): an empty array would never send',
        )

    def test_clearing_the_zone_hours_and_days_together_stores_null_in_all_four(self):
        database.sql(
            "update campaigns set send_tz = 'UTC', send_from_hour = 8, send_until_hour = 20,"
            " send_days = array['sat'] where id = %s",
            (live_id,),
        )
        self.assertSaved(
            self.save(
                {'send_tz': '', 'send_from_hour': '', 'send_until_hour': ''}, drop=['send_days']
            )
        )
        self.assertEqual(_window(live_id), NO_WINDOW, 'a blank zone must be NULL, not an empty string')

    def test_a_zone_alone_is_a_window_open_all_day_every_day(self):
        self.assertSaved(self.save({'send_tz': 'Asia/Tokyo'}))
        self.assertEqual(_window(live_id), {**NO_WINDOW, 'send_tz': 'Asia/Tokyo'})

    def test_a_zone_the_database_does_not_know_is_a_form_error(self):
        self.assertRefused(
            self.save({'send_tz': 'Mars/Olympus_Mons'}), 'Not a time zone the database knows'
        )

    def test_hours_without_a_zone_are_a_form_error(self):
        self.assertRefused(
            self.save({'send_from_hour': '9', 'send_until_hour': '17'}), 'Give a time zone'
        )

    def test_days_without_a_zone_are_a_form_error(self):
        self.assertRefused(self.save({'send_days': ['mon', 'tue']}), 'Give a time zone')

    def test_only_one_of_the_two_hours_is_a_form_error(self):
        for overrides in (
            {'send_tz': 'UTC', 'send_from_hour': '9'},
            {'send_tz': 'UTC', 'send_until_hour': '17'},
        ):
            with self.subTest(overrides=overrides):
                self.assertRefused(self.save(overrides), 'Give both hours or neither')

    def test_a_start_hour_not_before_the_end_hour_is_a_form_error(self):
        # No wrap past midnight: 22-6 is refused, and so is the empty window 9-9.
        for start, end in (('17', '9'), ('9', '9'), ('22', '6')):
            with self.subTest(start=start, end=end):
                self.assertRefused(
                    self.save({'send_tz': 'UTC', 'send_from_hour': start, 'send_until_hour': end}),
                    'must be after the start hour',
                )

    def test_a_start_of_24_and_an_end_of_0_are_form_errors_not_check_violations(self):
        result = self.save({'send_tz': 'UTC', 'send_from_hour': '24', 'send_until_hour': '0'})
        self.assertRefused(result, 'less than or equal to 23')
        self.assertIn('greater than or equal to 1', ' | '.join(result['errors']), result['errors'])

    def test_an_end_of_24_is_midnight_and_is_accepted(self):
        self.assertSaved(
            self.save({'send_tz': 'UTC', 'send_from_hour': '0', 'send_until_hour': '24'})
        )
        self.assertEqual(
            _window(live_id),
            {**NO_WINDOW, 'send_tz': 'UTC', 'send_from_hour': 0, 'send_until_hour': 24},
        )

    def test_the_changelist_cell_reads_the_window_and_the_empty_marker_without_one(self):
        database.sql(
            "update campaigns set send_tz = 'Europe/Berlin', send_from_hour = 9,"
            " send_until_hour = 17, send_days = array['mon','tue','wed','thu','fri']"
            " where id = %s",
            (paused_id,),
        )
        cells = {
            self.campaign_cell(row, 'name'): self.campaign_cell(row, 'send_window')
            for row in self.campaign_rows()
        }
        self.assertEqual(cells[PAUSED_CAMPAIGN], 'Europe/Berlin 09-17 mon-fri')
        self.assertEqual(cells[LIVE_CAMPAIGN], '-', 'no send_tz is no window: the empty marker')

    def test_a_null_half_reads_any_hour_or_every_day_and_days_read_as_runs(self):
        for sql, expected in (
            ("send_tz = 'Asia/Tokyo'", 'Asia/Tokyo any hour every day'),
            (
                "send_tz = 'UTC', send_from_hour = 0, send_until_hour = 24,"
                " send_days = array['mon','wed','fri']",
                'UTC 00-24 mon,wed,fri',
            ),
            (
                "send_tz = 'UTC', send_days = array['mon','fri','sat','sun']",
                'UTC any hour mon,fri-sun',
            ),
            ("send_tz = 'UTC', send_days = array[]::text[]", 'UTC any hour no day'),
        ):
            with self.subTest(expected=expected):
                database.sql(f'update campaigns set {sql} where id = %s', (paused_id,))
                cells = {
                    self.campaign_cell(row, 'name'): self.campaign_cell(row, 'send_window')
                    for row in self.campaign_rows()
                }
                self.assertEqual(cells[PAUSED_CAMPAIGN], expected)
                database.sql(
                    'update campaigns set send_tz = null, send_from_hour = null,'
                    ' send_until_hour = null, send_days = null where id = %s',
                    (paused_id,),
                )


if __name__ == '__main__':
    unittest.main()
