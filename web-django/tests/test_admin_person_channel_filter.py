"""/admin/social/people/ has a "reached on" filter that answers through contact points.

Roadmap scout-95 ("Channels belong to contacts and touches"), slice 9.
`soc people|needs-reply|waiting-on-them --network` match
`people.network = $1 OR EXISTS (a contact_points row on that channel)`, while
the People admin's plain `network` filter reads `people.network` alone: a person
filed on linkedin who holds an email contact point was listed under linkedin in
the admin and under email in the CLI. `ContactChannelFilter` (sidebar title
"reached on", parameter `channel`) is the CLI's answer on the admin; the plain
`network` filter stays as the "filed on" question.

Claims, each the behaviour rather than a configuration tuple:

  1. `?channel=email` returns the person filed on email, the person filed on
     linkedin with an email contact point, and the person with two email contact
     points, each exactly once, and not the person filed on linkedin alone;
  2. `?channel=linkedin` returns the people filed on linkedin, and not a person
     who merely holds an email contact point on another network;
  3. a `bounced` (or `opted_out`) contact point still matches, as in the CLI;
  4. `?channel=` and `?channel=nonsense` narrow nothing and render 200 (a
     redirect would mean the parameter was not claimed);
  5. the sidebar section "reached on" lists the `channels` table's labels in the
     table's order, an operator-added channel included (`contact_points.channel`
     is a foreign key to it, so a contact point cannot sit on a channel the table
     lacks);
  6. a channel the operator added matches through a contact point too;
  7. it composes with the `whose turn` filter and leaves the plain `network`
     filter answering from `people.network` alone;
  8. the declaration: the filter is a `SimpleListFilter` placed right after the
     bare `network` field filter.
  9. the read-only `reached on` COLUMN prints `people.network` UNION the contact points'
     channels (sorted, distinct, any status, never empty) at a constant query count.

Two halves, the convention of the sibling modules: metadata with no database (a
probe subprocess) and rendered pages against a scratch database built from
`schema.sql` by `tests/_db.py`, skipping honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text.

Mutant checks, each run by hand against this module (revert afterwards):

  * **contact-point half dropped** (`Q(network=value)` alone): the people who
    hold a contact point but are filed elsewhere disappear;
  * **`Exists` replaced by a join**: the person with two email contact points is
    listed twice;
  * **contact-point status filtered to `active`**: the bounced example fails.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_channel_filter_test_{os.getpid()}'

A = 'li:a'  # filed on linkedin, one email contact point
B = 'em:b'  # filed on email, no contact point
C = 'li:c'  # filed on linkedin, nothing else
D = 'li:d'  # filed on linkedin, two email contact points
E = 'li:e'  # filed on linkedin, a BOUNCED email contact point only
F = 'x:f'  # filed on x, an operator-added `mastodon` contact point and an operator-added `phone` one
G = 'li:g'  # filed on linkedin, an email contact point, and a message from them
H = 'li:h'  # filed on linkedin, only the backfilled contact point on its own network

NAMES = {
    A: 'Anna Both',
    B: 'Boris Email',
    C: 'Clara Linkedin',
    D: 'Dina Twice',
    E: 'Egor Bounced',
    F: 'Fedor Other',
    G: 'Gleb Talks',
    H: 'Hana Own',
}
NETWORKS = {A: 'linkedin', B: 'email', C: 'linkedin', D: 'linkedin', E: 'linkedin', F: 'x', G: 'linkedin', H: 'linkedin'}
EVERYONE = sorted(NAMES)

EMAIL = sorted([A, B, D, E, G])
LINKEDIN = sorted([A, C, D, E, G, H])

MASTODON = 'mastodon'

PEOPLE_COLUMNS = [
    'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status', 'turn',
    'last_sent', 'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state',
    'created_at', 'addon_name',
]
ACTION_CHECKBOX = 1

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.contrib.admin.filters import SimpleListFilter
from django.db.utils import OperationalError
from social.models import People

model_admin = admin.site._registry[People]
filters = []
for entry in model_admin.list_filter:
    if not isinstance(entry, type):
        filters.append({'kind': 'field', 'name': entry})
        continue
    try:
        spec = entry(None, {}, People, model_admin)
        title, parameter = spec.title, spec.parameter_name
    except OperationalError:
        title = parameter = None
    filters.append({
        'kind': 'filter',
        'class': entry.__name__,
        'is_simple_list_filter': issubclass(entry, SimpleListFilter),
        'title': title,
        'parameter_name': parameter,
    })
print(json.dumps({'filters': filters}))
"""

