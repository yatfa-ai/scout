"""The queue card says who the draft is for — and what happened with that person.

`/queue/` is the only surface where a human approves outgoing text, and until
this slice its card said neither who that text is for nor whether they were
contacted before. The data was all there: `Drafts.target_person` is a real
foreign key to `people`, `soc sent` writes an `out` `interactions` row with
the person's id and the draft, `soc inbound` an `in` one. But `queue_page` read
`select_related('campaign')` alone and `queue.html` never mentioned a person,
so a waiting DM to Ann read exactly like one to somebody nobody had ever
written to.

Four claims, and each has a mutant that must fail a named example:

  1. the recipient. A draft that names a person shows that person —
     `name (channels)` — every channel the person is reached on, `people.network`
     UNION their contact points' (any status), the Node card's wording — linked
     to their admin change page. A person with one channel reads `name (network)`.
     A draft that names none shows no recipient element at all, not an empty
     «for».
  2. ⚠️ the link survives a free-text primary key. `people.id` is `text`, and
     the admin addresses a row through one path segment: a `/` in the id would
     end the segment early and address another route, and an `_` would be read
     back as the admin's own escape. The view mints the href through
     `django.contrib.admin.utils.quote`, and the example FOLLOWS the link for
     an id carrying both characters and reads that person's own change form
     back — a link that merely looks right is not the claim.
  3. one line about the person, only when there is something beyond this draft:
     the earlier messages («1 sent (Alpha), 1 reply») and the other open drafts
     to them («also open: 1 draft in Beta»). An `in` row is a reply and never a
     message we sent; a message whose draft names no campaign is counted
     without naming one; each (direction, campaign) shape is counted on its
     own; the card's own draft is never «also open»; and «also open» counts the
     whole open queue, not the slice a filter narrowed the page to.
  4. ⚠️ the cost is constant. The person comes with the draft
     (`select_related('target_person')`) and the page's whole history is ONE
     grouped statement over `interactions` — read for the people the open
     drafts name and nobody else, and not at all when none does. Measured: the
     same statements at this fixture's 10 cards naming 8 people as at 62
     naming 60 (the person's contact channels are a correlated subquery in the
     drafts statement, no statement of their own).
     Revert the join, drop the `person__in` filter, count the card's own
     draft as «also open», narrow «also open» to the filtered slice, or count
     a reply as sent — each was run as a mutant against this module, and each
     fails a named example.

Informational only, and `ApproveUnaffectedTest` pins it: nothing here refuses
or warns, and Approve on a card that carries the line moves exactly the row it
always moved. Whether to act on a second contact is the owner's decision, not
this card's.

⚠️ Every content claim is asserted on EXTRACTED elements, never on page text —
`tests/test_queue_target_url_link.py`'s rule for this page. Cards are cut one
per draft and matched through the card's hidden draft id; the recipient is
read out of its own `<span class="recipient">` and the line out of its own
`<div class="contact">`. Grepping the page could not tell Ann's line from a
neighbouring card's, nor «no line» from a line the extractor failed to see.

⚠️ The fixture seeds none of the line's own words — *Earlier*, *also open*,
*sent*, *reply*, *draft* — into a person's name, a campaign's name or a draft's
body, so an absence claim cannot pass against the fixture's own text. Gina has
a message and NO open draft: she is the row a `person__in` filter exists to
leave out.

The database is a scratch one built from `schema.sql` by `tests/_db.py` (see
its docstring for why neither test runner can host this), with the Django
tables `migrate` creates on top so the page's login gate has real users and
sessions, exactly as `tests/test_queue_transitions.py` does it. With no
reachable Postgres the rendering examples skip honestly; the two source-level
classes need no database and never skip.
"""

import html
import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, run_probe

SCRATCH_DB = f'scout_django_queue_prior_contact_test_{os.getpid()}'

# A superuser, unlike the other queue modules' staff-only operator: `/queue/`
# lets any staff member in, but the recipient link goes to the ADMIN, which
# asks for the model's permissions on top — the same gate the page's own People
# tab already sits behind. The link's destination is the claim here, so the
# operator must be able to open it (`tests/test_admin_person_history.py`'s
# operator is a superuser for the same reason).
OPERATOR = 'queue-prior-contact-tests-operator'

VIEWS_PY = PROJECT_DIR / 'social' / 'views.py'
QUEUE_HTML = PROJECT_DIR / 'social' / 'templates' / 'social' / 'queue.html'

# --- the fixture -----------------------------------------------------------

