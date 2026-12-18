"""The six person research columns are read in the admin, and a person-form save cannot rewrite them.

`soc person --location/--timezone/--role/--company/--job-hunting/--researched-at` writes what WE
learned about a person into six nullable `people` columns (`schema.sql`). The Django admin modelled
none of them, so the operator could not see where a person is, when we last researched them, or
whether they are job hunting. `social.models.People` now models them (`editable=False`, so no form
carries them) and `social.admin.PeopleAdmin` shows them, and it also has to guard them: once the
columns are modelled, `ModelAdmin.save_model` -> `Model.save()` UPDATEs every concrete column from the
instance the form loaded, so a `soc person --location ...` that lands while the operator has a page
open would be overwritten with the stale values. `PeopleAdmin.save_model` therefore saves with
`update_fields` naming every column except the six.

Five claims, each the behaviour rather than a configuration tuple:

  (a) the values render on the changelist and on the change form; a person nobody researched shows
      the empty marker; `job_hunting` False ("looked, not hunting") reads differently from NULL
      ("never looked");
  (b) the researched / never-researched and job-hunting filters select exactly the rows their label
      says, and the search finds a person by location, company or role;
  (c) LOST-UPDATE GUARD: a `soc person` write that lands after the form's instance was loaded and
      before the save survives the save, and the edited `status` is saved;
  (d) the add form is untouched: it offers none of the six and still creates a person with all six
      NULL (no `researched_at` of now());
  (e) the changelist costs the same statements at four people and at sixty.

⚠️ (c) is a WRITE BETWEEN LOAD AND SAVE, not between GET and POST. The change view reloads the row
when the POST arrives, so a `soc person` write between the operator opening the page and pressing
Save is not stale by the time `Model.save()` runs and would pass without any guard. The probe wraps
`PeopleAdmin.save_model` and runs the write immediately before delegating to it, i.e. after the
instance holds its loaded values and before the UPDATE: the window `update_fields` closes.

Mutant checks, each run by hand against this module (revert the mutation afterwards):

  * **`update_fields` dropped from `PeopleAdmin.save_model`** (`obj.save()`): (c) fails, `location`,
    `researched_at` and `job_hunting` read back the stale values; nothing else does;
  * **`job_hunting_state` collapsing NULL into No** (`'yes' if obj.job_hunting else 'no'`): the
    tri-state assertion in (a) fails (Cy reads `no`);
  * **the six put into `readonly_fields` on the add form too**: the frozen-key test's
    `readonly_on_add == []` fails, and this module's declaration example fails with it.

Two halves, the convention of the sibling modules: the declarations, read off the registry with no
database, and the rendered pages against a scratch database built from `schema.sql`
(`tests/_db.py`). With no reachable Postgres the second half skips honestly.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_person_research_test_{os.getpid()}'
OPERATOR = 'person-research-tests-operator'

RESEARCH = ('location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at')

ANNA = 'li:anna'  # researched, job hunting
BORIS = 'li:boris'  # researched, looked and not job hunting
CY = 'li:cy'  # never researched: every research column NULL
DEE = 'li:dee'  # researched (looked, found nothing): researched_at set, the rest NULL
NEW = 'li:new-person'

VOLUME = 56
VOLUME_PREFIX = 'zz-research-person-'

# `PeopleAdmin.list_display`, one cell per column after the action checkbox the admin renders first.
PEOPLE_COLUMNS = [
    'id', 'name', 'profile_link', 'network', 'reached_on', 'headline_preview', 'segment', 'status', 'turn', 'last_sent',
    'interaction_count', 'first_seen', 'researched_at', 'job_hunting_state', 'created_at',
    'addon_name',
]
ACTION_CHECKBOX = 1

# --- probes ----------------------------------------------------------------

# No database: what the admin and the model declare. The same request stub as
# `tests/test_admin_primary_key_frozen.py`, because `get_readonly_fields` and `get_form` read the user.
READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from django.db.models import NOT_PROVIDED
from social.models import People


class _User:
    is_active = is_staff = is_superuser = True

    def has_perm(self, *args, **kwargs):
        return True

    def has_perms(self, *args, **kwargs):
        return True


class _Request:
    user = _User()
    GET = {}
    META = {}


request = _Request()
model_admin = admin.site._registry[People]
unsaved = People()
research = ('location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at')

print(json.dumps({
    'model': {
        name: {
            'type': type(People._meta.get_field(name)).__name__,
            'null': People._meta.get_field(name).null,
            'editable': People._meta.get_field(name).editable,
            'has_default': (
                People._meta.get_field(name).has_default()
                or People._meta.get_field(name).db_default is not NOT_PROVIDED
            ),
        }
        for name in research
    },
    'list_display': list(model_admin.list_display),
    'search_fields': list(model_admin.search_fields),
    'readonly_on_add': list(model_admin.get_readonly_fields(request, None)),
    'readonly_on_change': list(model_admin.get_readonly_fields(request, unsaved)),
    'add_form_fields': list(model_admin.get_form(request)().fields),
    'change_form_fields': list(model_admin.get_form(request, unsaved)().fields),
    'job_hunting_ordering': getattr(model_admin.job_hunting_state, 'admin_order_field', None),
}))
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS, which the settings
# deliberately keep to the two loopback names.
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

OPERATOR = 'person-research-tests-operator'

ROW = re.compile(r'<tr[^>]*>(.*?)</tr>', re.S)
CELL = re.compile(r'<t[hd][^>]*>(.*?)</t[hd]>', re.S)
TAG = re.compile(r'<[^>]+>')
ALT = re.compile(r'<img[^>]*alt="([^"]*)"')
SECTION = re.compile(r'<details data-filter-title="([^"]*)"[^>]*>(.*?)</details>', re.S)
CHOICE = re.compile(r'<a[^>]*href="([^"]*)"[^>]*>(.*?)</a>', re.S)
ERRORLIST = re.compile(r'<ul class="errorlist[^"]*"[^>]*>(.*?)</ul>', re.S)


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def text_of(fragment):
    return entities.unescape(TAG.sub(' ', fragment)).strip()


def rows_of(body):
    # Cells only: a row's checkbox carries the model's __str__ in its aria-label.
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def sidebar_of(body):
    if '<nav id="changelist-filter"' not in body:
        return []
    nav = body.split('<nav id="changelist-filter"')[1].split('</nav>')[0]
    return [
        {'title': title, 'choices': [text_of(label) for _, label in CHOICE.findall(section)]}
        for title, section in SECTION.findall(nav)
    ]


def readonly_row(body, name):
    # The `<div class="readonly">` of the form row `field-<name>`, as text plus any icon's alt.
    start = re.search(r'class="form-row[^"]*field-' + name + r'"', body)
    if start is None:
        return None
    cell = re.search(r'<div class="readonly">(.*?)</div>', body[start.end():], re.S)
    if cell is None:
        return None
    return {'text': text_of(cell.group(1)), 'alt': ALT.findall(cell.group(1))}
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_people_changelist') + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filters': sidebar_of(body),
}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
names = json.loads(os.environ['PROBE_FIELDS'])
response = operator_client().get(reverse('admin:social_people_change', args=[os.environ['PROBE_ID']]))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'fields': {name: readonly_row(body, name) for name in names},
    'inputs': sorted(form_payload(body, 'people_form')),
}, ensure_ascii=False))
"""