RENDER_CHANGELIST = """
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

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')
SECTION = re.compile(r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', re.S)
ITEM = re.compile(r'<li([^>]*)>(.*?)</li>', re.S)
CHOICE = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)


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


client = Client()
client.force_login(User.objects.get(username='channel-filter-tests-operator'))
response = client.get(
    reverse('admin:social_people_changelist') + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filters': sidebar_of(body),
}, ensure_ascii=False))
"""

QUERY_COUNT = """
import json
import os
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
client.force_login(User.objects.get(username='channel-filter-tests-operator'))
url = reverse('admin:social_people_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': body.count('class="action-select"'),
}))
"""

VOLUME = 40
VOLUME_PREFIX = 'vol:'

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='channel-filter-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

database = None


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
        _seed()
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _seed():
    """The fixture, once: every example only reads it."""
    database.sql(
        'insert into channels (name, label) values (%s, %s)', (MASTODON, 'Mastodon (ops)')
    )
    for person_id, name in NAMES.items():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, NETWORKS[person_id]),
        )
    _contact(A, 'email', 'active')
    _contact(D, 'email', 'active', 'one')
    _contact(D, 'email', 'active', 'two')
    _contact(E, 'email', 'bounced')
    _contact(F, MASTODON, 'active')
    # A second operator-added channel; its row comes first (the contact_points foreign key).
    database.sql(
        'insert into channels (name, label) values (%s, %s)', ('phone', 'Phone (ops)')
    )
    _contact(F, 'phone', 'active')
    _contact(G, 'email', 'opted_out')
    _contact(H, 'linkedin', 'active')
    # G wrote to us last: `?turn=me` selects G among these people.
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           values ('i-g', '2026-11-01 09:00', 'linkedin', 'in', 'dm', %s)""",
        (G,),
    )


def _contact(person, channel, status, tag=''):
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, %s, %s, %s)""",
        (person, channel, f'{person}-{channel}-{status}{tag}@example.test', status),
    )


