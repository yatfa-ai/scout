"""/admin/social/leads/ has a read-only "reached on" column, from contact points.

Roadmap scout-95, slice 17. The People changelist (`PeopleAdmin.reached_on`) and the Node
Leads tab ("Reached on" line) print every channel a person is reached on: `people.network`
UNION the channels of their contact points. The Django Leads changelist named a lead's person
and nothing more, so an operator working the funnel there could not see that a person filed on
linkedin also holds an email contact point. `LeadsAdmin.reached_on` is that union, from the same
function (`social.admin._reached_on`) and the same correlated subquery (`_contact_channels`,
correlated on `leads.person`) as the People column.

Claims, each read back from a rendered changelist on a scratch database built from `schema.sql`:

  1. a lead whose person has only a network reads that network, so the cell is never empty;
  2. a person filed on linkedin with an email contact point reads `email, linkedin`;
  3. a `bounced` and an `opted_out` contact point still count, as on the People column;
  4. two contact points on one channel read it once, and a contact point on the person's own
     network does not repeat it;
  5. operator-added channels read as stored, sorted;
  6. the changelist costs the same number of queries at a few leads and at many, however many
     contact points each person holds;
  7. the column is declared where the pin expects it (no database) and is not sortable.

With no reachable Postgres the database examples skip honestly, like the sibling modules.

Mutant checks, each run by hand against this module (revert afterwards):

  * **correlated on `pk`** (the People default) instead of `person`: the subquery matches the
    lead's own id against `contact_points.person`, so every contact-point example fails;
  * **status filtered to `active`**: the bounced / opted-out examples fail;
  * **network half dropped**: the network-only example reads empty.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_lead_channel_column_test_{os.getpid()}'

A = 'li:lc-a'  # filed on linkedin, nothing else
B = 'li:lc-b'  # filed on linkedin, one email contact point
C = 'li:lc-c'  # filed on linkedin, a BOUNCED email contact point
D = 'li:lc-d'  # filed on linkedin, an OPTED-OUT email contact point
E = 'li:lc-e'  # filed on linkedin, two email contact points and one on linkedin itself
F = 'x:lc-f'  # filed on x, operator-added `mastodon` and `phone` contact points
G = 'em:lc-g'  # filed on email, no contact point

NETWORKS = {A: 'linkedin', B: 'linkedin', C: 'linkedin', D: 'linkedin', E: 'linkedin', F: 'x', G: 'email'}

EXPECTED = {
    A: 'linkedin',
    B: 'email, linkedin',
    C: 'email, linkedin',
    D: 'email, linkedin',
    E: 'email, linkedin',
    F: 'mastodon, phone, x',
    G: 'email',
}

LEADS_COLUMNS = [
    'id', 'person', 'person_profile_link', 'reached_on', 'stage', 'in_stage', 'due_back',
    'person_headline', 'pain_preview', 'next_step', 'created_at', 'updated_at',
]
ACTION_CHECKBOX = 1

OPERATOR = 'lead-channel-column-tests-operator'

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import Leads

model_admin = admin.site._registry[Leads]
column = model_admin.reached_on
print(json.dumps({
    'list_display': list(model_admin.list_display),
    'description': getattr(column, 'short_description', None),
    'ordering': getattr(column, 'admin_order_field', None),
}))
"""

RENDER_CHANGELIST = """
import json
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

client = Client()
client.force_login(User.objects.get(username='%(operator)s'))
response = client.get(reverse('admin:social_leads_changelist'))
body = response.content.decode('utf-8')
table = body.split('<tbody>')[1].split('</tbody>')[0] if '<tbody>' in body else ''
rows = [
    [entities.unescape(TAG.sub(' ', cell)).strip() for cell in CELL.findall(row)]
    for row in ROW.findall(table)
]
print(json.dumps({'status': response.status_code, 'rows': rows}, ensure_ascii=False))
""" % {'operator': OPERATOR}