# key -> (people.id, name, network). The card's recipient label is
# `name (channels)`: the network, plus the channels of the person's contact
# points (`CONTACT_POINTS`) when they have any.
PEOPLE = {
    'ann': ('li:ann', 'Ann', 'linkedin'),
    'bob': ('li:bob', 'Bob', 'linkedin'),
    'carol': ('li:carol', 'Carol', 'x'),
    # A free-text key with BOTH characters the admin escapes: `/` ends a path
    # segment and `_` is the escape's own marker.
    'odd': ('od/d_id', 'Dana', 'reddit'),
    # A name that is markup. The recipient is a render surface, so the claim
    # is that the template escapes it rather than letting it become an element.
    'markup': ('li:markup', 'Eve <b>Bold</b> & co', 'linkedin'),
    'frank': ('li:frank', 'Frank', 'linkedin'),
    # Has a message and no open draft: the person the history statement must
    # not be read for.
    'gina': ('li:gina', 'Gina', 'linkedin'),
    # Filed on linkedin, plus an email contact point that BOUNCED: still a channel
    # they are reached on, so the card reads "Hal (email, linkedin)".
    'hal': ('li:hal', 'Hal', 'linkedin'),
    # Filed on x with two contact points on x: the union is distinct, "Ida (x)".
    'ida': ('x:ida', 'Ida', 'x'),
}

# person key -> [(channel, address, status)]. Only these people have contact points.
CONTACT_POINTS = {
    'hal': [('email', 'hal@example.test', 'bounced')],
    'ida': [('x', 'ida-one', 'active'), ('x', 'ida-two', 'opted_out')],
}

# key -> campaign name. The second is markup, for the same reason as Eve's name.
CAMPAIGNS = {
    'alpha': 'Alpha',
    'beta': 'Beta',
    'gamma': '<b>Gamma</b> & co',
}

# key -> (status, kind, person key or None, campaign key or None). The open
# queue: every row here renders a card, and every person named here is a
# recipient the history statement is read for.
OPEN_DRAFTS = {
    # The ticket's own scenario: sent a DM in Alpha three days before, replied,
    # and now a DM waits in Beta.
    'ann_waiting_beta': ('waiting', 'dm', 'ann', 'beta'),
    # Never contacted, one open draft: the recipient and no line.
    'bob_waiting_beta': ('waiting', 'dm', 'bob', 'beta'),
    # Never contacted, two open drafts: each card names the other.
    'carol_waiting_alpha': ('waiting', 'comment', 'carol', 'alpha'),
    'carol_approved_none': ('approved', 'dm', 'carol', None),
    'odd_waiting': ('waiting', 'dm', 'odd', 'alpha'),
    'markup_waiting': ('waiting', 'comment', 'markup', 'gamma'),
    'frank_waiting': ('waiting', 'dm', 'frank', 'beta'),
    'hal_waiting': ('waiting', 'dm', 'hal', 'beta'),
    'ida_waiting': ('waiting', 'dm', 'ida', 'beta'),
    # A draft that names nobody: no recipient, no line.
    'noperson_waiting': ('waiting', 'comment', None, 'beta'),
}

# key -> (kind, person key, campaign key or None). The drafts the earlier
# messages were sent from; none is open, so none renders a card.
SENT_DRAFTS = {
    'ann_sent_alpha': ('dm', 'ann', 'alpha'),
    # Sent before campaigns existed: Dana's message names no campaign.
    'dana_sent_none': ('comment', 'odd', None),
    'gamma_sent': ('comment', 'markup', 'gamma'),
    'frank_sent': ('dm', 'frank', 'alpha'),
    'gina_sent': ('dm', 'gina', 'alpha'),
}

# key -> (ts, direction, kind, person key, draft key or None). `soc inbound`
# writes no draft, so a reply honestly names no campaign.
MESSAGES = {
    'out_ann': ('2026-12-08 09:00', 'out', 'dm', 'ann', 'ann_sent_alpha'),
    'in_ann': ('2026-12-09 10:00', 'in', 'reply', 'ann', None),
    'out_dana': ('2026-12-06 09:00', 'out', 'comment', 'odd', 'dana_sent_none'),
    'out_eve_first': ('2026-12-01 09:00', 'out', 'comment', 'markup', 'gamma_sent'),
    'out_eve_second': ('2026-12-02 09:00', 'out', 'comment', 'markup', 'gamma_sent'),
    'in_frank_first': ('2026-12-03 09:00', 'in', 'reply', 'frank', 'frank_sent'),
    'in_frank_second': ('2026-12-04 09:00', 'in', 'reply', 'frank', 'frank_sent'),
    'out_gina': ('2026-12-05 09:00', 'out', 'dm', 'gina', 'gina_sent'),
}

OPEN_STATUSES = ('waiting', 'approved')

# Every person an open draft names — exactly the ids the history statement may
# read. Gina's is the one it must leave out.
RECIPIENT_IDS = sorted(
    {PEOPLE[person][0] for _status, _kind, person, _campaign in OPEN_DRAFTS.values() if person}
)
# How many cards carry a recipient: one per open draft that names a person, so
# Carol's two count twice.
RECIPIENT_CARDS = sum(1 for _status, _kind, person, _campaign in OPEN_DRAFTS.values() if person)

# The admin change page of each fixture person, as the card must link it — the
# id through `django.contrib.admin.utils.quote`, which escapes every character
# with a meaning in a URL segment (`:` included) and `_` itself, so an escaped
# id can never be read back as a plain one. Written out rather than computed
# with the rule under test: this is what the operator's browser is sent.
CHANGE_HREFS = {
    'ann': '/admin/social/people/li_3Aann/change/',
    'bob': '/admin/social/people/li_3Abob/change/',
    'carol': '/admin/social/people/li_3Acarol/change/',
    'odd': '/admin/social/people/od_2Fd_5Fid/change/',
    'markup': '/admin/social/people/li_3Amarkup/change/',
    'frank': '/admin/social/people/li_3Afrank/change/',
    'hal': '/admin/social/people/li_3Ahal/change/',
    'ida': '/admin/social/people/x_3Aida/change/',
}

