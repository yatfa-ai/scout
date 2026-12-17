"""The READ surface: every pane of the Node screen is readable in a changelist.

`web/index.html` is the parity reference (knowledge scout-2), and four of its
six panes show content that lives in no `list_display` by default: the reply
text and the person's name for "Replies to us", the question and our answer for
"Market questions", the headline and the message count for "People", the headline
and the pain for "Leads". Without those columns an operator who drops the Node
reader opens one detail page per row to read a single reply, so the columns are
the deliverable and these examples are what pins them.

Reading a row is half of it. The parity reference also puts six anchors in
front of the operator, five of them on tables this admin owns — the person's
profile in "People" and "Leads", the question's source in "Market questions", the
thread for "Replies to us", the publication in "Sent" — and `ClickThroughTest`
is what pins those. (The sixth, the drafts pane's "where to", is served by
`/queue/`.) `LedgerPaneTest` carried the claim that "Sent" "already matched
the ledger pane column for column"; it matched the four *values*, and the
pane's topic is a link while a `TextField` column renders as text, so that
claim is corrected here rather than inherited.

Two halves, for two kinds of claim:

  1. metadata, no database — the six `list_display` sets (the five this slice
     and its predecessor change, plus `Drafts`, which must not change),
     `direction` first in the interactions filter, and an English header plus
     an ordering field on every new column. Read out of
     `admin.site._registry` in a probe subprocess, the precedent of
     `tests/test_drafts_admin_view_only.py`; `django.setup()` needs no
     Postgres.
  2. rendered pages, against a scratch database built from `schema.sql` by
     `tests/_db.py` — because "the reply is readable" is a claim about a cell
     of a rendered changelist, not about a configuration tuple. With no
     reachable Postgres these skip honestly and the suite stays green.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on the page
text. A changelist page contains a row's `__str__` in the checkbox's
`aria-label`, so grepping the HTML for a question's text returns true while the
text sits in no visible column — the exact false pass this module exists to
rule out. Those examples therefore go through `rows_of()`, and the row width is
checked against `list_display` so a broken extractor cannot pass either.

⚠️ Every claim about an ANCHOR is asserted on the extracted `href`, never on
cell text — `rows_of()` strips exactly the attribute the claim is about — so
`ClickThroughTest` reads cell MARKUP through its own probe. Both of its
helpers check the row width first, because a cell is addressed by its
`list_display` index plus the action-checkbox offset: against an admin that is
missing the column, those offsets shift by one and an unchecked read silently
asserts on a *neighbouring* cell, which is how a marker claim can pass without
the column existing at all. The width check alone is not enough on "Sent",
where the link column *replaced* a text column and the row is therefore just
as wide as before, so the marker example reads the same column's live link
first as its own positive control.

`NoQueryPerRowTest` sits in that second half, but its claim is about COST
rather than content: a changelist must not grow a query with its page. It
covers seven of the twelve changelists this admin owns — the five that resolve
something per row, through the two annotated values (the interaction's
resolved person name, the person's message count) and the seven
`list_select_related` foreign-key hops (`interactions.draft`, the message's
own `interactions.campaign` and the thread parent `interactions.in_reply_to`,
then `leads.person`,
`questions.asker`, `drafts.target_person` and `drafts.campaign`), plus
`ledger`, whose only changed column is the replacement anchor, and
`campaigns`, whose own columns are its row's — and `_add_bulk_rows` populates
each of those foreign keys, at every depth a changelist resolves, because a
page of rows with a null one measures nothing (see the warning on that
helper). All five link columns are measured: four read their own row's column
and the fifth (`leads.person_profile_link`) reads the `people` row
`list_select_related` already loads, so no anchor may add a fetch. The ledger
is in `MODELS` for that reason and its bulk rows each store a `url`, so
`url_link` is measured at volume on a page of rendered anchors — the one
changelist whose column set changed by replacement rather than addition is not
the one left unguarded.

The interactions changelist's add-on cell is the one column that example
deliberately leaves unmeasured: it reads the row's own `addon_id` rather than a
`select_related` hop, so the rows that must be measured are rows that NAME an
add-on — the opposite of the bulk rows, which leave it null and therefore cost
nothing to not load. `InteractionsAddonCostTest` seeds those, and
`InteractionsAddonTest` is the content half of the same column: which add-on a
report was filed by, in the cell and in the sidebar.

The eighth, the add-on registry, is measured in `tests/test_admin_addons.py`
instead: its rows carry no foreign key for this module's bulk insert to
populate, and what must not grow with its page is the six figures it counts,
so that module's own cost guard seeds the reports those figures read. The
ninth, the template list, is measured in `tests/test_admin_templates.py`: its
one foreign key (`templates.campaign_id`) is what `list_select_related` loads,
and that module's cost guard seeds its own rows. The tenth, the contact-point list, is
measured in `tests/test_admin_contact_points.py` on the same terms: its one foreign key
(`contact_points.person`) is what `list_select_related` loads. The eleventh, the post list,
is measured in `tests/test_admin_posts.py` the same way (`posts.person`). The twelfth, the channel
list, is measured in `tests/test_admin_channels.py`: it has no foreign key at all, and what must not
grow with its page is the five counts it annotates.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_admin_read_test_{os.getpid()}'

OPERATOR = 'admin-read-tests-operator'

# --- the columns under test ------------------------------------------------

# The listing each changelist must offer. Pinned whole rather than by
# membership: losing a column is as much a regression as never adding one.
LIST_DISPLAY = {
    'Interactions': [
        'id', 'ts', 'network', 'direction', 'kind', 'person_name', 'post_url_link',
        'in_reply_to_name', 'draft', 'campaign_name', 'addon_name', 'text_preview',
    ],
    'Questions': [
        'id', 'date', 'network', 'question_preview', 'url_link', 'asker_or_role', 'to_us',
        'topic', 'answer_preview', 'status',
    ],
    'People': [
        'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status',
        'turn', 'last_sent', 'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state',
        'created_at', 'addon_name',
    ],
    'Leads': [
        'id', 'person', 'person_profile_link', 'reached_on', 'stage', 'in_stage', 'due_back',
        'person_headline', 'pain_preview', 'next_step', 'created_at', 'updated_at',
    ],
    # "Sent"'s own anchor: `url_link` REPLACES the plain `url` column it used
    # to carry, so the address the pane makes clickable is clickable here too.
    'Ledger': ['id', 'at', 'network', 'topic', 'url_link', 'outcome'],
    # Slice 1's listing, kept view-only by slice 2, plus the `campaign` column
    # the campaign spine added: reading a draft's campaign is a read, so it
    # belongs on a view-only admin.
    'Drafts': [
        'id', 'network', 'kind', 'status', 'campaign', 'target_person', 'created_at',
        'sent_at', 'last_failure', 'rejection_reason',
    ],
}

# Every admin-callable column the changelists carry, per model, with the field
# each one must sort by: the content previews and the resolved values first,
# then the five anchors, the "asked by" fallback, and the columns the later
# slices added — the interaction's add-on, the person's turn, the reply's
# parent.
NEW_COLUMNS = {
    'Interactions': {
        'person_name': 'person_label',
        'text_preview': 'text',
        'post_url_link': 'post_url',
        # The row's OWN campaign column, by name: one hop, and no draft needed.
        'campaign_name': 'campaign__name',
        # The row's own add-on column: `addons.name` IS the key, so the cell
        # sorts by the column it reads and joins nothing.
        'addon_name': 'addon',
        # What the reply answers, sorted by the parent row's own ts: one hop,
        # and `list_select_related` carries the join.
        'in_reply_to_name': 'in_reply_to__ts',
    },
    'Questions': {
        'question_preview': 'question',
        'answer_preview': 'yatfa_answer',
        'url_link': 'url',
        'asker_or_role': 'asker',
    },
    'People': {
        'headline_preview': 'headline',
        'interaction_count': 'interaction_total',
        'profile_link': 'profile',
        # Whose turn it is with a person, sorted by the direction of their
        # latest message — an annotation like the count above it, so the header
        # sorts without a per-row query.
        'turn': 'last_direction',
        # The person's research columns (`soc person` writes them): `job_hunting` is three-state,
        # and the cell sorts by the column it reads.
        'job_hunting_state': 'job_hunting',
        # Who filed the person: the row's own add-on column, sorted by what it reads.
        'addon_name': 'addon',
    },
    'Leads': {
        # The date the lead reached its stage; the cell adds whole days on the database clock.
        'in_stage': 'stage_at',
        # The date a deferred lead is due back; the cell adds whole days from the database date.
        'due_back': 'deferred_until',
        'person_headline': 'person__headline',
        'pain_preview': 'pain',
        'person_profile_link': 'person__profile',
    },
    'Ledger': {'url_link': 'url'},
    # The last send attempt that did not go out, sorted by when it failed.
    'Drafts': {'last_failure': 'failed_at', 'rejection_reason': 'skip_reason'},
}

MODEL_URLS = {
    'Interactions': 'interactions',
    'Questions': 'questions',
    'People': 'people',
    'Leads': 'leads',
    'Ledger': 'ledger',
    'Drafts': 'drafts',
}

# Django renders the action checkbox as a row's first cell only on a changelist
# that offers an action, and `DraftsAdmin` offers none: dropping its delete
# permission empties `get_actions`. So a drafts row is one cell narrower than
# every other model's, and the width control and the cell offsets below read
# that difference from here rather than assuming a checkbox everywhere.
ACTION_CHECKBOX = {model: 0 if model == 'Drafts' else 1 for model in LIST_DISPLAY}

LATIN = set('abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ')

# --- fixture ---------------------------------------------------------------

PEOPLE = [
    # id, name, network, headline, profile
    (
        'li:anna',
        'Anna Petrova',
        'linkedin',
        'CTO of a mid-size product, lives in approvals',
        # The one term in the fixture that appears only in a profile, so
        # searching for it proves the profile itself is searchable.
        'https://example.test/profile/anna-petrova',
    ),
    (
        'li:boris',
        'Boris Smirnov',
        'linkedin',
        'data engineer, writes about pipelines',
        # A real profile, stored the way a person types one. `people.profile`
        # is free-text, so this is not a URL and must not become an `href`.
        'linkedin.com/in/boris',
    ),
    # No headline, no profile and no interaction: the "nothing stored" cells
    # and the zero.
    ('x:vera', 'Vera Kuznetsova', 'x', None, None),
    # The two values the scheme check and the escaping exist for. Nothing
    # stops an operator pasting either into a free-text column.
    ('li:script', 'Sergey Scriptov', 'linkedin', None, 'javascript:alert(1)'),
    (
        'li:quoted',
        'Kirill Quotes',
        'linkedin',
        None,
        'https://example.test/q"onmouseover="alert(1)',
    ),
]
ANNA_HEADLINE = PEOPLE[0][3]
ANNA_PROFILE = PEOPLE[0][4]
# The term that is in Anna's profile and in no other column of any row.
PROFILE_ONLY_TERM = 'anna-petrova'
NO_SCHEME_PROFILE = PEOPLE[1][4]
SCRIPT_PROFILE = PEOPLE[3][4]
QUOTED_PROFILE = PEOPLE[4][4]

# An id that is in no `people` row. Real in this data: `interactions.person` is
# free-form text with no foreign key, so the name must fall back to the id.
GHOST = 'rd:ghost'

REPLY_TEXT = 'Yes, that is exactly what hurts: approval takes days.'
LONG_REPLY = (
    'A long reply that obviously does not fit in one list cell, because '
    'it has more than ninety characters in a row and this is exactly the case that has to be truncated.'
)
OUT_TEXT = 'our comment under their post'
# A second message of ours, this one sent under a campaign: the history's
# campaign cell can only be read on a row whose draft names one, and
# `i-anna-out` keeps naming the campaign-less fixture draft so the other
# empty case stays rendered beside it.
CAMPAIGNED_OUT_TEXT = 'our comment, sent under a campaign'
BORIS_TEXT = 'short: interesting, tell me more'

# "Replies to us" renders "thread" → `i.post_url`: the thread the reply sits in,
# which is where answering it happens.
THREAD_URL = 'https://example.test/thread/anna'

INTERACTIONS = [
    # id, direction, kind, person, text, post_url
    ('i-anna-in', 'in', 'reply', 'li:anna', REPLY_TEXT, THREAD_URL),
    ('i-ghost-in', 'in', 'comment', GHOST, 'written by someone we have not recorded yet',
     'https://example.test/thread/ghost'),
    # No person and no thread: the two empty markers on one row.
    ('i-anon-in', 'in', 'reply', None, LONG_REPLY, None),
    ('i-anna-out', 'out', 'comment', 'li:anna', OUT_TEXT, 'https://example.test/thread/ours'),
    # Ours too, but its draft belongs to the fixture campaign, so this is the
    # row whose campaign cell carries a name. Its person is the unrecorded id
    # on purpose: a message count is asserted per person, and this row must
    # not move one.
    ('i-camp-out', 'out', 'comment', GHOST, CAMPAIGNED_OUT_TEXT,
     'https://example.test/thread/campaign'),
    ('i-boris-in', 'in', 'reply', 'li:boris', BORIS_TEXT, None),
]
# Which of our own messages names a campaign (its own `campaign_id`, set as
# `soc sent` sets it from the draft): every other row names none, so the
# changelist renders both the campaign's name and the honestly empty cases.
CAMPAIGNED_OUT = {'i-camp-out'}
# Expected message count per person: `select count(*) ... where person = id`.
EXPECTED_COUNTS = {'li:anna': 2, 'li:boris': 1, 'x:vera': 0}

# The add-on a report was filed by, for the two attribution examples: two
# registered add-ons and three reports between them — two sends and a reply,
# which is the shape `AddonsAdmin`'s figures count ("runner-a: 1 send,
# 1 reply"). The fourth row names NOBODY, which is how every report written
# before attribution existed reads.
ADDON_A = 'runner-a'
ADDON_B = 'runner-b'
ADDONS = (ADDON_A, ADDON_B)
ADDON_NOTE = 'sends approved comments'

# id, direction, addon, ts. Distinct stamps on purpose: the changelist orders
# by `-ts`, so equal ones would leave the filtered page's order to the
# database and the examples below could not state which row comes first.
ADDON_INTERACTIONS = [
    ('i-addon-out-a', 'out', ADDON_A, '2026-11-22 09:00'),
    ('i-addon-out-b', 'out', ADDON_B, '2026-11-22 10:00'),
    ('i-addon-in-a', 'in', ADDON_A, '2026-11-22 11:00'),
    ('i-addon-anon', 'in', None, '2026-11-22 12:00'),
]
# What the `runner-a` choice must return: its reply and its send, newest first.
RUNNER_A_ROWS = ['i-addon-in-a', 'i-addon-out-a']

ADDON_REPORT_TEXT = 'a report filed by an add-on'
# The recipient the seeded reports name, in no `people` row on purpose: a
# message count is asserted per person (`EXPECTED_COUNTS`), so a report
# addressed to Anna would move one while the attribution examples are live.
ADDON_RECIPIENT = 'rd:runner-target'

QUESTION_TEXT = 'How do you measure the payback of agents when they write code?'
ANSWER_TEXT = 'There is a ledger and an approval queue; we count by what was sent.'
UNANSWERED_QUESTION = 'Who is responsible when an agent makes a mistake?'

ANONYMOUS_QUESTION = 'And who even asked this? We did not record it.'
# `questions.asker_role` is the free text the pane falls back to with
# `q.asker_name || q.asker_role`.
ANONYMOUS_ASKER_ROLE = 'startup founder'
UNATTRIBUTED_QUESTION = 'And this one has no person and no role.'

# "Market questions" anchors the question itself to `q.url`.
QUESTION_URL = 'https://example.test/question/roi'

QUESTIONS = [
    # id, asker, asker_role, to_us, question, answer, topic, url
    ('q-roi', 'li:anna', None, True, QUESTION_TEXT, ANSWER_TEXT, 'ROI', QUESTION_URL),
    ('q-blame', 'li:boris', None, False, UNANSWERED_QUESTION, None, 'responsibility',
     'https://example.test/question/blame'),
    # No asker, but a role: `questions.asker` is nullable, so loading the
    # person with the question must keep the join a LEFT OUTER one and this
    # row must still be on the page — with the role in "asked by", which is
    # what the Node pane shows, and no link in "link".
    ('q-anon', None, ANONYMOUS_ASKER_ROLE, False, ANONYMOUS_QUESTION, None, 'no author', None),
    # Neither: nothing is stored about who asked, so the column has nothing to
    # fall back to and the admin's own marker is the honest cell.
    ('q-void', None, None, False, UNATTRIBUTED_QUESTION, None, 'no author and no role', None),
]

PAIN_TEXT = 'every approval is a three-day email thread'

LEADS = [
    # person, stage, pain, next_step
    ('li:anna', 'talking', PAIN_TEXT, 'send a queue review'),
    ('x:vera', 'candidate', None, 'comment on her post'),
]

# The campaign the targeted draft names, so the drafts changelist renders a
# campaign cell at all and `list_select_related` has something to load.
CAMPAIGN_NAME = 'Design partners, December'
CAMPAIGN_PURPOSE = 'find five teams that live in approvals'

DRAFT_BODY = 'a draft to check that drafts stay read-only'
# A second draft, addressed to someone: `drafts.target_person` is nullable, so
# the fixture draft above shows the empty marker and this one shows the
# person's own label — loading the person with the draft must leave both cells
# exactly as they were.
TARGETED_DRAFT_BODY = 'a draft with a recipient: the cell shows the person, not their id'
TARGETED_DRAFT_PERSON = 'li:anna'

# "Sent" renders ledger rows, and it anchors each row's topic to `l.url`:
# `LedgerAdmin` matched that pane's four *values* before this slice, with the
# address itself as escaped text. Two rows, so both the anchor and the missing
# link are rendered rather than assumed.
LEDGER = ('2026-11-19 12:00', 'linkedin', 'approval queue', 'response: three comments')
LEDGER_URL = 'https://example.test/post'
LEDGER_NO_URL = ('2026-11-18 09:00', 'x', 'thread without a link', 'silence')

# How many rows the volume example adds per table: enough to fill the
# changelist page, so a per-row query would be unmissable.
BULK_ROWS = 120
BULK_PREFIX = 'bulk'

# --- probes ----------------------------------------------------------------

READ_ADMIN_LISTING = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Drafts, Interactions, Leads, Ledger, People, Questions


def filter_name(entry):
    # `list_filter` entries are field names, filter classes, or
    # `(field, filter class)` pairs; only the first is JSON-serializable as it
    # stands, and the class form is what the People changelist's "whose turn"
    # filter is.
    if isinstance(entry, type):
        return entry.__name__
    if isinstance(entry, (tuple, list)):
        return '%s:%s' % (entry[0], entry[1].__name__)
    return entry


def read(model):
    model_admin = admin.site._registry[model]
    columns = {}
    for name in model_admin.list_display:
        column = getattr(model_admin, name, None)
        if callable(column):
            columns[name] = {
                'description': getattr(column, 'short_description', None),
                'ordering': getattr(column, 'admin_order_field', None),
            }
    return {
        'list_display': list(model_admin.list_display),
        'list_filter': [filter_name(entry) for entry in model_admin.list_filter],
        'list_select_related': list(getattr(model_admin, 'list_select_related', None) or []),
        'ordering': list(model_admin.ordering or []),
        'columns': columns,
    }


print(json.dumps({
    m.__name__: read(m)
    for m in (Interactions, Questions, People, Leads, Ledger, Drafts)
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

OPERATOR = 'admin-read-tests-operator'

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


def changelist_url(model):
    return reverse('admin:social_%s_changelist' % model)


def changelist(model, query='', client=None):
    client = client or operator_client()
    response = client.get(changelist_url(model) + query)
    body = response.content.decode('utf-8')
    return {'status': response.status_code, 'rows': rows_of(body), 'html': body}


SECTION = re.compile(r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', re.S)
CHOICE = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)


def sidebar_of(body):
    # Every filter section with the choices it offers, as (href, label) pairs.
    # An empty list when the changelist filters nothing: a claim that the
    # sidebar offers a choice must fail there, not pass on a query string the
    # example composed for itself.
    if '<nav id="changelist-filter"' not in body:
        return []
    nav = body.split('<nav id="changelist-filter"')[1].split('</nav>')[0]
    return [
        {
            'title': title,
            'choices': [
                (entities.unescape(href), text_of(label))
                for href, label in CHOICE.findall(section)
            ],
        }
        for title, section in SECTION.findall(nav)
    ]
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='admin-read-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
page = changelist(os.environ['PROBE_MODEL'], os.environ.get('PROBE_QUERY', ''))
print(json.dumps({
    'status': page['status'],
    'rows': rows_of(page['html']),
    # The sidebar as rendered, section by section: a filter claim is a claim
    # about a LINK, and the lookup name in its `href` is Django's to choose.
    'filters': sidebar_of(page['html']),
    'html': page['html'],
}))
"""