class ContactChannelFilterDeclarationTest(unittest.TestCase):
    """No database: the filter is declared where the tests below expect it."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_reached_on_filter_sits_right_after_the_plain_network_filter(self):
        order = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        index = order.index('network')
        self.assertEqual(order[index + 1], 'ContactChannelFilter')

    def test_it_is_a_simple_list_filter_titled_reached_on_with_the_channel_parameter(self):
        spec = next(
            f for f in self.declared['filters'] if f.get('class') == 'ContactChannelFilter'
        )
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'reached on')
        self.assertEqual(spec['parameter_name'], 'channel')


class ContactChannelFilterTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def changelist(self, query=''):
        result = run_probe(
            RENDER_CHANGELIST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_QUERY=query,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)
        self.assertEqual(page['status'], 200, f'the people changelist must render ({query!r})')
        expected = len(PEOPLE_COLUMNS) + ACTION_CHECKBOX
        for row in page['rows']:
            self.assertEqual(len(row), expected)
        return page

    def ids_of(self, page):
        # A list, not a set: a person listed twice must show as two.
        return sorted(row[PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX] for row in page['rows'])

    def section(self, page, title):
        sections = [s for s in page['filters'] if s['title'] == title]
        self.assertEqual(len(sections), 1, f'no single "{title}" filter: {page["filters"]!r}')
        return sections[0]

    def test_email_lists_people_filed_on_email_and_people_holding_an_email_contact_point_once_each(self):
        # D holds two email contact points and is still one row; C has neither.
        found = self.ids_of(self.changelist('?channel=email'))
        self.assertEqual(found, EMAIL)
        self.assertNotIn(C, found)

    def test_linkedin_lists_the_people_filed_on_linkedin_and_not_a_person_filed_elsewhere(self):
        found = self.ids_of(self.changelist('?channel=linkedin'))
        self.assertEqual(found, LINKEDIN)
        self.assertNotIn(B, found)

    def test_a_bounced_and_an_opted_out_contact_point_still_match(self):
        found = self.ids_of(self.changelist('?channel=email'))
        self.assertIn(E, found)
        self.assertIn(G, found)

    def test_an_operator_added_channel_matches_through_a_contact_point(self):
        # F is filed on x, so only the contact point can put them under mastodon.
        self.assertEqual(self.ids_of(self.changelist(f'?channel={MASTODON}')), [F])

    def test_a_second_operator_added_channel_matches_through_a_contact_point(self):
        self.assertEqual(self.ids_of(self.changelist('?channel=phone')), [F])

    def test_an_empty_or_unknown_value_narrows_nothing_and_renders(self):
        for query in ('?channel=', '?channel=nonsense'):
            with self.subTest(query=query):
                self.assertEqual(self.ids_of(self.changelist(query)), EVERYONE)

    def test_the_sidebar_lists_the_channels_table_labels_operator_added_ones_included(self):
        choices = self.section(self.changelist(), 'reached on')['choices']
        labels = [c['label'] for c in choices if c['label'] != 'All']
        self.assertIn('Mastodon (ops)', labels)
        self.assertIn('Phone (ops)', labels)
        rows = database.sql('select label from channels order by name')
        self.assertEqual(labels, [r['label'] for r in rows])
        hrefs = {c['label']: c['href'] for c in choices}
        self.assertEqual(hrefs['Mastodon (ops)'], f'?channel={MASTODON}')

    def test_the_selected_choice_is_marked(self):
        choices = self.section(self.changelist('?channel=email'), 'reached on')['choices']
        selected = [c['label'] for c in choices if c['selected']]
        self.assertEqual(len(selected), 1)
        self.assertNotEqual(selected[0], 'All')

    def test_it_composes_with_the_whose_turn_filter(self):
        # G is the only person whose latest message is theirs.
        self.assertEqual(self.ids_of(self.changelist('?channel=email&turn=me')), [G])
        self.assertEqual(self.ids_of(self.changelist('?channel=linkedin&turn=me')), [G])
        self.assertEqual(self.ids_of(self.changelist(f'?channel={MASTODON}&turn=me')), [])

    def test_the_plain_network_filter_still_reads_people_network_alone(self):
        self.assertEqual(
            self.ids_of(self.changelist('?network__exact=email')), [B]
        )
        self.assertEqual(self.section(self.changelist(), 'network')['title'], 'network')

    # The read-only `reached on` column: `people.network` UNION the contact points' channels.
    def reached_on(self, person_id):
        page = self.changelist()
        column = PEOPLE_COLUMNS.index('reached_on') + ACTION_CHECKBOX
        id_column = PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX
        rows = [r for r in page['rows'] if r[id_column] == person_id]
        self.assertEqual(len(rows), 1)
        return rows[0][column]

    def test_a_linkedin_person_with_an_email_contact_point_reads_both_sorted(self):
        self.assertEqual(self.reached_on(A), 'email, linkedin')

    def test_a_person_with_only_the_backfilled_own_network_contact_point_reads_one_channel(self):
        self.assertEqual(self.reached_on(H), 'linkedin')

    def test_two_contact_points_on_the_same_channel_read_it_once(self):
        self.assertEqual(self.reached_on(D), 'email, linkedin')

    def test_a_bounced_and_an_opted_out_contact_point_still_count(self):
        self.assertEqual(self.reached_on(E), 'email, linkedin')
        self.assertEqual(self.reached_on(G), 'email, linkedin')

    def test_a_person_with_no_contact_point_reads_their_network(self):
        self.assertEqual(self.reached_on(C), 'linkedin')
        self.assertEqual(self.reached_on(B), 'email')

    def test_operator_added_channels_read_as_stored_and_sorted(self):
        self.assertEqual(self.reached_on(F), 'mastodon, phone, x')

    def test_the_changelist_costs_the_same_queries_at_a_few_people_and_at_many(self):
        def probe():
            result = run_probe(
                QUERY_COUNT, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        before = probe()
        database.sql(
            """insert into people (id, name, network)
               select %s || g, 'Volume ' || g, 'linkedin' from generate_series(1, %s) g""",
            (VOLUME_PREFIX, VOLUME),
        )
        # Every volume person populates the subquery: one email and one linkedin contact point.
        database.sql(
            """insert into contact_points (person, channel, address, status)
               select %s || g, c, %s || g || c, 'active'
               from generate_series(1, %s) g, unnest(array['email', 'linkedin']) c""",
            (VOLUME_PREFIX, 'vol-', VOLUME),
        )
        try:
            after = probe()
        finally:
            database.sql('delete from contact_points where person like %s', (VOLUME_PREFIX + '%',))
            database.sql('delete from people where id like %s', (VOLUME_PREFIX + '%',))

        self.assertEqual(before['status'], 200)
        # Positive control: the volume reached the page, so equal counts say something.
        self.assertEqual(after['rows'], before['rows'] + VOLUME)
        self.assertEqual(
            after['queries'],
            before['queries'],
            f'the changelist grew a query per row: {before["queries"]} → {after["queries"]}',
        )


if __name__ == '__main__':
    unittest.main()