# The lines the cards must carry, written out so a failure names the reading.
ANN_LINE = 'Earlier with this person: 1 sent (Alpha), 1 reply'
DANA_LINE = 'Earlier with this person: 1 sent'
EVE_LINE = 'Earlier with this person: 2 sent (<b>Gamma</b> & co)'
FRANK_LINE = 'Earlier with this person: 2 replies (Alpha)'
CAROL_WAITING_LINE = 'Also open to this person: 1 draft with no campaign'
CAROL_APPROVED_LINE = 'Also open to this person: 1 draft in Alpha'
# Ann's once a second DM of hers is open in Alpha (the example adds it).
ANN_LINE_WITH_ANOTHER = ANN_LINE + '; also open: 1 draft in Alpha'

# How many cards the cost example adds, each to a person of its own — 62 on
# the page with the fixture's 10: enough that a query per card, for the person
# or for the history, is unmissable.
VOLUME = 52
VOLUME_PREFIX = 'volume'

# --- page extraction -------------------------------------------------------

# One `<article class="card">` per draft; the hidden id input is how a card is
# tied to the draft it was built from.
CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
# The recipient, as the template renders it: one span, one anchor, one label.
RECIPIENT = re.compile(
    r'<span class="recipient">for <a href="([^"]*)">(.*?)</a></span>', re.S
)
# The card's one line about the person. Its text is compared after unescaping
# and whitespace collapsing, so the template may wrap it.
CONTACT = re.compile(r'<div class="contact">(.*?)</div>', re.S)

MIGRATE_AND_CREATE_OPERATOR = f"""
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username={OPERATOR!r},
    defaults={{'is_staff': True, 'is_superuser': True, 'is_active': True}},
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
# the same in both, so what is left to vary is the queue. The shape is
# `QUERY_COUNT` in `tests/test_queue_campaign.py`.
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
    'recipients': body.count('class="recipient"'),
}))
"""

# Follows each href the card minted and reads the change form it opened back.
# `follow` stays off: a link that lands on a redirect has not reached the page.
FOLLOW_LINKS = HTTP_PRELUDE + """
from tests._formfields import form_payload, readonly_values

results = []
for href in json.loads(os.environ['PROBE_HREFS']):
    response = operator_client().get(href)
    body = response.content.decode('utf-8')
    try:
        form = form_payload(body, 'people_form')
    except ValueError:
        form = None
    results.append({
        'status': response.status_code,
        'path': response.request['PATH_INFO'],
        'form': form,
        'readonly': readonly_values(body),
    })
print(json.dumps(results))
"""

APPROVE_THROUGH_THE_PAGE = HTTP_PRELUDE + """
response = operator_client().post(reverse('queue_approve'), {'id': os.environ['PROBE_ID']})
print(json.dumps({
    'status': response.status_code,
    'location': response.headers.get('Location'),
}))
"""

# Module-level so the scratch database, its schema and `migrate` are paid for
# once; None when no Postgres answered, which the rendering examples skip on.
database = None
ids = {'drafts': {}}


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


def _person_id(key):
    return PEOPLE[key][0] if key is not None else None


def _campaign_id(key):
    if key is None:
        return None
    return database.sql('select id from campaigns where name = %s', (CAMPAIGNS[key],))[0]['id']


def _seed():
    """The people, the campaigns, the closed drafts the messages were sent
    from, the open queue and the messages — one statement per row, in the order
    the foreign keys need."""
    for person_id, name, network in PEOPLE.values():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, network),
        )
    for person, points in CONTACT_POINTS.items():
        for channel, address, status in points:
            database.sql(
                'insert into contact_points (person, channel, address, status) values (%s, %s, %s, %s)',
                (_person_id(person), channel, address, status),
            )
    for name in CAMPAIGNS.values():
        database.sql('insert into campaigns (name, status) values (%s, %s)', (name, 'active'))
    for key, (kind, person, campaign) in SENT_DRAFTS.items():
        ids['drafts'][key] = database.sql(
            """insert into drafts (network, kind, status, body, target_person, campaign_id,
                                  approved_at, sent_at)
               values ('linkedin', %s, 'sent', %s, %s, %s, now(), now())
               returning id""",
            (kind, f'closed text {key}', _person_id(person), _campaign_id(campaign)),
        )[0]['id']
    for key, (status, kind, person, campaign) in OPEN_DRAFTS.items():
        ids['drafts'][key] = database.sql(
            """insert into drafts (network, kind, status, body, target_person, campaign_id,
                                  approved_at)
               values ('linkedin', %s, %s, %s, %s, %s,
                       case when %s = 'approved' then now() else null end)
               returning id""",
            (
                kind,
                status,
                f'open text {key}',
                _person_id(person),
                _campaign_id(campaign),
                status,
            ),
        )[0]['id']
    for key, (ts, direction, kind, person, draft) in MESSAGES.items():
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person, draft_id, text)
               values (%s, %s, 'linkedin', %s, %s, %s, %s, %s)""",
            (
                f'i-{key}',
                ts,
                direction,
                kind,
                _person_id(person),
                ids['drafts'].get(draft),
                f'message {key}',
            ),
        )


def _label(person_key):
    """The card's recipient for a fixture person: `name (channels)`, the channels being
    their network plus their contact points' (distinct, sorted), as the Node card words it."""
    _person_id, name, network = PEOPLE[person_key]
    channels = {network} | {channel for channel, _address, _status in CONTACT_POINTS.get(person_key, [])}
    return f'{name} ({", ".join(sorted(channels))})'