# A click-through claim is a claim about an `href`, and `rows_of()` strips
# exactly that attribute away, so this returns each row's cells as MARKUP.
# The stripped cells ride along so a row can still be found by its id, and
# the width control in `ClickThroughTest.markup_page` reads both.
RENDER_CELL_MARKUP = HTTP_PRELUDE + """
client = operator_client()
response = client.get(changelist_url(os.environ['PROBE_MODEL']))
body = response.content.decode('utf-8')
table = body.split('<tbody>')[1].split('</tbody>')[0] if '<tbody>' in body else ''
print(json.dumps({
    'status': response.status_code,
    'rows': [
        {'text': [text_of(cell) for cell in CELL.findall(row)], 'markup': CELL.findall(row)}
        for row in ROW.findall(table)
    ],
    # The page as a whole, for the claim that a rejected scheme reaches no
    # `href` anywhere on it rather than merely not reaching its own cell.
    'html': body,
}))
"""

# One warm-up request, then the measured one: the session and user lookups are
# the same in both volumes, so what is left to vary is the row count.
QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
out = {}
for model in json.loads(os.environ['PROBE_MODELS']):
    url = changelist_url(model)
    client.get(url)
    with CaptureQueriesContext(connection) as captured:
        response = client.get(url)
    out[model] = {
        'status': response.status_code,
        'queries': len(captured.captured_queries),
        'rows': len(rows_of(response.content.decode('utf-8'))),
    }