RENDER_ADD_PAGE = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_people_add'))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'readonly_present': {
        name: readonly_row(body, name) is not None for name in json.loads(os.environ['PROBE_FIELDS'])
    },
    'inputs': sorted(form_payload(body, 'people_form')),
}))
"""

# Render the form, then submit what it rendered with `PROBE_OVERRIDES` over it. When
# `PROBE_CONCURRENT_SQL` is set it runs, as `soc person` would, immediately before
# `PeopleAdmin.save_model` runs: after the change view has loaded the instance and before the
# UPDATE, which is the only window in which the instance can be stale (see the module docstring).
SUBMIT = HTTP_PRELUDE + """
from django.db import connection
from social.admin import PeopleAdmin

concurrent = os.environ.get('PROBE_CONCURRENT_SQL')
if concurrent:
    original = PeopleAdmin.save_model

    def save_after_a_concurrent_write(self, request, obj, form, change):
        with connection.cursor() as cursor:
            cursor.execute(concurrent)
        return original(self, request, obj, form, change)

    PeopleAdmin.save_model = save_after_a_concurrent_write

client = operator_client()
url = reverse(os.environ['PROBE_ROUTE'], args=json.loads(os.environ.get('PROBE_ARGS', '[]')))
page = client.get(url)
payload = dict(form_payload(page.content.decode('utf-8'), 'people_form'))
payload.update(json.loads(os.environ['PROBE_OVERRIDES']))
payload['_save'] = 'Save'
response = client.post(url, payload)
errors = []
if response.status_code == 200:
    for block in ERRORLIST.findall(response.content.decode('utf-8')):
        errors.append(' '.join(TAG.sub(' ', block).split()))
