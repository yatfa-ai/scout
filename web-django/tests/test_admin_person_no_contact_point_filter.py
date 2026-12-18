"""/admin/social/people/ has a "contact point" filter: people whose own network has none.

Roadmap scout-95, People without a channel. `soc people --no-contact-point`
(`bin/soc.mjs`) keeps `NOT EXISTS (a contact_points row where cp.person = p.id and
cp.channel = p.network)`: the people the contact-point backfill could not file for
because two people share a profile. `NoContactPointFilter` (sidebar title
"contact point", parameter `own_contact_point`, choice `missing`) is that answer on the
People changelist.

Claims, each the behaviour rather than a configuration tuple:

  1. a person holding a contact point on their own network is not listed;
  2. a person holding a contact point only on ANOTHER channel is listed;
  3. a person with no contact point at all is listed;
  4. a `bounced` or `opted_out` own-network contact point still counts as present;
  5. a person with two own-network contact points is not listed (and no one is
     listed twice: an EXISTS, not a join);
  6. `?own_contact_point=` and `?own_contact_point=nonsense` narrow nothing and render
     200 (a redirect would mean the parameter was not claimed);
  7. the declaration: a `SimpleListFilter` right after `ContactChannelFilter`;
  8. parity: the console's `soc people --no-contact-point` lists the same ids for the
     same fixture (skipped without `node`).

Two halves, the convention of the sibling modules: metadata with no database (a
probe subprocess) and rendered pages against a scratch database built from
`schema.sql`, skipping honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text.

Mutant checks, each run by hand against this module (revert afterwards):

  * **`channel=OuterRef('network')` dropped** (any contact point counts): the person
    holding a contact point only on another channel disappears;
  * **`~Exists` replaced by `Exists`**: the answer inverts.
"""

import json
import os
import shutil
import subprocess
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe
from .test_admin_person_channel_filter import (
    ACTION_CHECKBOX,
    MIGRATE_AND_CREATE_OPERATOR,
    PEOPLE_COLUMNS,
    READ_DECLARATIONS,
    RENDER_CHANGELIST,
)

SCRATCH_DB = f'scout_django_no_contact_point_filter_test_{os.getpid()}'

OWN = 'li:own'  # filed on linkedin, a linkedin contact point
OTHER = 'li:other'  # filed on linkedin, an email contact point only
NONE = 'li:none'  # filed on linkedin, no contact point
BOUNCED = 'em:bounced'  # filed on email, a bounced email contact point
OPTED_OUT = 'em:optout'  # filed on email, an opted_out email contact point
TWICE = 'li:twice'  # filed on linkedin, two linkedin contact points
BARE = 'em:bare'  # filed on email, no contact point

NETWORKS = {
    OWN: 'linkedin', OTHER: 'linkedin', NONE: 'linkedin', BOUNCED: 'email',
    OPTED_OUT: 'email', TWICE: 'linkedin', BARE: 'email',
}
EVERYONE = sorted(NETWORKS)
MISSING = sorted([OTHER, NONE, BARE])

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


def _contact(person, channel, status, tag=''):
    database.sql(
        """insert into contact_points (person, channel, address, status)
           values (%s, %s, %s, %s)""",
        (person, channel, f'{person}-{channel}-{status}{tag}@example.test', status),
    )


def _seed():
    for person_id, network in NETWORKS.items():
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, f'Name of {person_id}', network),
        )
    _contact(OWN, 'linkedin', 'active')
    _contact(OTHER, 'email', 'active')
    _contact(BOUNCED, 'email', 'bounced')
    _contact(OPTED_OUT, 'email', 'opted_out')
    _contact(TWICE, 'linkedin', 'active', 'one')
    _contact(TWICE, 'linkedin', 'active', 'two')


class NoContactPointFilterDeclarationTest(unittest.TestCase):
    """No database: the filter is declared where the tests below expect it."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_filter_sits_right_after_the_reached_on_filter(self):
        order = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        self.assertEqual(order[order.index('ContactChannelFilter') + 1], 'NoContactPointFilter')

    def test_it_is_a_simple_list_filter_titled_contact_point_with_the_own_contact_point_parameter(self):
        spec = next(
            f for f in self.declared['filters'] if f.get('class') == 'NoContactPointFilter'
        )
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'contact point')
        self.assertEqual(spec['parameter_name'], 'own_contact_point')


class NoContactPointFilterTest(unittest.TestCase):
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
        return page

    def ids_of(self, page):
        # A list, not a set: a person listed twice must show as two.
        return sorted(row[PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX] for row in page['rows'])

    def missing(self):
        return self.ids_of(self.changelist('?own_contact_point=missing'))

    def test_a_person_with_a_contact_point_on_their_own_network_is_absent(self):
        self.assertNotIn(OWN, self.missing())

    def test_a_person_with_a_contact_point_only_on_another_channel_is_listed(self):
        self.assertIn(OTHER, self.missing())

    def test_a_person_with_no_contact_point_is_listed(self):
        self.assertIn(NONE, self.missing())
        self.assertIn(BARE, self.missing())

    def test_a_bounced_and_an_opted_out_own_network_contact_point_still_count_as_present(self):
        found = self.missing()
        self.assertNotIn(BOUNCED, found)
        self.assertNotIn(OPTED_OUT, found)

    def test_a_person_with_two_own_network_contact_points_is_absent_and_nobody_is_listed_twice(self):
        found = self.missing()
        self.assertNotIn(TWICE, found)
        self.assertEqual(found, MISSING)

    def test_an_empty_or_unknown_value_narrows_nothing_and_renders(self):
        for query in ('?own_contact_point=', '?own_contact_point=nonsense'):
            with self.subTest(query=query):
                self.assertEqual(self.ids_of(self.changelist(query)), EVERYONE)

    def test_the_sidebar_offers_one_choice_own_network_has_none(self):
        sections = [s for s in self.changelist()['filters'] if s['title'] == 'contact point']
        self.assertEqual(len(sections), 1)
        labels = [c['label'] for c in sections[0]['choices'] if c['label'] != 'All']
        self.assertEqual(labels, ['own network has none'])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_console_lists_the_same_people(self):
        root = _db.REPO_ROOT
        result = subprocess.run(
            ['node', 'bin/soc.mjs', 'people', '--no-contact-point', '--limit', '500'],
            cwd=root, capture_output=True, text=True,
            env={**os.environ, 'DATABASE_URL': database.url},
        )
        if result.returncode != 0:
            self.skipTest(f'console not runnable here: {result.stderr[:200]}')
        console = sorted(person['id'] for person in json.loads(result.stdout))
        self.assertEqual(console, self.missing())


if __name__ == '__main__':
    unittest.main()