print(json.dumps(out))
"""

# What the operator can actually click: every sortable header Django renders,
# with its label, keyed by the list_display column it belongs to.
SORT_EVERY_COLUMN = HTTP_PRELUDE + """
model = os.environ['PROBE_MODEL']
client = operator_client()
url = changelist_url(model)
head = client.get(url).content.decode('utf-8').split('<thead>')[1].split('</thead>')[0]

out = {}
for header in re.findall(r'<th[^>]*>.*?</th>', head, re.S):
    column = re.search(r'column-(\\w+)', header)
    if column is None:
        continue
    link = re.search(r'href="(\\?o=[^"]*)"', header)
    out[column.group(1)] = {
        'label': text_of(header),
        'sortable': 'sortable' in header.split('>', 1)[0],
        'status': client.get(url + entities.unescape(link.group(1))).status_code if link else None,
    }
print(json.dumps(out))
"""

POST_TO_DRAFTS = HTTP_PRELUDE + """
client = operator_client()
add = client.post(reverse('admin:social_drafts_add'), {})
change = client.post(
    reverse('admin:social_drafts_change', args=[os.environ['PROBE_ID']]), {}
)
listing = client.get(changelist_url('drafts'))
print(json.dumps({
    'add': add.status_code,
    'change': change.status_code,
    'listing': listing.status_code,
}))
"""

# --- scratch database lifecycle -------------------------------------------

database = None
draft_id = None
targeted_draft_id = None
campaign_id = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded.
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
    global draft_id, targeted_draft_id, campaign_id
    for person_id, name, network, headline, profile in PEOPLE:
        database.sql(
            """insert into people (id, name, network, profile, headline, segment, first_seen)
               values (%s, %s, %s, %s, %s, 'founder', '2026-11-01')""",
            (person_id, name, network, profile, headline),
        )
    draft_id = database.sql(
        """insert into drafts (network, kind, status, body) values
           ('linkedin', 'comment', 'waiting', %s) returning id""",
        (DRAFT_BODY,),
    )[0]['id']
    campaign_id = database.sql(
        'insert into campaigns (name, purpose) values (%s, %s) returning id',
        (CAMPAIGN_NAME, CAMPAIGN_PURPOSE),
    )[0]['id']
    targeted_draft_id = database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body) values
           ('linkedin', 'comment', 'waiting', %s, %s, %s) returning id""",
        (TARGETED_DRAFT_PERSON, campaign_id, TARGETED_DRAFT_BODY),
    )[0]['id']
    for interaction_id, direction, kind, person, text, post_url in INTERACTIONS:
        if direction != 'out':
            # A reply names no draft of ours: `interactions.draft_id` is
            # nullable, and the campaign cell has nothing to reach through.
            interaction_draft = None
        elif interaction_id in CAMPAIGNED_OUT:
            interaction_draft = targeted_draft_id
        else:
            interaction_draft = draft_id
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person, post_url,
                                         text, draft_id, campaign_id)
               values (%s, '2026-11-20 10:00', 'linkedin', %s, %s, %s, %s, %s, %s, %s)""",
            (interaction_id, direction, kind, person, post_url, text, interaction_draft,
             campaign_id if interaction_id in CAMPAIGNED_OUT else None),
        )
    for question_id, asker, asker_role, to_us, question, answer, topic, url in QUESTIONS:
        database.sql(
            """insert into questions (id, date, network, asker, asker_role, to_us, question,
                                      context, yatfa_answer, topic, url, status)
               values (%s, '2026-11-20', 'linkedin', %s, %s, %s, %s, 'question context', %s,
                       %s, %s, 'open')""",
            (question_id, asker, asker_role, to_us, question, answer, topic, url),
        )
    for person, stage, pain, next_step in LEADS:
        database.sql(
            'insert into leads (person, stage, pain, next_step) values (%s, %s, %s, %s)',
            (person, stage, pain, next_step),
        )
    database.sql(
        """insert into ledger (at, network, topic, url, outcome)
           values (%s, %s, %s, %s, %s)""",
        (LEDGER[0], LEDGER[1], LEDGER[2], LEDGER_URL, LEDGER[3]),
    )
    database.sql(
        """insert into ledger (at, network, topic, url, outcome)
           values (%s, %s, %s, NULL, %s)""",
        LEDGER_NO_URL,
    )


def _register_addon(name, note=None):
    """Register an add-on, as `soc addon <name>` does; `note` is optional."""
    database.sql('insert into addons (name, note) values (%s, %s)', (name, note))


def _file_report(interaction_id, direction, addon, ts, text=ADDON_REPORT_TEXT):
    """The interaction `soc sent` (out) or `soc inbound` (in) writes for `addon`.

    An out row names the plain fixture draft, exactly as the fixture's own
    campaign-less send does, and a reply names none — so both rows render the
    way the rows beside them already do and only the add-on cell is new.
    """
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text,
                                      draft_id, addon)
           values (%s, %s, 'linkedin', %s, %s, %s, %s, %s, %s)""",
        (
            interaction_id,
            ts,
            direction,
            'comment' if direction == 'out' else 'reply',
            ADDON_RECIPIENT,
            text,
            draft_id if direction == 'out' else None,
            addon,
        ),
    )


def seed_addon_reports(case):
    """The two add-ons and the four reports the attribution examples read.

    `case.addCleanup` removes them, so no other example in this module ever
    sees a page with an add-on column filled in.
    """
    for name in ADDONS:
        _register_addon(name, ADDON_NOTE)
    for interaction_id, direction, addon, ts in ADDON_INTERACTIONS:
        _file_report(interaction_id, direction, addon, ts)
    case.addCleanup(_remove_addon_reports)


def _remove_addon_reports():
    # Referencing rows first: `interactions.addon` carries no `ON DELETE`, so
    # the database refuses an add-on that a report still names.
    database.sql(
        'delete from interactions where id = any(%s)',
        ([row[0] for row in ADDON_INTERACTIONS],),
    )
    database.sql('delete from addons where name = any(%s)', (list(ADDONS),))


# The cost example's own rows, keyed by a prefix nothing else uses: an add-on
# `cost:a:<n>` and the report `cost:r:<n>` that names it, so a range of them is
# one statement to add, re-attribute or remove.
COST_ADDON_PREFIX = 'cost:a:'
COST_REPORT_PREFIX = 'cost:r:'


def _add_cost_addons(first, last):
    """Register add-ons `first`..`last`, one per report that will name one."""
    database.sql(
        """insert into addons (name)
           select %s || g from generate_series(%s::int, %s::int) g""",
        (COST_ADDON_PREFIX, first, last),
    )