def _change_href(person_key):
    """The admin change page of a fixture person, as the card must link it."""
    return CHANGE_HREFS[person_key]


def _add_volume(volume):
    """`volume` more people, each with one open draft and one message.

    ⚠️ Every volume draft names a person NO OTHER draft names. Django caches a
    related object per instance rather than per id, and a draft naming nobody
    costs no per-row query at all, so seeding the measured page with either
    would let the example pass over a live N+1 on `target_person` — the reason
    `_add_bulk_rows` in `tests/test_queue_campaign.py` records for campaigns.
    """
    database.sql(
        """insert into people (id, name, network)
           select %s || ':person ' || g, %s || ' person ' || g, 'linkedin'
           from generate_series(1, %s) g""",
        (VOLUME_PREFIX, VOLUME_PREFIX, volume),
    )
    # An email contact point each, so the correlated channels subquery has a row to
    # aggregate for every card: a per-card read of contact points would show.
    database.sql(
        """insert into contact_points (person, channel, address)
           select %s || ':person ' || g, 'email', %s || '-' || g || '@example.test'
           from generate_series(1, %s) g""",
        (VOLUME_PREFIX, VOLUME_PREFIX, volume),
    )
    database.sql(
        """insert into drafts (network, kind, status, body, target_person)
           select 'linkedin', 'dm', 'waiting', %s || ': text ' || g, %s || ':person ' || g
           from generate_series(1, %s) g""",
        (VOLUME_PREFIX, VOLUME_PREFIX, volume),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person, text)
           select %s || ':message ' || g, '2026-11-01 09:00', 'linkedin', 'out', 'dm',
                  %s || ':person ' || g, %s || ' message ' || g
           from generate_series(1, %s) g""",
        (VOLUME_PREFIX, VOLUME_PREFIX, VOLUME_PREFIX, volume),
    )


def _remove_volume():
    database.sql('delete from interactions where id like %s', (f'{VOLUME_PREFIX}:%',))
    # The drafts go first: `target_person` carries no `ON DELETE`, so the
    # database refuses to delete a person a draft still points at.
    database.sql('delete from drafts where body like %s', (f'{VOLUME_PREFIX}:%',))
    database.sql('delete from contact_points where person like %s', (f'{VOLUME_PREFIX}:%',))
    database.sql('delete from people where id like %s', (f'{VOLUME_PREFIX}:%',))


def _selecting(statements, table):
    """The statements whose own `FROM` is `table`.

    Deliberately not "mentions the table": the card's history statement JOINS
    `drafts` to find each message's campaign, so a test for "the open drafts
    are read once" has to tell that join from the read.
    """
    return [sql for sql in statements if f'FROM "{table}"' in sql]


def _one_line(markup):
    """A rendered line as text: unescaped, whitespace collapsed."""
    return ' '.join(html.unescape(markup).split())


class QueuePriorContactTestCase(unittest.TestCase):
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

    def forget_page(self, query=''):
        """The stored rows are about to change, or have changed and come back."""
        QueuePriorContactTestCase._pages.pop(query, None)

    def page(self, query=''):
        """`/queue/<query>`'s markup, rendered once per distinct query."""
        if query not in QueuePriorContactTestCase._pages:
            rendered = self.probe(RENDER_QUEUE, PROBE_QUERY=query)
            self.assertEqual(rendered['status'], 200, f'/queue/{query} must answer 200')
            QueuePriorContactTestCase._pages[query] = rendered['html']
        return QueuePriorContactTestCase._pages[query]

    def cards(self, query=''):
        """`{draft key: card markup}` for every open draft the page rendered."""
        by_id = {}
        for markup in CARD.findall(self.page(query)):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(
                len(found), 1, f'a card must carry exactly one draft id: {markup!r}'
            )
            by_id[int(found.pop())] = markup
        return {
            key: by_id[draft_id]
            for key, draft_id in ids['drafts'].items()
            if draft_id in by_id and key in OPEN_DRAFTS
        }

    def card(self, key, query=''):
        """The markup of the card built from the open draft seeded under `key`."""
        cards = self.cards(query)
        self.assertIn(key, cards, f'the {key} draft must render a card')
        return cards[key]

    def recipient_of(self, key, query=''):
        """`[(href, label)]` of a card's recipient span, unescaped — one or none."""
        return [
            (html.unescape(href), html.unescape(label))
            for href, label in RECIPIENT.findall(self.card(key, query))
        ]

    def contact_of(self, key, query=''):
        """The card's line about the person as text, or None when it has none."""
        found = CONTACT.findall(self.card(key, query))
        self.assertLessEqual(len(found), 1, 'a card must carry at most one contact line')
        return _one_line(found[0]) if found else None