print(json.dumps({'get_status': page.status_code, 'status': response.status_code, 'errors': errors}))
"""

QUERY_COUNT = HTTP_PRELUDE + """
from django.db import connection
from django.test.utils import CaptureQueriesContext

client = operator_client()
url = reverse('admin:social_people_changelist')
client.get(url)  # warm-up: the session and user lookups are the same at both volumes
with CaptureQueriesContext(connection) as captured:
    response = client.get(url)
print(json.dumps({
    'status': response.status_code,
    'queries': len(captured.captured_queries),
    'rows': len(rows_of(response.content.decode('utf-8'))),
}))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='%s',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
""" % OPERATOR

# --- scratch database lifecycle -------------------------------------------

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
        columns = {
            row['column_name']
            for row in database.sql(
                "select column_name from information_schema.columns where table_name = 'people'"
            )
        }
        assert set(RESEARCH) <= columns, 'schema.sql did not add the six research columns'
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _reseed():
    database.sql('delete from contact_points')
    database.sql('delete from people')
    database.sql(
        """insert into people (id, name, network, status, location, timezone, role, company,
                               job_hunting, researched_at)
           values (%s, 'Anna Petrova', 'linkedin', 'watching', 'Berlin, DE', 'Europe/Berlin',
                   'CTO', 'Acme', true, '2026-12-01T09:30:00Z')""",
        (ANNA,),
    )
    database.sql(
        """insert into people (id, name, network, status, location, role, company, job_hunting,
                               researched_at)
           values (%s, 'Boris Smirnov', 'linkedin', 'watching', 'Lisbon, PT', 'VP Sales',
                   'Globex', false, '2026-11-20T08:00:00Z')""",
        (BORIS,),
    )
    database.sql(
        "insert into people (id, name, network, status) values (%s, 'Cy Ivers', 'x', 'watching')",
        (CY,),
    )
    database.sql(
        """insert into people (id, name, network, status, researched_at)
           values (%s, 'Dee Row', 'linkedin', 'watching', '2026-12-02T10:00:00Z')""",
        (DEE,),
    )


def _person(person_id):
    rows = database.sql('select * from people where id = %s', (person_id,))
    return rows[0] if rows else None


# --- the declaration half --------------------------------------------------


class DeclarationTest(unittest.TestCase):
    """No database: how the model and the admin declare the six columns."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_six_columns_are_nullable_uneditable_and_have_no_default(self):
        types = {
            'location': 'TextField', 'timezone': 'TextField', 'role': 'TextField',
            'company': 'TextField', 'job_hunting': 'BooleanField',
            'researched_at': 'DateTimeField',
        }
        for name in RESEARCH:
            with self.subTest(column=name):
                model = self.declared['model'][name]
                self.assertEqual(model['type'], types[name])
                self.assertTrue(model['null'], 'NULL is the column\'s "not researched" state')
                self.assertFalse(model['editable'], 'no form may carry a research column')
                self.assertFalse(model['has_default'], 'a default would invent research')

    def test_no_form_offers_a_research_column(self):
        for form in ('add_form_fields', 'change_form_fields'):
            with self.subTest(form=form):
                self.assertEqual(set(RESEARCH) & set(self.declared[form]), set())

    def test_the_research_columns_are_readonly_on_the_change_form_only(self):
        self.assertEqual(
            self.declared['readonly_on_add'],
            [],
            'the add form lays out no readonly row (tests/test_admin_primary_key_frozen.py)',
        )
        change = self.declared['readonly_on_change']
        self.assertEqual(change[-1], 'history')
        self.assertEqual(sorted(set(change) & set(RESEARCH)), sorted(RESEARCH))

    def test_the_changelist_carries_the_research_cells_and_the_search_columns(self):
        self.assertEqual(self.declared['list_display'], PEOPLE_COLUMNS)
        self.assertEqual(self.declared['job_hunting_ordering'], 'job_hunting')
        for column in ('location', 'company', 'role'):
            self.assertIn(column, self.declared['search_fields'])


# --- the rendered half -----------------------------------------------------


class RenderedTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        _reseed()

    def probe(self, script, **env):
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def changelist(self, query=''):
        out = self.probe(RENDER_CHANGELIST, PROBE_QUERY=query)
        self.assertEqual(out['status'], 200, f'the changelist must render for {query!r}')
        return out

    def cells(self, out, column):
        """{person id: that column's cell} for every row of a rendered changelist."""
        index = ACTION_CHECKBOX + PEOPLE_COLUMNS.index(column)
        for row in out['rows']:
            self.assertEqual(len(row), ACTION_CHECKBOX + len(PEOPLE_COLUMNS), row)
        return {row[ACTION_CHECKBOX]: row[index] for row in out['rows']}

    def ids(self, query):
        return sorted(self.cells(self.changelist(query), 'id'))


class ValuesRenderTest(RenderedTestCase):
    """(a) The values are visible, and NULL is not No."""

    def test_the_changelist_shows_researched_at_and_a_three_state_job_hunting_cell(self):
        out = self.changelist()
        hunting = self.cells(out, 'job_hunting_state')
        self.assertEqual(hunting[ANNA], 'yes')
        self.assertEqual(hunting[BORIS], 'no')
        self.assertEqual(hunting[CY], '-', 'never looked reads as the empty marker')
        self.assertEqual(hunting[DEE], '-', 'researched, job_hunting still NULL: not No either')
        self.assertNotEqual(hunting[BORIS], hunting[CY], 'False and NULL must read differently')

        researched = self.cells(out, 'researched_at')
        self.assertIn('2026', researched[ANNA])
        self.assertIn('2026', researched[DEE])
        self.assertEqual(researched[CY], '-', 'never researched: the empty marker, not now()')

    def test_the_change_form_shows_the_six_readonly_with_the_empty_marker_for_none(self):
        fields = json.dumps(RESEARCH)
        anna = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=ANNA, PROBE_FIELDS=fields)
        self.assertEqual(anna['status'], 200)
        self.assertEqual(anna['fields']['location']['text'], 'Berlin, DE')
        self.assertEqual(anna['fields']['timezone']['text'], 'Europe/Berlin')
        self.assertEqual(anna['fields']['role']['text'], 'CTO')
        self.assertEqual(anna['fields']['company']['text'], 'Acme')
        self.assertIn('2026', anna['fields']['researched_at']['text'])
        self.assertEqual(anna['fields']['job_hunting']['alt'], ['True'])
        self.assertEqual(set(RESEARCH) & set(anna['inputs']), set(), 'view-only: no input')

        boris = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=BORIS, PROBE_FIELDS=fields)
        cy = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=CY, PROBE_FIELDS=fields)
        self.assertEqual(boris['fields']['job_hunting']['alt'], ['False'])
        self.assertEqual(cy['fields']['job_hunting']['alt'], ['None'])
        for name in ('location', 'timezone', 'role', 'company', 'researched_at'):
            with self.subTest(column=name):
                self.assertEqual(cy['fields'][name]['text'], '-')


class FilterAndSearchTest(RenderedTestCase):
    """(b) The filters select what their labels say; the search reaches the research columns."""

    def test_the_sidebar_offers_the_two_research_filters(self):
        sections = {s['title']: s['choices'] for s in self.changelist()['filters']}
        self.assertEqual(sections['researched'], ['All', 'researched', 'never researched'])
        self.assertEqual(
            sections['job hunting'], ['All', 'job hunting', 'not job hunting', 'not looked']
        )

    def test_researched_selects_on_researched_at_being_set(self):
        self.assertEqual(self.ids('?researched=yes'), sorted([ANNA, BORIS, DEE]))
        self.assertEqual(self.ids('?researched=never'), [CY])

    def test_job_hunting_keeps_never_looked_apart_from_not_hunting(self):
        self.assertEqual(self.ids('?hunting=yes'), [ANNA])
        self.assertEqual(self.ids('?hunting=no'), [BORIS])
        self.assertEqual(self.ids('?hunting=unknown'), sorted([CY, DEE]))

    def test_an_unknown_filter_value_narrows_nothing(self):
        everyone = sorted([ANNA, BORIS, CY, DEE])
        for query in ('?researched=nonsense', '?researched=', '?hunting=nonsense', '?hunting='):
            with self.subTest(query=query):
                self.assertEqual(self.ids(query), everyone)

    def test_search_finds_a_person_by_location_company_or_role(self):
        self.assertEqual(self.ids('?q=lisbon'), [BORIS])
        self.assertEqual(self.ids('?q=acme'), [ANNA])
        self.assertEqual(self.ids('?q=VP+Sales'), [BORIS])
        self.assertEqual(self.ids('?q=nowhere-at-all'), [])