def _add_cost_reports(first, last, addon):
    """Reports `first`..`last`, every one filed by `addon`, dated onto page 1."""
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text, addon)
           select %s || g, '2026-12-01 10:00', 'linkedin', 'out', 'comment', %s, %s, %s
           from generate_series(%s::int, %s::int) g""",
        (COST_REPORT_PREFIX, ADDON_RECIPIENT, ADDON_REPORT_TEXT, addon, first, last),
    )


def _reattribute_cost_reports(first, last):
    """Report `n` names add-on `n`: one add-on per row, none shared."""
    database.sql(
        """update interactions set addon = %s || g
           from generate_series(%s::int, %s::int) g
           where interactions.id = %s || g""",
        (COST_ADDON_PREFIX, first, last, COST_REPORT_PREFIX),
    )


def _delete_cost_rows(first, last):
    # Referencing rows first: `interactions.addon` carries no `ON DELETE`, so
    # the database refuses an add-on that a report still names.
    database.sql(
        'delete from interactions where id = any(%s)',
        ([f'{COST_REPORT_PREFIX}{n}' for n in range(first, last + 1)],),
    )
    database.sql(
        'delete from addons where name = any(%s)',
        ([f'{COST_ADDON_PREFIX}{n}' for n in range(first, last + 1)],),
    )


def _remove_cost_rows():
    # The prefix match covers every phase the example can leave behind, since
    # it only ever adds rows and the last phase deletes a range of them.
    database.sql('delete from interactions where id like %s', (f'{COST_REPORT_PREFIX}%',))
    database.sql('delete from addons where name like %s', (f'{COST_ADDON_PREFIX}%',))


def _add_bulk_rows(volume):
    """`volume` more people, each with one interaction, lead, question and
    draft, plus `volume` campaigns (one per bulk draft) and `volume` ledger
    rows (which hang off no person).

    ⚠️ Every bulk row POPULATES the foreign key its changelist displays — each
    question's `asker`, each draft's `target_person` AND `campaign_id`, and
    each interaction's `draft_id` and its `in_reply_to` parent. A bulk row
    with a null foreign key costs no
    per-row query, so seeding them empty would fill the measured page with
    cheap rows and the example would pass over a live N+1 — and worse, the
    cheap rows displace the fixture off page 1, which can make the count
    *fall*. The drafts changelist now renders two foreign-key columns, so both
    are populated here: a null `campaign_id` would leave the newer of the two
    unmeasured.

    ⚠️ That rule has a DEPTH, and the depth is as blinding as a null: a
    changelist that resolves three foreign keys needs ALL THREE populated. The
    interactions changelist renders the draft, the message's own campaign AND
    the parent a reply threads to, so these rows name `targeted_draft_id`,
    carry the fixture `campaign_id` and point their `in_reply_to` at the
    fixture out row `i-camp-out`: a null one resolves to `None` for free,
    exactly like a null `draft_id` here — and a page of nulls would measure
    nothing, because the column's accessor never touches a null parent.
    Measured against an admin whose `list_select_related` leaves `campaign`
    out, the example fails on the per-row fetch it would hide (`107 != 8` in
    the same harness before the column existed); against one that leaves
    `in_reply_to` out it fails the same way on the parents these rows name.
    A FALLING count would be the displacement this warning opened with — cheap
    rows pushing the one that had to be resolved off page 1 — never a reading
    of the hop.
    """
    database.sql(
        """insert into people (id, name, network, headline, first_seen)
           select %s || ':' || g, 'Bulk ' || g, 'linkedin', 'headline ' || g, '2026-11-01'
           from generate_series(1, %s) g""",
        (BULK_PREFIX, volume),
    )
    # `targeted_draft_id`, the fixture `campaign_id` and the fixture out row
    # `i-camp-out` as the thread parent: the interactions changelist renders
    # the draft, the message's own campaign AND the reply's parent, so the
    # bulk rows must name all three (see the depth warning above).
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text, draft_id,
                                     campaign_id, in_reply_to)
           select %s || '-i:' || g, '2026-11-21 10:00', 'linkedin', 'in', 'reply',
                  %s || ':' || g, 'bulk text ' || g, %s, %s, 'i-camp-out'
           from generate_series(1, %s) g""",
        (BULK_PREFIX, BULK_PREFIX, targeted_draft_id, campaign_id, volume),
    )
    database.sql(
        """insert into leads (person, stage, pain, next_step)
           select %s || ':' || g, 'candidate', 'bulk pain ' || g, 'step'
           from generate_series(1, %s) g""",
        (BULK_PREFIX, volume),
    )
    # Dated a day after the fixture questions, so `-date` puts the rows that
    # name an asker on the measured page rather than behind it.
    database.sql(
        """insert into questions (id, date, network, asker, to_us, question, topic, status)
           select %s || '-q:' || g, '2026-11-21', 'linkedin', %s || ':' || g, false,
                  'bulk question ' || g, 'bulk topic', 'open'
           from generate_series(1, %s) g""",
        (BULK_PREFIX, BULK_PREFIX, volume),
    )
    # `campaigns.id` is a `bigserial`, so these rows are keyed by their `name`,
    # which `campaigns_name_uniq` makes unique per row anyway. One campaign per
    # bulk draft: a page of drafts all naming the SAME campaign would still
    # cost a query per row without `list_select_related` (Django caches a
    # related object per instance, not per id), but distinct targets is what
    # the sibling rows do and it keeps the measurement honest if that ever
    # changes.
    database.sql(
        """insert into campaigns (name, purpose)
           select %s || ': campaign ' || g, 'bulk purpose ' || g
           from generate_series(1, %s) g""",
        (BULK_PREFIX, volume),
    )
    # `drafts.id` is a `bigserial`, so these rows cannot carry the `bulk:`
    # prefix the others key on — `_remove_bulk_rows` finds them by their
    # `target_person` instead. `kind` and `status` are the fixture draft's own
    # values, which the table's CHECK constraints accept.
    database.sql(
        """insert into drafts (network, kind, status, target_person, campaign_id, body)
           select 'linkedin', 'comment', 'waiting', %s || ':' || g,
                  (select id from campaigns where name = %s || ': campaign ' || g),
                  'bulk draft ' || g
           from generate_series(1, %s) g""",
        (BULK_PREFIX, BULK_PREFIX, volume),
    )
    # `ledger.id` is a `bigserial` too and the table carries no foreign key at
    # all, so these rows are keyed by a `topic` prefix. Every one of them
    # stores a `url`, so the page `LedgerAdmin.url_link` is measured on is a
    # page of rendered anchors rather than of empty markers; and they are dated
    # after the fixture rows so `-at` puts them on the measured page.
    database.sql(
        """insert into ledger (at, network, topic, url, outcome)
           select '2026-11-21 10:00', 'linkedin', %s || ': bulk topic ' || g,
                  'https://example.test/post/' || g, 'response'
           from generate_series(1, %s) g""",
        (BULK_PREFIX, volume),
    )


def _remove_bulk_rows():
    # The rows that NAME a bulk person go first: `schema.sql` declares
    # `questions.asker`, `drafts.target_person` and `leads.person` with a bare
    # `REFERENCES people(id)`, so the database refuses to delete a person any
    # of them still points at. (`interactions.person` is free-form text with no
    # foreign key at all, so its own delete is ordered here only for company.)
    database.sql('delete from questions where asker like %s', (f'{BULK_PREFIX}:%',))
    database.sql('delete from drafts where target_person like %s', (f'{BULK_PREFIX}:%',))
    # After the drafts that name them: `drafts.campaign_id` carries no
    # `ON DELETE` either, so the database refuses a campaign a draft points at.
    database.sql('delete from campaigns where name like %s', (f'{BULK_PREFIX}: %',))
    database.sql('delete from leads where person like %s', (f'{BULK_PREFIX}:%',))
    database.sql('delete from interactions where person like %s', (f'{BULK_PREFIX}:%',))
    database.sql('delete from people where id like %s', (f'{BULK_PREFIX}:%',))
    # The ledger rows name no person, so this one is unordered with respect to
    # the rest — it has to happen all the same, because 120 rows dated after
    # the fixture would otherwise displace "Sent"'s own rows off page 1.
    database.sql('delete from ledger where topic like %s', (f'{BULK_PREFIX}:%',))


# --- the metadata half -----------------------------------------------------