class ExtractorTest(QueuePriorContactTestCase):
    """Positive controls: the extractors read what they are asked for."""

    def test_every_open_draft_renders_a_card_the_extractor_can_find(self):
        # The unfiltered page is exactly the fixture's open queue, card for
        # card: a key the extractor lost would turn every claim about it into
        # a passing absence.
        self.assertEqual(sorted(self.cards()), sorted(OPEN_DRAFTS))

    def test_the_extractor_reads_the_recipient_link_of_the_card_it_was_asked_for(self):
        # Against a page the extractor cannot read, every "no recipient" and
        # "no line" claim below would pass vacuously.
        self.assertEqual(
            self.recipient_of('ann_waiting_beta'),
            [(_change_href('ann'), 'Ann (linkedin)')],
        )

    def test_the_extractor_reads_the_contact_line_of_the_card_it_was_asked_for(self):
        self.assertEqual(self.contact_of('ann_waiting_beta'), ANN_LINE)


class RecipientTest(QueuePriorContactTestCase):
    """1. The card says who the draft is for, linked to that person."""

    def test_every_draft_that_names_a_person_shows_that_person(self):
        for key, (_status, _kind, person, _campaign) in OPEN_DRAFTS.items():
            if person is None:
                continue
            with self.subTest(draft=key):
                self.assertEqual(self.recipient_of(key), [(_change_href(person), _label(person))])

    def test_the_recipient_sits_in_the_card_s_meta_row(self):
        # Where the approver reads what a card is: the row that already names
        # the network, the type, the campaign and the target.
        card = self.card('ann_waiting_beta')
        meta = re.search(r'<div class="meta">(.*?)</div>', card, re.S)
        self.assertIsNotNone(meta, 'the card must carry a meta row')
        self.assertIn('<span class="recipient">', meta.group(1))
        self.assertNotIn('<span class="recipient">', card.replace(meta.group(0), ''))

    def test_a_person_with_a_bounced_contact_point_is_worded_from_both_channels(self):
        self.assertEqual(
            self.recipient_of('hal_waiting'),
            [(_change_href('hal'), 'Hal (email, linkedin)')],
            'network ∪ contact points, any status: the bounced email still counts',
        )

    def test_a_channel_named_by_both_the_network_and_a_contact_point_reads_once(self):
        self.assertEqual(
            self.recipient_of('ida_waiting'), [(_change_href('ida'), 'Ida (x)')]
        )

    def test_a_person_with_no_contact_point_reads_exactly_as_people_str_does(self):
        self.assertEqual(
            self.recipient_of('ann_waiting_beta'), [(_change_href('ann'), 'Ann (linkedin)')]
        )

    def test_a_draft_that_names_no_person_shows_no_recipient_at_all(self):
        card = self.card('noperson_waiting')
        self.assertNotIn('recipient', card, 'a person-less draft must render no recipient span')
        self.assertNotIn('for <a', card, 'and no empty «for» either')
        # The control that makes the absence a claim about this card and not
        # about a page that lost its recipients: the page does render them.
        self.assertEqual(len(self.recipient_of('ann_waiting_beta')), 1)

    def test_every_recipient_link_is_an_in_app_path_to_the_people_admin(self):
        # The page-wide rule of `tests/test_queue_target_url_link.py` is that
        # every href is an in-app path or an http(s) address; this names the
        # recipient's own shape, which that module's fixture (no person) never
        # renders.
        for key, (_status, _kind, person, _campaign) in OPEN_DRAFTS.items():
            if person is None:
                continue
            with self.subTest(draft=key):
                href = self.recipient_of(key)[0][0]
                self.assertTrue(href.startswith('/admin/social/people/'), href)
                self.assertTrue(href.endswith('/change/'), href)

    def test_the_recipient_link_opens_that_person_s_own_change_page(self):
        for person in ('ann', 'carol'):
            with self.subTest(person=person):
                page = self.follow(_change_href(person))[0]
                self.assertEqual(page['status'], 200)
                self.assertEqual(page['path'], _change_href(person), 'no redirect on the way')
                self.assertEqual(page['form']['name'], PEOPLE[person][1])
                self.assertIn(PEOPLE[person][0], page['readonly'], 'the frozen key, shown')

    def test_an_id_with_a_slash_and_an_underscore_still_links_to_that_person(self):
        # ⚠️ The claim is not that the href looks quoted. `od/d_id` is
        # `od_2Fd_5Fid` on the wire, and following it must land on Dana's own
        # change form — an unquoted `/` would split the path and a raw `_`
        # would be read back as an escape by the admin's own `unquote`.
        self.assertEqual(
            self.recipient_of('odd_waiting'),
            [('/admin/social/people/od_2Fd_5Fid/change/', 'Dana (reddit)')],
        )
        page = self.follow('/admin/social/people/od_2Fd_5Fid/change/')[0]
        self.assertEqual(page['status'], 200)
        self.assertEqual(page['form']['name'], 'Dana')
        # First of the page's readonly values: the frozen key itself, shown
        # unescaped. (The person's history tables on that page are readonly
        # too, `PeopleAdmin.history`, so the key is looked for, not counted.)
        self.assertEqual(page['readonly'][0], 'od/d_id', 'the key the page addressed, unescaped')

    def test_a_person_whose_name_is_markup_is_escaped_rather_than_rendered(self):
        href, label = self.recipient_of('markup_waiting')[0]
        self.assertEqual(label, _label('markup'), 'the stored name must read as itself')
        self.assertEqual(href, _change_href('markup'), 'the href is minted from the id alone')
        card = self.card('markup_waiting')
        self.assertIn('&lt;b&gt;Bold&lt;/b&gt; &amp; co (linkedin)</a>', card)
        self.assertNotIn('<b>', card, 'a person\'s name must not open an element on the card')

    def follow(self, *hrefs):
        """What the operator's browser gets at each href: the change form it
        opened, as `{status, path, form, readonly}`."""
        self.assertEqual(len(hrefs), 1, 'one href per call, so the answer is unambiguous')
        return self.probe(FOLLOW_LINKS, PROBE_HREFS=json.dumps(list(hrefs)))