class LostUpdateGuardTest(RenderedTestCase):
    """(c) A person-form save does not rewrite columns `soc person` owns."""

    def submit(self, overrides, concurrent_sql=None, route='admin:social_people_change', args=()):
        env = {
            'PROBE_ROUTE': route,
            'PROBE_ARGS': json.dumps(list(args)),
            'PROBE_OVERRIDES': json.dumps(overrides),
        }
        if concurrent_sql:
            env['PROBE_CONCURRENT_SQL'] = concurrent_sql
        out = self.probe(SUBMIT, **env)
        self.assertEqual(out['get_status'], 200, f'{route} must render')
        return out

    def test_a_concurrent_research_write_survives_a_form_save_and_the_edit_is_saved(self):
        # Cy was never researched when the form loaded him; `soc person` then writes research.
        out = self.submit(
            {'status': 'contacted'},
            concurrent_sql=(
                "update people set location = 'Lisbon, PT', researched_at = '2026-12-05T12:00:00Z',"
                " job_hunting = true where id = '%s'" % CY
            ),
            args=[CY],
        )
        self.assertEqual(out['status'], 302, out['errors'])
        cy = _person(CY)
        self.assertEqual(cy['status'], 'contacted', 'the edit the form carries is saved')
        self.assertEqual(cy['location'], 'Lisbon, PT', 'the concurrent write was overwritten')
        self.assertIsNotNone(cy['researched_at'], 'the concurrent write was overwritten')
        self.assertIs(cy['job_hunting'], True, 'the concurrent write was overwritten')

    def test_an_unedited_save_leaves_every_research_value_as_it_was(self):
        before = _person(ANNA)
        out = self.submit({}, args=[ANNA])
        self.assertEqual(out['status'], 302, out['errors'])
        after = _person(ANNA)
        for name in RESEARCH:
            with self.subTest(column=name):
                self.assertEqual(after[name], before[name])


class AddFormTest(RenderedTestCase):
    """(d) The add form is untouched."""

    def test_the_add_form_shows_no_research_row_and_no_research_input(self):
        out = self.probe(RENDER_ADD_PAGE, PROBE_FIELDS=json.dumps(RESEARCH))
        self.assertEqual(out['status'], 200)
        self.assertEqual([n for n, shown in out['readonly_present'].items() if shown], [])
        self.assertEqual(set(RESEARCH) & set(out['inputs']), set())

    def test_a_person_added_through_the_form_is_born_with_all_six_null(self):
        out = self.probe(
            SUBMIT,
            PROBE_ROUTE='admin:social_people_add',
            PROBE_OVERRIDES=json.dumps(
                {'id': NEW, 'name': 'New', 'network': 'x', 'status': 'watching'}
            ),
        )
        self.assertEqual(out['status'], 302, out['errors'])
        person = _person(NEW)
        self.assertIsNotNone(person, 'the add path must still create the person')
        for name in RESEARCH:
            with self.subTest(column=name):
                self.assertIsNone(person[name], 'researched_at is never filled with now()')


class QueryCountTest(RenderedTestCase):
    """(e) The research cells ride the main query."""

    def test_the_changelist_costs_the_same_queries_at_four_people_and_at_sixty(self):
        before = self.probe(QUERY_COUNT)
        self.assertEqual(before['status'], 200)
        self.assertEqual(before['rows'], 4)
        # Every volume row carries all six, so a per-row read of any of them would be unmissable.
        database.sql(
            """insert into people (id, name, network, location, timezone, role, company,
                                   job_hunting, researched_at)
               select %s || g, 'Volume ' || g, 'linkedin', 'City ' || g, 'Europe/Berlin', 'CTO',
                      'Co ' || g, g %% 2 = 0, '2026-12-01T09:30:00Z'
               from generate_series(1, %s) g""",
            (VOLUME_PREFIX, VOLUME),
        )
        after = self.probe(QUERY_COUNT)
        self.assertEqual(after['rows'], 4 + VOLUME)
        self.assertEqual(
            after['queries'], before['queries'], f'{before["queries"]} -> {after["queries"]}'
        )


if __name__ == '__main__':
    unittest.main()
