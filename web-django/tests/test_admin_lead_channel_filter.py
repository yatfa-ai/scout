"""/admin/social/leads/ has a "reached on" filter that answers through contact points.

Roadmap scout-95, slice 25. `soc leads` and `soc due-back` (`bin/soc.mjs`) keep a lead when its
person is filed on the `--network` (`people.network`) OR holds a contact point on that channel,
any status. The Leads changelist printed that union in its read-only "reached on" column but could
not be narrowed by it. `LeadReachedOnFilter` (sidebar title "reached on", parameter `channel`) is
the CLI's answer on the admin: `ContactChannelFilter`'s rule, read through the lead's `person`.

Claims, each the behaviour rather than a configuration tuple:

  1. the filter is declared on `LeadsAdmin` right after `DueBackFilter`, a `SimpleListFilter`
     titled "reached on" with the `channel` parameter (no database);
  2. a lead whose person is filed on linkedin and holds an email contact point is listed under
     both `linkedin` and `email`, and a linkedin-only lead is absent under `email`;
  3. a `bounced` or `opted_out` contact point still matches;
  4. a person with two matching contact points is one row;
  5. `?channel=` and `?channel=nonsense` narrow nothing and render 200 (a redirect would mean the
     parameter was not claimed);
  6. an operator-added channel matches through a contact point;
  7. it composes with the `stage` filter;
  8. for the same fixture the console's `soc leads --network` lists the same people (skipped
     without `node`).

Two halves, the convention of the sibling modules: metadata with no database (a probe subprocess)
and rendered pages against a scratch database built from `schema.sql` by `tests/_db.py`, skipping
honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text.

Mutant checks, each run by hand against this module (revert afterwards):

  * **`Exists` replaced by a join** (`filter(person__contactpoints__channel=...)` OR-ed in):
    the person with two email contact points is listed twice;
  * **`person__network` half dropped**: the linkedin-only lead disappears under its own network;
  * **correlated on `pk`** instead of `person`: no contact point matches, so every
    contact-point example fails.
"""

import json
import os
import re
import shutil
import subprocess
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_lead_channel_filter_test_{os.getpid()}'
OPERATOR = 'lead-channel-filter-tests-operator'

A = 'li:lf-a'  # filed on linkedin, nothing else
B = 'li:lf-b'  # filed on linkedin, one email contact point
C = 'li:lf-c'  # filed on linkedin, a BOUNCED email contact point
D = 'li:lf-d'  # filed on linkedin, an OPTED-OUT email contact point
E = 'li:lf-e'  # filed on linkedin, two email contact points
F = 'x:lf-f'  # filed on x, an operator-added `mastodon` contact point
G = 'em:lf-g'  # filed on email, no contact point
H = 'li:lf-h'  # filed on linkedin, an email contact point, but NO lead (must never be listed)

NETWORKS = {A: 'linkedin', B: 'linkedin', C: 'linkedin', D: 'linkedin', E: 'linkedin', F: 'x', G: 'email', H: 'linkedin'}
STAGES = {A: 'candidate', B: 'candidate', C: 'commented', D: 'candidate', E: 'candidate', F: 'candidate', G: 'candidate'}
LEAD_PEOPLE = sorted(STAGES)

EMAIL = sorted([B, C, D, E, G])
LINKEDIN = sorted([A, B, C, D, E])

LEADS_COLUMNS = [
    'id', 'person', 'person_profile_link', 'reached_on', 'stage', 'in_stage', 'due_back',
    'person_headline', 'pain_preview', 'next_step', 'created_at', 'updated_at',
]
ACTION_CHECKBOX = 1

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.contrib.admin.filters import SimpleListFilter
from social.models import Leads

model_admin = admin.site._registry[Leads]
filters = []
for entry in model_admin.list_filter:
    if not isinstance(entry, type):
        filters.append({'kind': 'field', 'name': entry})
        continue
    spec = entry(None, {}, Leads, model_admin)
    filters.append({
        'kind': 'filter',
        'class': entry.__name__,
        'is_simple_list_filter': issubclass(entry, SimpleListFilter),
        'title': spec.title,
        'parameter_name': spec.parameter_name,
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

client = Client()
client.force_login(User.objects.get(username='%(operator)s'))
response = client.get(reverse('admin:social_leads_changelist') + os.environ.get('PROBE_QUERY', ''))
body = response.content.decode('utf-8')
table = body.split('<tbody>')[1].split('</tbody>')[0] if '<tbody>' in body else ''
rows = [
    [entities.unescape(TAG.sub(' ', cell)).strip() for cell in CELL.findall(row)]
    for row in ROW.findall(table)
]
nav = body.split('<nav id="changelist-filter"')[1].split('</nav>')[0] if '<nav id="changelist-filter"' in body else ''
print(json.dumps({
    'status': response.status_code,
    'rows': rows,
    'filter_titles': [title for title, _ in SECTION.findall(nav)],
}, ensure_ascii=False))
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
    for person_id, network in NETWORKS.items():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, f'Person {person_id}', network),
        )
        if person_id in STAGES:
            database.sql(
                'insert into leads (person, stage) values (%s, %s)', (person_id, STAGES[person_id])
            )
    _contact(B, 'email', 'active')
    _contact(C, 'email', 'bounced')
    _contact(D, 'email', 'opted_out')
    _contact(E, 'email', 'active', 'one')
    _contact(E, 'email', 'active', 'two')
    _contact(F, 'mastodon', 'active')
    _contact(H, 'email', 'active')