class EarlierMessagesTest(QueuePriorContactTestCase):
    """3a. The line counts what was already exchanged with the person."""

    def test_a_message_sent_in_a_campaign_and_a_reply_read_one_sent_and_one_reply(self):
        self.assertEqual(self.contact_of('ann_waiting_beta'), ANN_LINE)

    def test_a_reply_is_never_counted_as_a_message_we_sent(self):
        # Two `in` rows for Frank: «2 replies». A card that counted by person
        # alone would say «2 sent», and Ann's own line would lose its reply.
        self.assertEqual(self.contact_of('frank_waiting'), FRANK_LINE)
        self.assertNotIn('2 sent', self.contact_of('ann_waiting_beta'))

    def test_a_message_whose_draft_names_no_campaign_is_counted_without_naming_one(self):
        self.assertEqual(self.contact_of('odd_waiting'), DANA_LINE)

    def test_each_direction_and_campaign_is_counted_on_its_own(self):
        # Eve: two sends under one campaign, both counted, the campaign named
        # through the message's own draft — and the name is markup, so the
        # line is escaped like every other value on the card.
        self.assertEqual(self.contact_of('markup_waiting'), EVE_LINE)
        card = self.card('markup_waiting')
        self.assertIn(
            '&lt;b&gt;Gamma&lt;/b&gt; &amp; co)', card, 'the campaign name belongs escaped'
        )
        self.assertNotIn('<b>Gamma</b>', card)

    def test_a_person_never_contacted_gets_no_earlier_half(self):
        self.assertIsNone(self.contact_of('bob_waiting_beta'), 'Bob has no message at all')
        self.assertNotIn('<div class="contact"', self.card('bob_waiting_beta'))


class OtherOpenDraftsTest(QueuePriorContactTestCase):
    """3b. The line counts the person's other open drafts — and nothing else."""

    def test_a_person_with_another_open_draft_is_told_so_naming_its_campaign(self):
        # Carol has never been contacted, so each of her two cards carries the
        # other: one under Alpha, one written before campaigns existed.
        self.assertEqual(self.contact_of('carol_waiting_alpha'), CAROL_WAITING_LINE)
        self.assertEqual(self.contact_of('carol_approved_none'), CAROL_APPROVED_LINE)

    def test_the_card_s_own_draft_is_never_counted_as_also_open(self):
        # Ann's only open draft is the card itself: nothing «also open».
        self.assertEqual(self.contact_of('ann_waiting_beta'), ANN_LINE)
        # And Carol's cards count ONE other draft each, not two.
        self.assertNotIn('2 drafts', self.contact_of('carol_waiting_alpha'))

    def test_earlier_messages_and_another_open_draft_share_one_line(self):
        # The shape the ticket names: history first, then the open draft.
        extra = database.sql(
            """insert into drafts (network, kind, status, body, target_person, campaign_id)
               values ('linkedin', 'dm', 'waiting', 'a second DM to Ann', %s,
                       (select id from campaigns where name = 'Alpha'))
               returning id""",
            (_person_id('ann'),),
        )[0]['id']
        try:
            self.forget_page()
            self.assertEqual(self.contact_of('ann_waiting_beta'), ANN_LINE_WITH_ANOTHER)
        finally:
            database.sql('delete from drafts where id = %s', (extra,))
            self.forget_page()

    def test_also_open_counts_the_whole_queue_and_not_the_filtered_slice(self):
        # Under `?campaign=Beta` Ann's second DM in Alpha is NOT on the page,
        # and her card still names it: «also open» is about the person, not
        # about the slice the operator narrowed to.
        extra = database.sql(
            """insert into drafts (network, kind, status, body, target_person, campaign_id)
               values ('linkedin', 'dm', 'waiting', 'a second DM to Ann', %s,
                       (select id from campaigns where name = 'Alpha'))
               returning id""",
            (_person_id('ann'),),
        )[0]['id']
        try:
            self.forget_page()
            beta = f'?campaign={_campaign_id("beta")}'
            self.assertIn('ann_waiting_beta', self.cards(beta), 'her Beta card is on the page')
            self.assertNotIn(
                f'name="id" value="{extra}"',
                self.page(beta),
                'the control: her Alpha draft is NOT on this page',
            )
            self.assertEqual(self.contact_of('ann_waiting_beta', beta), ANN_LINE_WITH_ANOTHER)
            # Bob's card sits in the same slice and keeps its silence.
            self.assertIsNone(self.contact_of('bob_waiting_beta', beta))
        finally:
            database.sql('delete from drafts where id = %s', (extra,))
            self.forget_page(beta)
            self.forget_page()


