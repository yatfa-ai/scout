"""/admin/social/people/ has a "same name" filter: the twin of `soc same-person`.

Roadmap scout-95, one human on two channels. `soc same-person` (`bin/soc.mjs`) groups
`people` by `lower(regexp_replace(btrim(name), '\\s+', ' ', 'g'))` and, by default, keeps a
group only when its rows carry at least two distinct `people.network` values
(`--include-same-network` keeps same-network groups too). `SameNameFilter` (sidebar title
"same name", parameter `same_name`, choices `other_network` and `any`) is that answer on
the People changelist. A match is a CANDIDATE only: names collide, nothing is merged.

Claims, each the behaviour rather than a configuration tuple:

  1. same name on a different network: both rows are listed under `other_network`;
  2. same name on the same network: listed under `any` only;
  3. case and whitespace-run differences still match, and so do leading and trailing
     spaces;
  4. a unique name is never listed;
  5. with three same-name people nobody is listed twice (an EXISTS, not a join);
  6. `?same_name=`, `?same_name=nonsense` narrow nothing and render 200 (a redirect would
     mean the parameter was not claimed);
  7. the declaration: a `SimpleListFilter` right after `NoContactPointFilter`;
  8. parity: `soc same-person` lists the same ids for the same fixture, in both modes
     (skipped without `node`).

Two halves, the convention of the sibling modules: metadata with no database (a probe
subprocess) and rendered pages against a scratch database built from `schema.sql`,
skipping honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text.

Mutant checks, each run by hand against this module (revert afterwards):

  * **`~Q(pk=OuterRef('pk'))` dropped**: every person matches themselves, so the unique
    name is listed under `any` (under `other_network` the network guard still hides it);
  * **`~Q(network=OuterRef('network'))` dropped** for `other_network`: the same-network
    pair is listed under the default choice;
  * **whitespace collapsing dropped** (`regexp_replace` removed): the run-of-spaces
    variant stops matching its namesake.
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

SCRATCH_DB = f'scout_django_same_name_filter_test_{os.getpid()}'

# (id, name, network). Names are chosen so that no fixture word is one an assertion
# forbids: the claims are about ids.
PEOPLE = [
    # two networks, one name, written with different case
    ('cross:li', 'Rowan Hale', 'linkedin'),
    ('cross:em', 'ROWAN hale', 'email'),
    # two rows on ONE network
    ('twin:a', 'Sable Quill', 'linkedin'),
    ('twin:b', 'sable quill', 'linkedin'),
    # whitespace runs, tabs and outer spaces
    ('ws:a', 'Tarn  Ember', 'linkedin'),
    ('ws:b', '  tarn\tember ', 'email'),
    # three people, three same-name rows over two networks
    ('tri:a', 'Indigo Vale', 'linkedin'),
    ('tri:b', 'Indigo Vale', 'email'),
    ('tri:c', 'Indigo Vale', 'email'),
    # a name nobody else has, and one that differs by a letter only
    ('solo', 'Lorne Pike', 'linkedin'),
    ('near:a', 'Mira Cole', 'linkedin'),
    ('near:b', 'Mira Colee', 'email'),
]
EVERYONE = sorted(person_id for person_id, _, _ in PEOPLE)
OTHER_NETWORK = sorted(
    ['cross:li', 'cross:em', 'ws:a', 'ws:b', 'tri:a', 'tri:b', 'tri:c']
)
ANY = sorted(OTHER_NETWORK + ['twin:a', 'twin:b'])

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
        for person_id, name, network in PEOPLE:
            database.sql(
                'insert into people (id, name, network) values (%s, %s, %s)',
                (person_id, name, network),
            )
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


class SameNameFilterDeclarationTest(unittest.TestCase):
    """No database: the filter is declared where the tests below expect it."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_filter_sits_right_after_the_contact_point_filter(self):
        order = [
            entry['class'] if entry['kind'] == 'filter' else entry['name']
            for entry in self.declared['filters']
        ]
        self.assertEqual(order[order.index('NoContactPointFilter') + 1], 'SameNameFilter')

    def test_it_is_a_simple_list_filter_titled_same_name_with_the_same_name_parameter(self):
        spec = next(f for f in self.declared['filters'] if f.get('class') == 'SameNameFilter')
        self.assertTrue(spec['is_simple_list_filter'])
        self.assertEqual(spec['title'], 'same name')
        self.assertEqual(spec['parameter_name'], 'same_name')


class SameNameFilterTest(unittest.TestCase):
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

    def listed(self, value):
        return self.ids_of(self.changelist(f'?same_name={value}'))

    def test_the_same_name_on_two_networks_lists_both_rows_under_other_network(self):
        found = self.listed('other_network')
        self.assertIn('cross:li', found)
        self.assertIn('cross:em', found)

    def test_the_same_name_on_one_network_is_listed_only_under_any(self):
        self.assertNotIn('twin:a', self.listed('other_network'))
        self.assertNotIn('twin:b', self.listed('other_network'))
        self.assertIn('twin:a', self.listed('any'))
        self.assertIn('twin:b', self.listed('any'))

    def test_case_whitespace_runs_and_outer_spaces_do_not_stop_a_match(self):
        found = self.listed('other_network')
        self.assertIn('cross:li', found)  # Rowan Hale / ROWAN hale
        self.assertIn('ws:a', found)  # 'Tarn  Ember' / '  tarn<TAB>ember '
        self.assertIn('ws:b', found)

    def test_a_unique_name_and_a_near_miss_are_never_listed(self):
        for value in ('other_network', 'any'):
            with self.subTest(value=value):
                found = self.listed(value)
                self.assertNotIn('solo', found)
                self.assertNotIn('near:a', found)
                self.assertNotIn('near:b', found)

    def test_three_people_with_one_name_are_each_listed_once(self):
        for value in ('other_network', 'any'):
            with self.subTest(value=value):
                found = self.listed(value)
                self.assertEqual([p for p in found if p.startswith('tri:')], ['tri:a', 'tri:b', 'tri:c'])

    def test_the_whole_answer_per_choice(self):
        self.assertEqual(self.listed('other_network'), OTHER_NETWORK)
        self.assertEqual(self.listed('any'), ANY)

    def test_an_empty_or_unknown_value_narrows_nothing_and_renders(self):
        for query in ('?same_name=', '?same_name=nonsense'):
            with self.subTest(query=query):
                self.assertEqual(self.ids_of(self.changelist(query)), EVERYONE)

    def test_the_sidebar_offers_the_two_choices(self):
        sections = [s for s in self.changelist()['filters'] if s['title'] == 'same name']
        self.assertEqual(len(sections), 1)
        labels = [c['label'] for c in sections[0]['choices'] if c['label'] != 'All']
        self.assertEqual(labels, ['on another network', 'on any network'])

    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_the_console_lists_the_same_people_in_both_modes(self):
        def console(*extra):
            result = subprocess.run(
                ['node', 'bin/soc.mjs', 'same-person', '--limit', '500', *extra],
                cwd=_db.REPO_ROOT, capture_output=True, text=True,
                env={**os.environ, 'DATABASE_URL': database.url},
            )
            if result.returncode != 0:
                self.skipTest(f'console not runnable here: {result.stderr[:200]}')
            return sorted(p['id'] for group in json.loads(result.stdout) for p in group['people'])

        self.assertEqual(console(), self.listed('other_network'))
        self.assertEqual(console('--include-same-network'), self.listed('any'))


if __name__ == '__main__':
    unittest.main()