class AdminListingTest(unittest.TestCase):
    """No database: the configuration the rendered half then exercises."""

    def setUp(self):
        result = run_probe(
            READ_ADMIN_LISTING, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.admins = json.loads(result.stdout)

    def test_every_changelist_offers_exactly_the_pinned_columns(self):
        self.assertEqual(
            {name: self.admins[name]['list_display'] for name in LIST_DISPLAY},
            LIST_DISPLAY,
        )

    def test_the_content_columns_are_new_rather_than_already_there(self):
        # Positive control for the whole module: if `person_name` and friends
        # were ordinary model fields, every example below would pass without
        # this slice existing. They are admin callables, so they cannot.
        for model, columns in NEW_COLUMNS.items():
            for column in columns:
                with self.subTest(model=model, column=column):
                    self.assertIn(column, self.admins[model]['columns'])

    def test_each_new_column_carries_an_english_header_and_sorts_by_a_field(self):
        for model, columns in NEW_COLUMNS.items():
            for column, ordering in columns.items():
                with self.subTest(model=model, column=column):
                    declared = self.admins[model]['columns'][column]
                    self.assertTrue(
                        LATIN.intersection(declared['description'] or ''),
                        f'{model}.{column} must carry an English header, got '
                        f'{declared["description"]!r}',
                    )
                    self.assertEqual(
                        declared['ordering'],
                        ordering,
                        f'{model}.{column} must stay sortable',
                    )

    def test_the_direction_filter_comes_first_on_interactions(self):
        # "Replies to us" is `direction = 'in'`: one click, not a default view.
        # The campaign sits where `DraftsAdmin` puts its own, and the add-on
        # after it: the figures on the add-on registry count THESE rows, so
        # "which add-on filed this report" is asked of this changelist.
        self.assertEqual(
            self.admins['Interactions']['list_filter'],
            ['direction', 'network', 'kind', 'campaign', 'addon'],
        )

    def test_leads_load_the_person_with_the_lead(self):
        self.assertEqual(self.admins['Leads']['list_select_related'], ['person'])

    def test_interactions_load_the_draft_their_campaign_and_the_reply_parent_with_the_interaction(
        self,
    ):
        # The `draft` column renders the related draft, `campaign_name` reads
        # the row's own `campaign`, and `in_reply_to_name` renders the parent
        # a reply threads to — three separate joins and none covers another,
        # so all three must ride the interaction's own query. Any one missing
        # leaves its column a fetch per row — measured on this harness, a
        # full page went from 8 queries to 107 without the campaign join.
        #
        # `addon` is deliberately ABSENT, and pinning the list whole is what
        # keeps it out: the add-on column reads `obj.addon_id` off the row it
        # already has, so a `select_related` here would buy a join the page
        # never reads (`InteractionsAddonCostTest` measures that cell instead).
        self.assertEqual(
            self.admins['Interactions']['list_select_related'],
            ['draft', 'campaign', 'in_reply_to'],
        )

    def test_questions_load_the_asker_with_the_question(self):
        # The `asker` column renders the related person: without this a full
        # 100-row page costs ~100 queries instead of one join.
        self.assertEqual(self.admins['Questions']['list_select_related'], ['asker'])

    def test_drafts_load_the_campaign_and_the_target_person_with_the_draft(self):
        # Both columns render a related row's own label, so both must ride the
        # draft's own query: a second foreign-key column without this is one
        # more query per row. Reads only: `DraftsAdmin` stays view-only, and
        # `DraftsStayViewOnlyTest` pins it.
        self.assertEqual(
            self.admins['Drafts']['list_select_related'], ['campaign', 'target_person']
        )

    def test_the_drafts_filter_offers_the_campaign(self):
        # "Which campaign" is the question this spine exists to answer, and on
        # a changelist that is a filter rather than a column.
        self.assertEqual(
            self.admins['Drafts']['list_filter'],
            ['status', 'network', 'kind', 'campaign', 'fail_addon', 'FailureOnRecordFilter'],
        )

    def test_leads_keep_their_own_ordering(self):
        # Replicating the Node stage-priority CASE would override the
        # operator's column clicks; that decision is not ours to make.
        self.assertEqual(self.admins['Leads']['ordering'], ['-updated_at'])


# --- the rendered half -----------------------------------------------------


class ChangelistTestCase(unittest.TestCase):
    """Shared fixture handling: skip without a database."""

    model = None

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def changelist(self, model, query=''):
        page = self.probe(RENDER_CHANGELIST, PROBE_MODEL=MODEL_URLS[model], PROBE_QUERY=query)
        self.assertEqual(page['status'], 200)
        self.assertTrue(page['rows'], f'the {model} changelist rendered no row')
        # The extractor control: one cell per column, plus the action checkbox
        # where the changelist offers an action (see ACTION_CHECKBOX).
        expected = len(LIST_DISPLAY[model]) + ACTION_CHECKBOX[model]
        for row in page['rows']:
            self.assertEqual(
                len(row), expected, f'{model} row has {len(row)} cells, expected {expected}'
            )
        return page

    def cell(self, model, row, column):
        """One row's value for a `list_display` column."""
        return row[LIST_DISPLAY[model].index(column) + ACTION_CHECKBOX[model]]

    def filter_choices(self, page, title):
        """One sidebar section's choices, as the `(href, label)` pairs it renders."""
        sections = [section for section in page['filters'] if section['title'] == title]
        self.assertEqual(
            len(sections), 1, f'the sidebar renders no {title!r} filter: {page["filters"]!r}'
        )
        # JSON carries a tuple as a list; the pairs read as pairs again here.
        return [tuple(choice) for choice in sections[0]['choices']]

    def row_with(self, page, model, column, value):
        matches = [r for r in page['rows'] if self.cell(model, r, column) == value]
        self.assertEqual(
            len(matches), 1, f'expected exactly one {model} row with {column} == {value!r}'
        )
        return matches[0]


class InboundPaneTest(ChangelistTestCase):
    """Replies to us": the reply text and who wrote it, in the changelist."""

    def setUp(self):
        super().setUp()
        self.page = self.changelist('Interactions')

    def test_the_reply_text_is_a_cell_of_the_interactions_changelist(self):
        row = self.row_with(self.page, 'Interactions', 'id', 'i-anna-in')
        self.assertEqual(
            self.cell('Interactions', row, 'person_name'),
            'Anna Petrova',
            'the reply must say who wrote it, not which id wrote it',
        )
        self.assertEqual(
            self.cell('Interactions', row, 'text_preview'),
            REPLY_TEXT,
            'the reply must be readable without opening the detail page',
        )

    def test_the_person_shown_is_the_resolved_name_rather_than_the_stored_id(self):
        names = {self.cell('Interactions', r, 'person_name') for r in self.page['rows']}
        self.assertIn('Anna Petrova', names)
        self.assertIn('Boris Smirnov', names)
        self.assertNotIn('li:anna', names, 'the raw id must not be shown for a known person')

    def test_an_id_with_no_people_row_falls_back_to_the_stored_id(self):
        # `rd:ghost` is in no `people` row: the pane shows `person_name || person`.
        row = self.row_with(self.page, 'Interactions', 'id', 'i-ghost-in')
        self.assertEqual(self.cell('Interactions', row, 'person_name'), GHOST)

    def test_an_interaction_with_no_person_shows_the_admin_empty_marker(self):
        row = self.row_with(self.page, 'Interactions', 'id', 'i-anon-in')
        self.assertEqual(self.cell('Interactions', row, 'person_name'), '-')

    def test_a_long_reply_is_truncated_rather_than_dropped(self):
        row = self.row_with(self.page, 'Interactions', 'id', 'i-anon-in')
        shown = self.cell('Interactions', row, 'text_preview')
        self.assertTrue(shown.endswith('…'), f'a long reply must be marked as cut: {shown!r}')
        self.assertLessEqual(len(shown), 91)
        self.assertTrue(LONG_REPLY.startswith(shown[:40]))

    def test_the_direction_filter_narrows_the_list_to_the_replies_to_us(self):
        inbound = self.changelist('Interactions', '?direction=in')
        directions = {self.cell('Interactions', r, 'direction') for r in inbound['rows']}
        self.assertEqual(directions, {'to us'}, 'one click must leave only the inbound replies')
        self.assertEqual(len(inbound['rows']), 4)
        texts = {self.cell('Interactions', r, 'text_preview') for r in inbound['rows']}
        self.assertNotIn(OUT_TEXT, texts, 'our own comment is not an answer to us')


# Two rows that have NO draft and still name a campaign, the point of
# `interactions.campaign_id`: a reply that answers `i-camp-out` (it inherits the
# campaign, as `soc inbound --reply-to` writes it) and a past contact imported
# under a campaign name (`campaign` in interactions.jsonl). Seeded per example
# and removed after it, so no other example sees a changelist with them on it.
CAMPAIGN_REPLY = ('i-camp-reply', 'in', 'reply', 'inherits its parent campaign')
CAMPAIGN_IMPORT = ('i-camp-import', 'out', 'comment', 'imported past contact, filed under a campaign')


def seed_campaigned_rows(case):
    for interaction_id, direction, kind, text in (CAMPAIGN_REPLY, CAMPAIGN_IMPORT):
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text, in_reply_to,
                                         campaign_id)
               values (%s, '2026-11-22 10:00', 'linkedin', %s, %s, %s, %s, %s)""",
            (interaction_id, direction, kind, text,
             'i-camp-out' if interaction_id == CAMPAIGN_REPLY[0] else None, campaign_id),
        )
    case.addCleanup(
        database.sql,
        'delete from interactions where id = any(%s)',
        ([CAMPAIGN_REPLY[0], CAMPAIGN_IMPORT[0]],),
    )


class InteractionsCampaignTest(ChangelistTestCase):
    """The changelist says which campaign a message belongs to.

    The `draft` column beside it renders `Drafts.__str__` ("#9
    linkedin/comment [sent]"), which names the draft and not its campaign, so
    the record could not answer the question the campaign spine exists for.
    The campaign is the message's OWN column (`interactions.campaign_id`, which
    every writer fills), so a reply and an imported past contact — neither has a
    draft — name theirs too, and the sidebar filter selects on the very column
    the cell renders.
    `test_interactions_load_the_draft_and_their_own_campaign_with_the_interaction`
    plus `NoQueryPerRowTest` are what keep that foreign key off the per-row path.
    """

    def setUp(self):
        super().setUp()
        seed_campaigned_rows(self)
        self.page = self.changelist('Interactions')

    def test_a_message_sent_under_a_campaign_names_it_in_its_own_cell(self):
        row = self.row_with(self.page, 'Interactions', 'id', 'i-camp-out')
        self.assertEqual(
            self.cell('Interactions', row, 'campaign_name'),
            CAMPAIGN_NAME,
            'the campaign must be readable without opening the draft',
        )

    def test_a_reply_and_an_imported_row_name_their_campaign_without_a_draft(self):
        for interaction_id in (CAMPAIGN_REPLY[0], CAMPAIGN_IMPORT[0]):
            row = self.row_with(self.page, 'Interactions', 'id', interaction_id)
            self.assertEqual(
                self.cell('Interactions', row, 'draft'),
                '-',
                f'{interaction_id} must carry no draft, or this example proves nothing',
            )
            self.assertEqual(
                self.cell('Interactions', row, 'campaign_name'),
                CAMPAIGN_NAME,
                f'{interaction_id} names its campaign through its own column',
            )

    def test_an_unlinked_reply_and_a_campaign_less_send_show_the_marker(self):
        # Our own message under no campaign: the draft is there, it names no
        # campaign, and "nothing stored" must not read as a campaign.
        uncampaigned = self.row_with(self.page, 'Interactions', 'id', 'i-anna-out')
        self.assertEqual(self.cell('Interactions', uncampaigned, 'campaign_name'), '-')
        # A reply that links nothing: `direction = 'in'` with no parent names
        # no campaign, and that is correct rather than a gap to backfill.
        reply = self.row_with(self.page, 'Interactions', 'id', 'i-anna-in')
        self.assertEqual(self.cell('Interactions', reply, 'campaign_name'), '-')

    def test_the_campaign_filter_returns_the_rows_whose_own_column_names_it(self):
        hrefs = [href for href, _label in self.filter_choices(self.page, 'campaign')]
        self.assertIn(
            f'?campaign__id__exact={campaign_id}',
            hrefs,
            'the sidebar must offer the campaign, named after the column it compares',
        )
        filtered = self.changelist('Interactions', f'?campaign__id__exact={campaign_id}')
        self.assertEqual(
            sorted(self.cell('Interactions', row, 'id') for row in filtered['rows']),
            sorted(['i-camp-out', CAMPAIGN_REPLY[0], CAMPAIGN_IMPORT[0]]),
            'the filter selects the send, the reply and the imported row, and no other',
        )
        self.assertEqual(
            {self.cell('Interactions', row, 'campaign_name') for row in filtered['rows']},
            {CAMPAIGN_NAME},
            'and the column must agree with the filter it was selected by',
        )


# A reply and the out row it answers: the two rows the thread examples read.
# Seeded per example and removed after, so no other example sees a changelist
# with a threaded reply on it. Dated after the fixture rows, so `-ts` puts
# parent and reply on page 1 beside them.
THREAD_PARENT = ('i-thread-parent', 'out', 'comment', 'our comment the reply answers')
THREAD_REPLY = ('i-thread-reply', 'in', 'reply', 'the reply that names its parent')
# The parent's own label, exactly as `Interactions.__str__` renders it
# (`ts network direction/kind`) — the string the "in reply to" cell must carry.
THREAD_PARENT_LABEL = '2026-11-22 12:00 linkedin out/comment'


def seed_threaded_rows(case):
    for interaction_id, direction, kind, text in (THREAD_PARENT, THREAD_REPLY):
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, text, in_reply_to)
               values (%s, '2026-11-22 12:00', 'linkedin', %s, %s, %s, %s)""",
            (interaction_id, direction, kind, text,
             THREAD_PARENT[0] if interaction_id == THREAD_REPLY[0] else None),
        )
    case.addCleanup(
        database.sql,
        'delete from interactions where id = any(%s)',
        ([THREAD_REPLY[0], THREAD_PARENT[0]],),
    )