class PageCostTest(QueuePriorContactTestCase):
    """4. The card's new reading costs one statement, and only when it has someone to read about."""

    def test_the_page_costs_the_same_statements_however_many_cards_and_people_it_shows(self):
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['cards'], len(OPEN_DRAFTS))
        self.assertEqual(before['recipients'], RECIPIENT_CARDS)
        _add_volume(VOLUME)
        try:
            after = self.probe(QUERY_COUNT)
        finally:
            _remove_volume()

        self.assertEqual(
            after['cards'], before['cards'] + VOLUME, 'the queue must really have grown'
        )
        self.assertEqual(
            after['recipients'],
            before['recipients'] + VOLUME,
            'and every added card must name a person, so a query per person would show',
        )
        self.assertEqual(
            after['queries'],
            before['queries'],
            'the page grew a statement per card or per person: '
            f'{before["queries"]} → {after["queries"]}\n' + '\n'.join(after['sql']),
        )
        # The mechanism, named: the open drafts are read once (the person came
        # with them) and the whole page's history once.
        self.assertEqual(len(_selecting(after['sql'], 'drafts')), 1, 'the open drafts, once')
        self.assertEqual(len(_selecting(after['sql'], 'interactions')), 1, 'the history, once')

    def test_the_history_statement_reads_the_page_s_recipients_and_nobody_else(self):
        # Gina has a message and no open draft. Dropping the `person__in`
        # filter reads her row — and every other person's in the table — while
        # rendering the same page, so only the statement itself can fail.
        self.assertEqual(
            database.sql(
                'select count(*) as n from interactions where person = %s', (_person_id('gina'),)
            )[0]['n'],
            1,
            'the control: Gina does have a message to be wrongly read',
        )
        measured = self.probe(QUERY_COUNT)
        history = _selecting(measured['sql'], 'interactions')
        self.assertEqual(len(history), 1, f'the history must be read once: {history}')
        statement = history[0]
        self.assertIn('LEFT OUTER JOIN "drafts"', statement, 'each message finds its draft')
        self.assertIn('LEFT OUTER JOIN "campaigns"', statement, 'and its campaign')
        where = statement.split(' WHERE ', 1)[1]
        for person_id in RECIPIENT_IDS:
            with self.subTest(person=person_id):
                self.assertIn(f"'{person_id}'", where)
        self.assertNotIn(
            f"'{_person_id('gina')}'",
            where,
            'a person no open draft names must not be read for',
        )

    def test_nothing_is_read_for_the_history_while_no_open_draft_names_a_person(self):
        with_people = self.probe(QUERY_COUNT)
        open_filter = 'status = any(%s)'
        open_drafts = database.sql(
            f'select id, target_person from drafts where {open_filter}', (list(OPEN_STATUSES),)
        )
        database.sql(
            f'update drafts set target_person = null where {open_filter}',
            (list(OPEN_STATUSES),),
        )
        try:
            without = self.probe(QUERY_COUNT)
        finally:
            for row in open_drafts:
                database.sql(
                    'update drafts set target_person = %s where id = %s',
                    (row['target_person'], row['id']),
                )

        # Positive control: the same page, card for card.
        self.assertEqual(without['cards'], with_people['cards'])
        self.assertEqual(
            without['queries'],
            with_people['queries'] - 1,
            'the history statement must be skipped, and only it: '
            f'{with_people["queries"]} → {without["queries"]}\n' + '\n'.join(without['sql']),
        )
        self.assertEqual(_selecting(without['sql'], 'interactions'), [])
        self.assertEqual(with_people['recipients'], RECIPIENT_CARDS)
        self.assertEqual(without['recipients'], 0, 'and nobody is shown as a recipient')

    def test_the_open_drafts_carry_their_person_rather_than_fetching_it_per_card(self):
        # Names the mechanism the volume example measures: the person is in
        # the one statement that reads the open drafts, not in one per card.
        measured = self.probe(QUERY_COUNT)
        drafts = _selecting(measured['sql'], 'drafts')
        self.assertEqual(len(drafts), 1, f'the open drafts must be read once: {drafts}')
        self.assertIn('LEFT OUTER JOIN "people"', drafts[0], 'the person must come with the draft')