QUERY_COUNT = """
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
client.force_login(User.objects.get(username='%(operator)s'))
url = reverse('admin:social_leads_changelist')
client.get(url)  # warm-up
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': body.count('class="action-select"'),
}))
""" % {'operator': OPERATOR}

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='%(operator)s',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
""" % {'operator': OPERATOR}

VOLUME = 40
VOLUME_PREFIX = 'vol-lc:'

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
    database.sql('insert into channels (name, label) values (%s, %s)', ('mastodon', 'Mastodon (ops)'))
    database.sql('insert into channels (name, label) values (%s, %s)', ('phone', 'Phone (ops)'))
    for person_id, network in NETWORKS.items():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, f'Person {person_id}', network),
        )
        database.sql('insert into leads (person) values (%s)', (person_id,))
    _contact(B, 'email', 'active')
    _contact(C, 'email', 'bounced')
    _contact(D, 'email', 'opted_out')
    _contact(E, 'email', 'active', 'one')
    _contact(E, 'email', 'active', 'two')
    _contact(E, 'linkedin', 'active')
    _contact(F, 'mastodon', 'active')
    _contact(F, 'phone', 'active')


def _contact(person, channel, status, tag=''):
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, %s, %s, %s)""",
        (person, channel, f'{person}-{channel}-{status}{tag}@example.test', status),
    )


class LeadReachedOnDeclarationTest(unittest.TestCase):
    """No database: the column is declared where the pin expects it."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_reached_on_column_sits_after_the_profile_link_and_before_the_stage(self):
        order = self.declared['list_display']
        index = order.index('person_profile_link')
        self.assertEqual(order[index + 1], 'reached_on')
        self.assertEqual(order[index + 2], 'stage')

    def test_the_column_is_titled_reached_on_and_is_not_sortable(self):
        self.assertEqual(self.declared['description'], 'reached on')
        self.assertIsNone(self.declared['ordering'])


class LeadReachedOnColumnTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def changelist(self):
        result = run_probe(RENDER_CHANGELIST, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)
        self.assertEqual(page['status'], 200, 'the leads changelist must render')
        for row in page['rows']:
            self.assertEqual(len(row), len(LEADS_COLUMNS) + ACTION_CHECKBOX)
        return page

    def reached_on(self, person_id):
        page = self.changelist()
        person = LEADS_COLUMNS.index('person') + ACTION_CHECKBOX
        column = LEADS_COLUMNS.index('reached_on') + ACTION_CHECKBOX
        rows = [r for r in page['rows'] if r[person].startswith(f'Person {person_id} (')]
        self.assertEqual(len(rows), 1, f'{person_id} must be listed exactly once')
        return rows[0][column]

    def test_a_lead_whose_person_has_only_a_network_reads_that_network(self):
        self.assertEqual(self.reached_on(A), 'linkedin')
        self.assertEqual(self.reached_on(G), 'email')

    def test_a_linkedin_person_with_an_email_contact_point_reads_both_sorted(self):
        self.assertEqual(self.reached_on(B), EXPECTED[B])

    def test_a_bounced_and_an_opted_out_contact_point_still_count(self):
        self.assertEqual(self.reached_on(C), EXPECTED[C])
        self.assertEqual(self.reached_on(D), EXPECTED[D])

    def test_duplicate_channels_and_the_own_network_contact_point_each_read_once(self):
        self.assertEqual(self.reached_on(E), EXPECTED[E])

    def test_operator_added_channels_read_as_stored_and_sorted(self):
        self.assertEqual(self.reached_on(F), EXPECTED[F])

    def test_no_lead_reads_an_empty_cell(self):
        page = self.changelist()
        column = LEADS_COLUMNS.index('reached_on') + ACTION_CHECKBOX
        cells = [row[column] for row in page['rows']]
        self.assertEqual(len(cells), len(NETWORKS))
        self.assertTrue(all(cells), f'an empty reached on cell: {cells!r}')

    def test_the_changelist_costs_the_same_queries_at_a_few_leads_and_at_many(self):
        def probe():
            result = run_probe(QUERY_COUNT, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
            self.assertEqual(result.returncode, 0, result.stderr)
            return json.loads(result.stdout)

        before = probe()
        database.sql(
            """insert into people (id, name, network)
               select %s || g, 'Volume ' || g, 'linkedin' from generate_series(1, %s) g""",
            (VOLUME_PREFIX, VOLUME),
        )
        database.sql(
            """insert into leads (person)
               select %s || g from generate_series(1, %s) g""",
            (VOLUME_PREFIX, VOLUME),
        )
        # Every volume person holds two contact points, so the subquery is populated on each row.
        database.sql(
            """insert into contact_points (person, channel, address, status)
               select %s || g, c, %s || g || c, 'active'
               from generate_series(1, %s) g, unnest(array['email', 'linkedin']) c""",
            (VOLUME_PREFIX, 'vol-lc-', VOLUME),
        )
        try:
            after = probe()
        finally:
            database.sql('delete from contact_points where person like %s', (VOLUME_PREFIX + '%',))
            database.sql('delete from leads where person like %s', (VOLUME_PREFIX + '%',))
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