class InteractionsThreadTest(ChangelistTestCase):
    """The changelist says what each reply answers.

    `interactions.in_reply_to` is the thread link every writer fills (`soc
    inbound --reply-to/--draft` resolves a draft to the out-interaction's id,
    the import carries it in a second pass), and the `draft` column beside the
    new one names only our own half of the correspondence — a reply carries no
    draft, so until this column reading a reply could not tell which of our
    messages it answers. The cell renders the parent row's own
    `Interactions.__str__` label, ts included, so the parent is locatable in
    this same list (ordered `-ts`) without a row-link.
    `test_interactions_load_the_draft_their_campaign_and_the_reply_parent_with_the_interaction`
    plus `NoQueryPerRowTest` are what keep that foreign key off the per-row
    path: the bulk rows `NoQueryPerRowTest` measures name `i-camp-out` as
    their parent, so a missing join grows a query per row there rather than
    passing on a page of null parents.
    """

    def setUp(self):
        super().setUp()
        seed_threaded_rows(self)
        self.page = self.changelist('Interactions')

    def test_a_reply_names_the_message_it_answers_by_the_parents_own_label(self):
        row = self.row_with(self.page, 'Interactions', 'id', THREAD_REPLY[0])
        # A reply carries no draft, so the cell beside it cannot have answered
        # this by side effect: the thread column is what names the parent.
        self.assertEqual(
            self.cell('Interactions', row, 'draft'),
            '-',
            f'{THREAD_REPLY[0]} must carry no draft, or this example proves nothing',
        )
        self.assertEqual(
            self.cell('Interactions', row, 'in_reply_to_name'),
            THREAD_PARENT_LABEL,
            'the reply must name the message it answers, by the label the '
            'parent row itself carries',
        )
        # The label is locatable in this same list: the parent renders a row
        # of its own here, ordered `-ts` like everything else.
        parent = self.row_with(self.page, 'Interactions', 'id', THREAD_PARENT[0])
        self.assertEqual(
            self.cell('Interactions', parent, 'in_reply_to_name'),
            '-',
            'the parent is an out row of ours and names no parent of its own',
        )

    def test_an_unthreaded_reply_and_a_send_show_the_marker(self):
        # `i-anna-out` is a message of ours: every out row threads to nothing.
        # `i-anna-in` is a reply written before `--reply-to` resolved a
        # parent, and none can be guessed for it now.
        for interaction_id in ('i-anna-out', 'i-anna-in'):
            row = self.row_with(self.page, 'Interactions', 'id', interaction_id)
            self.assertEqual(
                self.cell('Interactions', row, 'in_reply_to_name'),
                '-',
                f'{interaction_id} threads to nothing, and "none" must not read as a parent',
            )


class InteractionsAddonTest(ChangelistTestCase):
    """The add-on a report was filed by: in a cell, and in the sidebar.

    `AddonsAdmin` (scout-139) answers "is runner-a sending, and when did it
    last report", but its figures had no way back to the rows they count:
    `interactions.addon` was stored on every attributed report and read on no
    pane, so "runner-a: 1 send, 1 reply" ended at a number. The cell answers
    that question one row at a time and the filter answers it for all of an
    add-on's rows — and they must agree, because the filter selects on the
    very column the cell renders.

    ⚠️ The filter is READ off the rendered sidebar, never composed: Django
    names the lookup after the field the filter compares against, `addons
    .name` is that key, so the link reads `?addon__name__exact=…` and not the
    `?addon__exact=…` the brief expected. A filter dropped from `list_filter`
    renders no such link at all, so these examples fail on that mutant from
    the rendered side while the metadata pin fails from the other.
    """

    def setUp(self):
        super().setUp()
        seed_addon_reports(self)
        self.page = self.changelist('Interactions')

    def test_the_page_names_each_add_on_against_its_own_row(self):
        # The whole page, not one row: a column that named the same add-on on
        # every row — or on none — must not pass by getting one cell right.
        named = {
            self.cell('Interactions', row, 'id'): self.cell('Interactions', row, 'addon_name')
            for row in self.page['rows']
        }
        expected = {interaction_id: '-' for interaction_id, *_ in INTERACTIONS}
        for interaction_id, _direction, addon, _ts in ADDON_INTERACTIONS:
            expected[interaction_id] = '-' if addon is None else addon
        self.assertEqual(
            named, expected, 'every row must name exactly the add-on that filed it'
        )

    def test_the_add_on_filter_returns_exactly_that_add_on_s_rows(self):
        hrefs = [href for href, _label in self.filter_choices(self.page, 'add-on')]
        self.assertIn(
            f'?addon__name__exact={ADDON_A}',
            hrefs,
            'the sidebar must offer runner-a, and name the lookup after the key it '
            'compares against',
        )
        filtered = self.changelist('Interactions', f'?addon__name__exact={ADDON_A}')
        self.assertEqual(
            [self.cell('Interactions', row, 'id') for row in filtered['rows']],
            RUNNER_A_ROWS,
            'the filter must return runner-a\'s reply and its send, and no other row',
        )
        self.assertEqual(
            {self.cell('Interactions', row, 'addon_name') for row in filtered['rows']},
            {ADDON_A},
            'and the column must agree with the filter that selected it',
        )

    def test_the_filter_offers_the_rows_that_name_no_add_on(self):
        # A report filed with no `--addon` is real data rather than a gap, and
        # the empty choice is how an operator reaches those rows. Django
        # labels it with the admin's own empty marker, so the choice says the
        # same word as the cell it finds.
        self.assertIn(('?addon__isnull=True', '-'), self.filter_choices(self.page, 'add-on'))
        unattributed = self.changelist('Interactions', '?addon__isnull=True')
        self.assertEqual(
            {self.cell('Interactions', row, 'id') for row in unattributed['rows']},
            {interaction_id for interaction_id, *_ in INTERACTIONS} | {'i-addon-anon'},
            'the empty choice must return every unattributed report and no attributed one',
        )
        row = self.row_with(unattributed, 'Interactions', 'id', 'i-addon-anon')
        self.assertEqual(
            self.cell('Interactions', row, 'addon_name'), '-', 'nothing stored is the marker'
        )


class InteractionsAddonCostTest(ChangelistTestCase):
    """The add-on cell and its filter cost no statement per row and none per add-on.

    `NoQueryPerRowTest` cannot see this cell, for the reason its own helper
    warns about: a null foreign key costs nothing to not load, so its 120 bulk
    interactions — every one with `addon` NULL — measure the column exactly as
    well as no column at all. The rows measured here NAME an add-on, so
    reading the related object (`obj.addon`, the shape every other FK column
    here uses with `list_select_related`) would cost a fetch per row while
    reading the raw column (`obj.addon_id`) costs none.

    Three renders, one statement count:

      A. one add-on, a full page of rows naming it — a hundred attributed cells;
      B. a hundred add-ons, the same rows re-attributed one each — the same
         cells under a sidebar offering a hundred choices;
      C. one add-on, one attributed row — A's sidebar over a single cell.

    A per-row cost splits C from A; a per-add-on cost splits B from A.
    """

    # The changelist's own page size: enough rows to fill it, so a cost per row
    # is a hundred statements and not one.
    COST_ROWS = 100

    def setUp(self):
        super().setUp()
        self.addCleanup(_remove_cost_rows)

    def statements(self):
        """One render of the interactions changelist: its statements and its rows."""
        measured = self.probe(QUERY_COUNT, PROBE_MODELS=json.dumps(['interactions']))
        page = measured['interactions']
        self.assertEqual(page['status'], 200)
        return page

    def test_the_add_on_cell_and_its_filter_cost_no_statement_per_row_or_per_add_on(self):
        _add_cost_addons(1, 1)
        _add_cost_reports(1, self.COST_ROWS, addon=f'{COST_ADDON_PREFIX}1')
        one_addon = self.statements()

        _add_cost_addons(2, self.COST_ROWS)
        _reattribute_cost_reports(2, self.COST_ROWS)
        hundred_addons = self.statements()

        _delete_cost_rows(2, self.COST_ROWS)
        one_row = self.statements()

        # Positive controls: the three renders differed exactly where a cost
        # could hide, so an equal count is a statement about the page and not
        # about three renders of the same thing.
        self.assertEqual(one_addon['rows'], self.COST_ROWS, 'A must measure a full page')
        self.assertEqual(
            hundred_addons['rows'], self.COST_ROWS, 'B must measure that same page'
        )
        self.assertEqual(
            one_row['rows'], 1 + len(INTERACTIONS), 'C must measure one attributed row'
        )
        self.assertEqual(
            hundred_addons['queries'],
            one_addon['queries'],
            f'the sidebar reads the registry per add-on: {one_addon["queries"]} statements '
            f'at one add-on → {hundred_addons["queries"]} at a hundred',
        )
        self.assertEqual(
            one_row['queries'],
            one_addon['queries'],
            f'the cell costs a statement per row: {one_row["queries"]} at one attributed '
            f'row → {one_addon["queries"]} at a full page',
        )


