"""The People admin's search box also finds a person by a contact point's address or label.

Roadmap scout-95 ("a person is found by any of their contact points"), slice 10.
`PeopleAdmin.search_fields` is columns of `people` alone, so an email address held
only as a contact point found nobody in the People changelist; `ContactPointsAdmin`
found the contact-point row but not the person. `PeopleAdmin.get_search_results`
keeps Django's per-term semantics (whitespace-split terms ANDed, each term matching
any `search_fields` column) and ORs an EXISTS over `contact_points` (address or label,
case-insensitive) into every term.

Claims, each the behaviour rather than a configuration tuple:

  1. an address held only as a contact point finds the person; so does a label;
  2. a person with two matching contact points is one row (no DISTINCT needed);
  3. a `bounced` contact point still matches, as in `ContactChannelFilter`;
  4. the existing fields still search (name, profile) and an unrelated term finds no
     one;
  5. two terms AND across fields: a name term plus an address term narrows to the
     person who satisfies both, and a pair satisfied by two different people finds none;
  6. it composes with the "reached on" and "whose turn" filters;
  7. `%` and `_` in the term match literally, never as LIKE wildcards;
  8. a quoted phrase stays one term.

Two halves, the convention of the sibling modules: a declaration with no database (a
probe subprocess) and rendered pages against a scratch database built from `schema.sql`
by `tests/_db.py`, skipping honestly with no reachable Postgres.

⚠️ Every claim about CONTENT is asserted on extracted CELLS, never on page text.

Mutant checks, each run by hand against this module (revert afterwards):

  * **`Exists` replaced by a join** (`Q(contactpoints__address__icontains=bit)` in the
    per-term OR): the person with two matching contact points is listed twice;
  * **override dropped**: the address-only claim (1) fails, and so do the claims that build on it.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_contact_search_test_{os.getpid()}'

A = 'li:a'  # filed on linkedin, one email contact point
B = 'em:b'  # filed on email, two contact points that both contain "twice"
C = 'li:c'  # filed on linkedin, no contact point at all
D = 'li:d'  # filed on linkedin, a BOUNCED email contact point only
E = 'li:e'  # filed on linkedin, a labelled contact point, and a message from them
F = 'x:f'  # filed on x, contact points holding a literal `%` and a literal `_`
G = 'li:g'  # filed on linkedin, a `phone` contact point

NAMES = {
    A: 'Anna Both',
    B: 'Boris Twice',
    C: 'Clara Alone',
    D: 'Dina Bounced',
    E: 'Egor Labelled',
    F: 'Fedor Wild',
    G: 'Gleb Phone',
}
NETWORKS = {A: 'linkedin', B: 'email', C: 'linkedin', D: 'linkedin', E: 'linkedin', F: 'x', G: 'linkedin'}
PROFILES = {C: 'https://example.test/in/clara-unique-slug'}
EVERYONE = sorted(NAMES)

PEOPLE_COLUMNS = [
    'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status', 'turn',
    'last_sent', 'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state',
    'created_at', 'addon_name',
]
ACTION_CHECKBOX = 1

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
client.force_login(User.objects.get(username='contact-search-tests-operator'))
response = client.get(
    reverse('admin:social_people_changelist'), json.loads(os.environ.get('PROBE_PARAMS', '{}'))
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filters': sidebar_of(body),
}, ensure_ascii=False))
"""


READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from social.models import People

model_admin = admin.site._registry[People]
print(json.dumps({
    'search_fields': list(model_admin.search_fields),
    'overrides': 'get_search_results' in type(model_admin).__dict__,
}))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='contact-search-tests-operator',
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
    for person_id, name in NAMES.items():
        database.sql(
            'insert into people (id, name, network, profile) values (%s, %s, %s, %s)',
            (person_id, name, NETWORKS[person_id], PROFILES.get(person_id)),
        )
    _contact(A, 'email', 'anna.only@contact-only.test')
    _contact(B, 'email', 'boris.one@twice.test')
    _contact(B, 'linkedin', 'boris.two@twice.test')
    _contact(D, 'email', 'dina@bounced.test', status='bounced')
    _contact(E, 'email', 'egor@shared.test', label='Work desk')
    _contact(F, 'email', '100%real@wild.test')
    _contact(F, 'linkedin', 'a_b@wild.test')
    # contact_points.channel is a foreign key to channels(name): the channel row first.
    database.sql(
        "insert into channels (name, label) values ('phone', 'Phone') on conflict (name) do nothing"
    )
    _contact(G, 'phone', '+000 555 0100')
    # E wrote to us last: `?turn=me` selects E among these people.
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, person)
           values ('i-e', '2026-11-01 09:00', 'linkedin', 'in', 'dm', %s)""",
        (E,),
    )


def _contact(person, channel, address, status='active', label=None):
    database.sql(
        """insert into contact_points (person, channel, address, status, label)
           values (%s, %s, %s, %s, %s)""",
        (person, channel, address, status, label),
    )


class PeopleContactSearchDeclarationTest(unittest.TestCase):
    """No database: the override exists and the search_fields tuple is as it was."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_search_fields_tuple_is_untouched_and_the_override_is_on_the_people_admin(self):
        self.assertEqual(
            self.declared['search_fields'],
            ['id', 'name', 'headline', 'relevance', 'profile', 'location', 'company', 'role'],
        )
        self.assertTrue(self.declared['overrides'])


class PeopleContactSearchTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def changelist(self, **params):
        result = run_probe(
            RENDER_CHANGELIST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_PARAMS=json.dumps(params),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        page = json.loads(result.stdout)
        self.assertEqual(page['status'], 200, f'the people changelist must render ({params!r})')
        expected = len(PEOPLE_COLUMNS) + ACTION_CHECKBOX
        for row in page['rows']:
            self.assertEqual(len(row), expected)
        return page

    def found(self, term, **params):
        # A list, not a set: a person listed twice must show as two.
        page = self.changelist(q=term, **params)
        return sorted(row[PEOPLE_COLUMNS.index('id') + ACTION_CHECKBOX] for row in page['rows'])

    def test_an_address_held_only_as_a_contact_point_finds_the_person(self):
        # `anna.only@contact-only.test` is in no column of `people`.
        self.assertEqual(self.found('anna.only@contact-only.test'), [A])
        self.assertEqual(self.found('CONTACT-ONLY.test'), [A])

    def test_a_contact_point_label_finds_the_person(self):
        self.assertEqual(self.found('work desk'), [E])

    def test_a_person_with_two_matching_contact_points_is_listed_once(self):
        # Both of B's contact points hold "twice.test".
        self.assertEqual(self.found('twice.test'), [B])

    def test_a_bounced_contact_point_still_matches(self):
        self.assertEqual(self.found('dina@bounced.test'), [D])

    def test_the_existing_fields_still_search_and_an_unrelated_term_finds_no_one(self):
        self.assertEqual(self.found('Clara'), [C])
        self.assertEqual(self.found('clara-unique-slug'), [C])
        self.assertEqual(self.found('no-such-thing-anywhere'), [])

    def test_a_name_that_is_also_a_term_in_an_address_matches_either_way(self):
        # "anna" is A's name AND part of A's address: still one row.
        self.assertEqual(self.found('anna'), [A])

    def test_two_terms_are_anded_across_a_field_and_a_contact_point(self):
        self.assertEqual(self.found('Boris twice.test'), [B])
        # Each term has a match, but in two different people: no one satisfies both.
        self.assertEqual(self.found('Clara twice.test'), [])
        # A name term and an address term of one person, either order.
        self.assertEqual(self.found('shared.test Egor'), [E])

    def test_a_quoted_phrase_is_one_term(self):
        self.assertEqual(self.found('"Work desk"'), [E])
        self.assertEqual(self.found('"desk Work"'), [])

    def test_percent_and_underscore_in_the_term_match_literally(self):
        self.assertEqual(self.found('100%real'), [F])
        self.assertEqual(self.found('a_b@'), [F])
        # Were `%` / `_` wildcards, these would match the people above.
        self.assertEqual(self.found('%'), [F])
        self.assertEqual(self.found('anna_only'), [])
        self.assertEqual(self.found('boris%twice'), [])

    def test_it_composes_with_the_reached_on_filter(self):
        # B holds an email and a linkedin contact point; E and D hold email ones.
        self.assertEqual(self.found('twice.test', channel='email'), [B])
        self.assertEqual(self.found('twice.test', channel='nonsense'), [B])  # unknown value narrows nothing
        self.assertEqual(self.found('+000 555', channel='email'), [])  # G: phone only, filed on linkedin
        self.assertEqual(self.found('.test', channel='email'), sorted([A, B, D, E, F]))

    def test_it_composes_with_the_whose_turn_filter(self):
        # E is the only person whose latest message is theirs.
        self.assertEqual(self.found('shared.test', turn='me'), [E])
        self.assertEqual(self.found('twice.test', turn='me'), [])

    def test_an_empty_search_lists_everyone(self):
        self.assertEqual(self.found(''), EVERYONE)


if __name__ == '__main__':
    unittest.main()