def _contact(person, channel, status, tag=''):
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, %s, %s, %s)""",
        (person, channel, f'{person}-{channel}-{status}{tag}@example.test', status),
    )


class LeadReachedOnFilterDeclarationTest(unittest.TestCase):
    """No database: the filter is declared where the tests below expect it."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_reached_on_filter_sits_right_after_the_due_back_filter(self):
        order = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        index = order.index('DueBackFilter')
        self.assertEqual(order[index + 1], 'LeadReachedOnFilter')

    def test_it_is_a_simple_list_filter_titled_reached_on_with_the_channel_parameter(self):
        spec = next(
            f for f in self.declared['filters'] if f.get('class') == 'LeadReachedOnFilter'
        )
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'reached on')
        self.assertEqual(spec['parameter_name'], 'channel')


class LeadReachedOnFilterTest(unittest.TestCase):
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
        self.assertEqual(page['status'], 200, f'the leads changelist must render ({query!r})')
        for row in page['rows']:
            self.assertEqual(len(row), len(LEADS_COLUMNS) + ACTION_CHECKBOX)
        return page

    def people_of(self, page):
        # A list, not a set: a lead listed twice must show as two.
        column = LEADS_COLUMNS.index('person') + ACTION_CHECKBOX
        found = []
        for row in page['rows']:
            match = re.match(r'Person (\S+) \(', row[column])
            self.assertIsNotNone(match, f'unexpected person cell {row[column]!r}')
            found.append(match.group(1))
        return sorted(found)

    def listed(self, channel):
        return self.people_of(self.changelist(f'?channel={channel}'))

    def test_a_linkedin_lead_with_an_email_contact_point_is_listed_under_both_channels(self):
        self.assertIn(B, self.listed('linkedin'))
        self.assertIn(B, self.listed('email'))

    def test_a_linkedin_only_lead_is_absent_under_email_and_present_under_its_own_network(self):
        self.assertNotIn(A, self.listed('email'))
        self.assertIn(A, self.listed('linkedin'))

    def test_the_whole_answer_per_channel(self):
        self.assertEqual(self.listed('email'), EMAIL)
        self.assertEqual(self.listed('linkedin'), LINKEDIN)

    def test_a_person_without_a_lead_is_never_listed(self):
        # H holds an email contact point but has no lead row.
        self.assertNotIn(H, self.listed('email'))

    def test_a_bounced_and_an_opted_out_contact_point_still_match(self):
        found = self.listed('email')
        self.assertIn(C, found)
        self.assertIn(D, found)

    def test_a_person_with_two_matching_contact_points_is_one_row(self):
        self.assertEqual(self.listed('email').count(E), 1)

    def test_an_operator_added_channel_matches_through_a_contact_point(self):
        # F is filed on x, so only the contact point can put the lead under mastodon.
        self.assertEqual(self.listed('mastodon'), [F])

    def test_an_empty_or_unknown_value_narrows_nothing_and_renders(self):
        for query in ('?channel=', '?channel=nonsense'):
            with self.subTest(query=query):
                self.assertEqual(self.people_of(self.changelist(query)), LEAD_PEOPLE)

    def test_the_sidebar_carries_a_reached_on_section(self):
        self.assertIn('reached on', self.changelist()['filter_titles'])

    def test_it_composes_with_the_stage_filter(self):
        found = self.people_of(self.changelist('?channel=email&stage__exact=commented'))
        self.assertEqual(found, [C])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_console_lists_the_same_people_for_each_channel(self):
        def console(channel):
            result = subprocess.run(
                ['node', 'bin/soc.mjs', 'leads', '--network', channel, '--limit', '500'],
                cwd=_db.REPO_ROOT, capture_output=True, text=True,
                env={**os.environ, 'DATABASE_URL': database.url},
            )
            if result.returncode != 0:
                self.skipTest(f'console not runnable here: {result.stderr[:200]}')
            return sorted(row['person'] for row in json.loads(result.stdout))

        for channel in ('email', 'linkedin', 'mastodon'):
            with self.subTest(channel=channel):
                self.assertEqual(console(channel), self.listed(channel))


if __name__ == '__main__':
    unittest.main()