class QuestionsPaneTest(ChangelistTestCase):
    """Market questions": the question and what we have to say about it."""

    def setUp(self):
        super().setUp()
        self.page = self.changelist('Questions')

    def test_the_question_and_our_answer_are_cells_rather_than_page_text(self):
        row = self.row_with(self.page, 'Questions', 'id', 'q-roi')
        self.assertEqual(self.cell('Questions', row, 'question_preview'), QUESTION_TEXT)
        self.assertEqual(self.cell('Questions', row, 'answer_preview'), ANSWER_TEXT)

    def test_a_question_with_no_answer_shows_the_admin_empty_marker(self):
        row = self.row_with(self.page, 'Questions', 'id', 'q-blame')
        self.assertEqual(self.cell('Questions', row, 'question_preview'), UNANSWERED_QUESTION)
        self.assertEqual(
            self.cell('Questions', row, 'answer_preview'),
            '-',
            'nothing stored must not look like a stored empty answer',
        )

    def test_the_asker_is_the_person_who_asked(self):
        # Loading the person with the question moves no content: the column
        # still renders the person's own label.
        asked = self.row_with(self.page, 'Questions', 'id', 'q-roi')
        self.assertEqual(self.cell('Questions', asked, 'asker_or_role'), 'Anna Petrova (linkedin)')

    def test_a_question_with_no_asker_falls_back_to_the_stored_role(self):
        # `q.asker_name || q.asker_role` on the Node pane: a question asked by
        # someone nobody has recorded still says who asked it. A null `asker`
        # must also keep its row on the page (a LEFT OUTER join, not an INNER
        # one), which is what reading the other column here checks.
        anonymous = self.row_with(self.page, 'Questions', 'id', 'q-anon')
        self.assertEqual(
            self.cell('Questions', anonymous, 'question_preview'), ANONYMOUS_QUESTION
        )
        self.assertEqual(
            self.cell('Questions', anonymous, 'asker_or_role'),
            ANONYMOUS_ASKER_ROLE,
            'the role is what the pane falls back to, not the empty marker',
        )

    def test_a_question_with_neither_asker_nor_role_shows_the_admin_empty_marker(self):
        unattributed = self.row_with(self.page, 'Questions', 'id', 'q-void')
        self.assertEqual(
            self.cell('Questions', unattributed, 'question_preview'), UNATTRIBUTED_QUESTION
        )
        self.assertEqual(
            self.cell('Questions', unattributed, 'asker_or_role'),
            '-',
            'with nothing stored about who asked, the marker is the honest cell',
        )


class PeoplePaneTest(ChangelistTestCase):
    """People": the headline and the message count the Node pane calls `n`."""

    def setUp(self):
        super().setUp()
        self.page = self.changelist('People')

    def test_the_headline_is_a_cell_of_the_people_changelist(self):
        row = self.row_with(self.page, 'People', 'id', 'li:anna')
        self.assertEqual(self.cell('People', row, 'headline_preview'), ANNA_HEADLINE)

    def test_a_person_with_no_headline_shows_the_admin_empty_marker(self):
        row = self.row_with(self.page, 'People', 'id', 'x:vera')
        self.assertEqual(self.cell('People', row, 'headline_preview'), '-')

    def test_the_message_count_matches_the_count_in_the_database_for_every_row(self):
        for person_id, expected in EXPECTED_COUNTS.items():
            with self.subTest(person=person_id):
                counted = database.sql(
                    'select count(*) as n from interactions where person = %s', (person_id,)
                )[0]['n']
                self.assertEqual(counted, expected, 'the fixture should hold this count')
                row = self.row_with(self.page, 'People', 'id', person_id)
                self.assertEqual(
                    self.cell('People', row, 'interaction_count'),
                    str(expected),
                    f'{person_id} must show its own message count',
                )

    def test_a_person_nobody_has_written_to_shows_a_zero(self):
        row = self.row_with(self.page, 'People', 'id', 'x:vera')
        self.assertEqual(
            self.cell('People', row, 'interaction_count'),
            '0',
            'no messages is a zero, not an empty cell',
        )

    def test_a_person_is_findable_by_their_profile_url(self):
        # The profile was in no column and in no `search_fields`: an operator
        # holding the LinkedIn URL and wanting the person behind it could
        # reach them by neither route.
        found = self.changelist('People', f'?q={PROFILE_ONLY_TERM}')
        self.assertEqual(
            [self.cell('People', row, 'id') for row in found['rows']],
            ['li:anna'],
            f'{PROFILE_ONLY_TERM!r} is in Anna\'s profile and in no other column',
        )


class LeadsPaneTest(ChangelistTestCase):
    """Leads": who they are and the pain in their own words."""

    def setUp(self):
        super().setUp()
        self.page = self.changelist('Leads')

    def test_the_headline_and_the_pain_are_cells_of_the_leads_changelist(self):
        row = self.row_with(self.page, 'Leads', 'person', 'Anna Petrova (linkedin)')
        self.assertEqual(self.cell('Leads', row, 'person_headline'), ANNA_HEADLINE)
        self.assertEqual(self.cell('Leads', row, 'pain_preview'), PAIN_TEXT)

    def test_a_lead_with_no_pain_and_no_headline_shows_the_empty_marker(self):
        row = self.row_with(self.page, 'Leads', 'person', 'Vera Kuznetsova (x)')
        self.assertEqual(self.cell('Leads', row, 'person_headline'), '-')
        self.assertEqual(self.cell('Leads', row, 'pain_preview'), '-')


class LedgerPaneTest(ChangelistTestCase):
    """Sent": the pane's four values, beside the topic's link in `url_link`."""

    def test_the_ledger_changelist_still_shows_the_four_columns_the_pane_shows(self):
        page = self.changelist('Ledger')
        row = self.row_with(page, 'Ledger', 'at', LEDGER[0])
        # when / network / topic / outcome — the Node pane's own four columns.
        self.assertEqual(self.cell('Ledger', row, 'network'), LEDGER[1])
        self.assertEqual(self.cell('Ledger', row, 'topic'), LEDGER[2])
        self.assertEqual(self.cell('Ledger', row, 'outcome'), LEDGER[3])


class DraftsPaneTest(ChangelistTestCase):
    """Waiting on you" lives at `/queue/`: this listing is for inspection only."""

    def test_the_target_person_is_the_person_or_the_empty_marker(self):
        # Loading the person with the draft moves no content: the column still
        # renders the person's own label, and the draft addressed to nobody
        # still shows up with the admin's marker rather than dropping out.
        page = self.changelist('Drafts')
        addressed = self.row_with(page, 'Drafts', 'id', str(targeted_draft_id))
        self.assertEqual(
            self.cell('Drafts', addressed, 'target_person'), 'Anna Petrova (linkedin)'
        )
        unaddressed = self.row_with(page, 'Drafts', 'id', str(draft_id))
        self.assertEqual(self.cell('Drafts', unaddressed, 'target_person'), '-')


# The five anchors the Node screen puts in front of the operator, for the
# tables this admin owns: the model, the column that carries the link, the row
# to read it from (a column and the value that identifies that row), and the
# URL the anchor must open. The parity reference's sixth `href` is the drafts
# pane's "where to", which `/queue/` already serves.
ANCHORS = [
    ('People', 'profile_link', ('id', 'li:anna'), ANNA_PROFILE),
    ('Leads', 'person_profile_link', ('person', 'Anna Petrova (linkedin)'), ANNA_PROFILE),
    ('Questions', 'url_link', ('id', 'q-roi'), QUESTION_URL),
    ('Interactions', 'post_url_link', ('id', 'i-anna-in'), THREAD_URL),
    ('Ledger', 'url_link', ('at', LEDGER[0]), LEDGER_URL),
]

# The same five columns, on a row with nothing stored in them.
MISSING_URL_ROWS = [
    ('People', 'profile_link', ('id', 'x:vera')),
    ('Leads', 'person_profile_link', ('person', 'Vera Kuznetsova (x)')),
    ('Questions', 'url_link', ('id', 'q-anon')),
    ('Interactions', 'post_url_link', ('id', 'i-anon-in')),
    ('Ledger', 'url_link', ('at', LEDGER_NO_URL[0])),
]

# Which row of `ANCHORS` carries each column's live link, so a marker claim
# can check the column renders one at all before reading its empty case.
ANCHOR_ROW = {(model, column): locator for model, column, locator, _url in ANCHORS}