class ApproveUnaffectedTest(QueuePriorContactTestCase):
    """The card says more; the write path does not."""

    def tearDown(self):
        if database is None:
            return
        for row in _drafts():
            database.sql(
                'update drafts set status = %s, approved_at = %s where id = %s',
                (row['status'], row['approved_at'], row['id']),
            )

    def test_approving_a_card_that_carries_the_line_moves_exactly_that_row(self):
        self.assertEqual(self.contact_of('ann_waiting_beta'), ANN_LINE)
        before = _drafts()
        result = self.probe(
            APPROVE_THROUGH_THE_PAGE, PROBE_ID=str(ids['drafts']['ann_waiting_beta'])
        )

        self.assertEqual(result['status'], 302)
        self.assertEqual(result['location'], '/queue/')
        after = _drafts()
        self.assertEqual([row['id'] for row in after], [row['id'] for row in before])
        for was, now in zip(before, after):
            if now['id'] == ids['drafts']['ann_waiting_beta']:
                self.assertEqual(now['status'], 'approved')
                self.assertIsNotNone(now['approved_at'])
                self.assertEqual(now['target_person'], was['target_person'])
                continue
            with self.subTest(draft=now['id']):
                self.assertEqual(now, was, f'draft {now["id"]} must be untouched')


def _drafts():
    return database.sql(
        'select id, status, approved_at, target_person, body from drafts order by id'
    )


class TemplateMarkupTest(unittest.TestCase):
    """The template's live markup, comments stripped. No database.

    The rendering examples above are the ones with teeth, but they skip without
    a local Postgres. These fail on a reverted template even on a run that
    cannot open a database — the precedent of `tests/test_queue_held.py`.
    """

    def setUp(self):
        source = QUEUE_HTML.read_text(encoding='utf-8')
        self.markup = re.sub(
            r'\{%\s*comment\s*%\}.*?\{%\s*endcomment\s*%\}', '', source, flags=re.S
        )

    def test_the_recipient_is_rendered_only_when_the_draft_has_one(self):
        found = re.search(
            r'\{%\s*if\s+draft\.recipient\s*%\}(.*?)\{%\s*endif\s*%\}',
            self.markup,
            re.S,
        )
        self.assertIsNotNone(found, 'the recipient span must sit behind its own guard')
        self.assertIn(
            '<span class="recipient">for <a href="{{ draft.recipient.href }}">', found.group(1)
        )
        self.assertIn('{{ draft.recipient.label }}</a></span>', found.group(1))

    def test_the_line_is_rendered_only_when_one_of_its_halves_has_something_to_say(self):
        found = re.search(
            r'\{%\s*if\s+draft\.earlier\s+or\s+draft\.also_open\s*%\}(.*?)\{%\s*endif\s*%\}',
            self.markup,
            re.S,
        )
        self.assertIsNotNone(found, 'the contact line must sit behind its own guard')
        self.assertIn('<div class="contact">', found.group(1))
        for half in ('{{ draft.earlier }}', '{{ draft.also_open }}'):
            with self.subTest(half=half):
                self.assertIn(half, found.group(1))

    def test_nothing_on_the_page_is_marked_safe(self):
        # Every value here is operator or agent text — a person's name, a
        # campaign name — and reaches the page through autoescape alone.
        self.assertNotIn('|safe', self.markup)
        self.assertNotIn('autoescape', self.markup.lower())

    def test_the_contact_line_is_not_one_of_the_card_s_notice_blocks(self):
        # `.ask` is the warn-coloured block the card's warnings use
        # (`tests/test_queue_held.py` counts them); this line informs and
        # warns nothing.
        self.assertNotIn('<div class="ask">Earlier', self.markup)


class ViewPriorContactTest(unittest.TestCase):
    """The lines the measured examples defend, pinned at the source. No
    database — the precedent of `ViewLoadsTheCampaignTest` in
    `tests/test_queue_campaign.py`."""

    def setUp(self):
        self.source = VIEWS_PY.read_text(encoding='utf-8')

    def test_the_queue_view_loads_the_person_with_the_draft(self):
        self.assertRegex(
            self.source,
            r"Drafts\.objects\s*\.?\s*select_related\([^)]*'target_person'[^)]*\)",
            'queue_page must load the person with the drafts it reads',
        )

    def test_the_history_is_read_through_the_admin_s_own_key_quoting(self):
        self.assertRegex(
            self.source,
            re.compile(r'^from django\.contrib\.admin\.utils import quote$', re.MULTILINE),
            'the id must be quoted by the admin\'s own rule',
        )
        self.assertRegex(
            self.source,
            r"reverse\(\s*'admin:social_people_change'\s*,\s*args=\[quote\(",
            'and the change-page link must be reversed from the quoted id',
        )

    def test_the_history_statement_is_filtered_to_the_page_s_recipients(self):
        self.assertRegex(
            self.source,
            r"Interactions\.objects\.filter\(\s*person__in=",
            'the history must be read for the page\'s recipients and nobody else',
        )


if __name__ == '__main__':
    unittest.main()