class ClickThroughTest(ChangelistTestCase):
    """What the operator can click: the anchor half of every pane.

    The funnel's action is "comment on their post, then connect with a note",
    so the profile and the post are what a row has to reach. Before these
    columns the only `href` in a changelist row was the admin's own change
    link, and the operator's route to a LinkedIn profile was four pages and a
    copied text field.

    Each anchor claim is asserted on the extracted `href`: cell text cannot
    carry one, and `rows_of()` strips it. Each marker or plain-text claim goes
    through `cell()` instead — see the warning in the module docstring.
    """

    # One render per model, shared by the examples below: the fixture is
    # static here and every claim is a read.
    _markup = {}
    _rendered = {}

    def markup_page(self, model):
        """`model`'s changelist with each row's cells as markup and as text."""
        if model not in self._markup:
            page = self.probe(RENDER_CELL_MARKUP, PROBE_MODEL=MODEL_URLS[model])
            self.assertEqual(page['status'], 200)
            self.assertTrue(page['rows'], f'the {model} changelist rendered no row')
            # The width control `changelist()` applies, for the same reason: a
            # cell is addressed by its `list_display` index plus the action
            # checkbox, so a changelist one cell narrower than the pin reads a
            # neighbouring column and an unchecked claim passes vacuously.
            expected = len(LIST_DISPLAY[model]) + ACTION_CHECKBOX[model]
            for row in page['rows']:
                self.assertEqual(
                    len(row['markup']),
                    expected,
                    f'{model} row has {len(row["markup"])} cells, expected {expected}',
                )
            self._markup[model] = page
        return self._markup[model]

    def offset_of(self, model, column):
        return LIST_DISPLAY[model].index(column) + ACTION_CHECKBOX[model]

    def markup_of(self, model, column, locator):
        """The MARKUP of one row's `column` cell, the row found by `locator`."""
        by_column, value = locator
        rows = self.markup_page(model)['rows']
        matches = [r for r in rows if r['text'][self.offset_of(model, by_column)] == value]
        self.assertEqual(
            len(matches),
            1,
            f'expected exactly one {model} row with {by_column} == {value!r}',
        )
        return matches[0]['markup'][self.offset_of(model, column)]

    def text_row(self, model, column, value):
        """One row of the rendered changelist, via the width-controlled helper."""
        if model not in self._rendered:
            self._rendered[model] = self.changelist(model)
        return self.row_with(self._rendered[model], model, column, value)

    def hrefs_in(self, markup):
        return re.findall(r'href="([^"]*)"', markup)

    def test_every_pane_offers_its_anchor_as_a_link_in_the_row(self):
        for model, column, locator, url in ANCHORS:
            with self.subTest(model=model, column=column):
                self.assertEqual(
                    self.hrefs_in(self.markup_of(model, column, locator)),
                    [url],
                    f'{model}.{column} must open {url} from the changelist row',
                )

    def test_each_anchor_opens_in_a_new_tab_without_handing_over_the_window(self):
        # The shape `/queue/`'s own template already uses for "where to".
        for model, column, locator, _url in ANCHORS:
            with self.subTest(model=model, column=column):
                markup = self.markup_of(model, column, locator)
                self.assertIn('target="_blank"', markup)
                self.assertIn('rel="noopener"', markup)

    def test_a_missing_url_renders_the_admin_empty_marker(self):
        for model, column, (by_column, value) in MISSING_URL_ROWS:
            with self.subTest(model=model, column=column):
                # Positive control first, and the `Ledger` column is why it is
                # here: `url_link` REPLACED a plain `url` column, so the row is
                # exactly as wide as before and the width check cannot notice
                # that the cell being read is still the old text one — which
                # renders `-` for a null url too. Against an admin with no link
                # rendering at all, the marker claim alone passes vacuously;
                # reading the same column's live link is what gives it teeth.
                self.assertTrue(
                    self.hrefs_in(self.markup_of(model, column, ANCHOR_ROW[model, column])),
                    f'{model}.{column} renders no link at all, so its marker proves nothing',
                )
                row = self.text_row(model, by_column, value)
                self.assertEqual(
                    self.cell(model, row, column),
                    '-',
                    f'nothing stored in {model}.{column} must not look clickable',
                )

    def test_a_value_that_is_not_an_http_url_stays_text_and_is_no_link(self):
        # `people.profile` is free text, and a profile stored without a scheme
        # is ordinary rather than hostile: it reads as itself, not as a link.
        row = self.text_row('People', 'id', 'li:boris')
        self.assertEqual(self.cell('People', row, 'profile_link'), NO_SCHEME_PROFILE)
        self.assertEqual(
            self.hrefs_in(self.markup_of('People', 'profile_link', ('id', 'li:boris'))),
            [],
        )

    def test_a_javascript_value_reaches_no_href_on_the_page(self):
        row = self.text_row('People', 'id', 'li:script')
        self.assertEqual(self.cell('People', row, 'profile_link'), SCRIPT_PROFILE)
        self.assertEqual(
            self.hrefs_in(self.markup_of('People', 'profile_link', ('id', 'li:script'))),
            [],
            'a rejected scheme must not reach its own cell',
        )
        self.assertNotIn(
            'javascript:',
            ''.join(self.hrefs_in(self.markup_page('People')['html'])),
            'and no href anywhere on the page may carry it either',
        )

    def test_an_embedded_quote_cannot_open_a_second_attribute(self):
        markup = self.markup_of('People', 'profile_link', ('id', 'li:quoted'))
        hrefs = self.hrefs_in(markup)
        self.assertEqual(len(hrefs), 1, f'the cell must carry exactly one href: {markup!r}')
        self.assertIn(
            '&quot;', hrefs[0], 'the stored quote belongs inside the attribute, escaped'
        )
        self.assertNotIn(
            'onmouseover="',
            markup,
            'an embedded quote must not be able to open an event handler',
        )
        row = self.text_row('People', 'id', 'li:quoted')
        self.assertEqual(self.cell('People', row, 'profile_link'), 'profile')


class SortableColumnsTest(ChangelistTestCase):
    """Every new column is a header the operator can click."""

    def test_each_new_column_is_sortable_and_its_sort_link_answers_200(self):
        for model, columns in NEW_COLUMNS.items():
            headers = self.probe(SORT_EVERY_COLUMN, PROBE_MODEL=MODEL_URLS[model])
            for column in columns:
                with self.subTest(model=model, column=column):
                    header = headers.get(column)
                    self.assertIsNotNone(header, f'{model} renders no {column} header')
                    self.assertTrue(header['sortable'], f'{model}.{column} is not sortable')
                    self.assertEqual(
                        header['status'],
                        200,
                        f'sorting {model} by {column} must not break the page',
                    )
                    self.assertTrue(
                        LATIN.intersection(header['label']),
                        f'{model}.{column} header is not English: {header["label"]!r}',
                    )


class NoQueryPerRowTest(ChangelistTestCase):
    """The resolved name, the count, the headline, every foreign-key column and
    every anchor ride the main query."""

    MODELS = ['interactions', 'people', 'leads', 'questions', 'drafts', 'ledger', 'campaigns']

    def test_the_changelists_issue_the_same_queries_at_a_full_page_of_rows(self):
        # The interactions figure carries ONE more statement than it did before
        # the add-on filter arrived: `RelatedFieldListFilter` reads the registry
        # once per render to draw its choices. Constant in the row count, so it
        # is invisible to this comparison, and constant in the registry size
        # too — which is `InteractionsAddonCostTest`'s claim, measured there on
        # rows that name an add-on (these bulk rows leave it null).
        before = self.probe(QUERY_COUNT, PROBE_MODELS=json.dumps(self.MODELS))
        _add_bulk_rows(BULK_ROWS)
        try:
            after = self.probe(QUERY_COUNT, PROBE_MODELS=json.dumps(self.MODELS))
        finally:
            _remove_bulk_rows()

        for model in self.MODELS:
            with self.subTest(model=model):
                self.assertEqual(after[model]['status'], 200)
                # Positive control: the volume really did grow, so an equal
                # query count is a statement about this page and not about an
                # insert that silently did nothing.
                self.assertGreater(
                    after[model]['rows'],
                    before[model]['rows'],
                    f'the {model} page must render more rows after the bulk insert',
                )
                self.assertEqual(
                    after[model]['queries'],
                    before[model]['queries'],
                    f'the {model} changelist grew a query per row: '
                    f'{before[model]["queries"]} → {after[model]["queries"]}',
                )

        self.assertEqual(
            database.sql(
                'select count(*) as n from people where id like %s', (f'{BULK_PREFIX}:%',)
            )[0]['n'],
            0,
            'the volume rows must be gone again, so the fixture is what the other examples read',
        )
        self.assertEqual(
            database.sql(
                'select count(*) as n from questions where asker like %s',
                (f'{BULK_PREFIX}:%',),
            )[0]['n'],
            0,
            'the volume questions must be gone again too',
        )
        self.assertEqual(
            database.sql(
                'select count(*) as n from drafts where target_person like %s',
                (f'{BULK_PREFIX}:%',),
            )[0]['n'],
            0,
            'the volume drafts must be gone again too',
        )
        self.assertEqual(
            database.sql(
                'select count(*) as n from ledger where topic like %s',
                (f'{BULK_PREFIX}:%',),
            )[0]['n'],
            0,
            'the volume ledger rows must be gone again too',
        )
        self.assertEqual(
            database.sql(
                'select count(*) as n from campaigns where name like %s',
                (f'{BULK_PREFIX}: %',),
            )[0]['n'],
            0,
            'the volume campaigns must be gone again too',
        )


class DraftsStayViewOnlyTest(ChangelistTestCase):
    """Widening the READ surface wrote no new door into the approval queue."""

    def test_an_add_or_change_post_to_drafts_is_refused_and_the_listing_still_renders(self):
        result = self.probe(POST_TO_DRAFTS, PROBE_ID=str(draft_id))
        self.assertEqual(result['add'], 403, 'the admin must not create a draft')
        self.assertEqual(result['change'], 403, 'the admin must not rewrite a draft')
        self.assertEqual(result['listing'], 200, 'drafts stay inspectable')
        row = database.sql('select status, body from drafts where id = %s', (draft_id,))[0]
        self.assertEqual(row, {'status': 'waiting', 'body': DRAFT_BODY})

    def test_the_drafts_changelist_offers_no_bulk_action(self):
        page = self.probe(RENDER_CHANGELIST, PROBE_MODEL='drafts')
        self.assertEqual(page['status'], 200)
        self.assertNotIn('name="action"', page['html'], 'no bulk action over the queue')


class ScratchSchemaTest(ChangelistTestCase):
    """Positive control: the harness really did build and seed the schema."""

    def test_schema_sql_loaded_all_twelve_tables(self):
        for table in ('people', 'campaigns', 'drafts', 'interactions', 'questions', 'ledger',
                      'leads', 'addons', 'channels', 'templates', 'contact_points', 'posts'):
            with self.subTest(table=table):
                self.assertIn(table, database.tables())

    def test_the_fixture_holds_the_rows_the_examples_read(self):
        counts = {
            'people': len(PEOPLE),
            'interactions': len(INTERACTIONS),
            'questions': len(QUESTIONS),
            'leads': len(LEADS),
            'ledger': 2,
            'drafts': 2,
            'campaigns': 1,
        }
        for table, expected in counts.items():
            with self.subTest(table=table):
                self.assertEqual(
                    database.sql(f'select count(*) as n from {table}')[0]['n'], expected
                )


if __name__ == '__main__':
    unittest.main()
