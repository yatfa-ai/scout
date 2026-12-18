"""`people.addon` is modelled, read in the People admin, and a person-form save cannot rewrite it.

`soc person --addon <name>` (`bin/soc.mjs`) stores which add-on filed a person in `people.addon`
(`schema.sql`). The Django admin modelled none of it, so the operator could not see who filed a
person, nor narrow the People changelist to one add-on's people. `social.models.People.addon` now
models it (`editable=False`, nullable, `PROTECT`, as `Posts.addon`) and `social.admin.PeopleAdmin`
ends its changelist with an add-on column and an add-on filter.

Modelling the column also opens the trap `tests/test_admin_person_research.py` documents for the
research columns: `Model.save()` UPDATEs every concrete column from the instance the form loaded, so
a `soc person --addon x` that lands while an operator has a person page open would be overwritten
with the stale value. `addon` therefore joins `social.admin.PERSON_RESEARCH_FIELDS`, which is both
the read-only layout on the change page and the exclusion from `PeopleAdmin.save_model`'s
`update_fields`.

Four claims, each the behaviour rather than a configuration tuple:

  1. the declaration (no database): `People.addon` is the schema column, targets `Addons`, is
     `PROTECT`ed, nullable and in no form; the changelist ends with `addon_name` and filters on
     `addon`; the change page lays it out read-only before the history, the add form does not;
  2. the changelist cell is the add-on's name, the empty marker for a person filed with none, and
     `?addon__name__exact=<name>` narrows to that add-on's people and excludes the rest;
  3. the change page shows the add-on read-only, with no input for it;
  4. LOST-UPDATE GUARD: an add-on written behind an open form (as `soc person --addon` would) is
     still stored after the form is submitted, and the edit the form carries is saved.

Mutation checks, measured when this module was written: dropping `'addon'` from
`PERSON_RESEARCH_FIELDS` fails claims 1 and 4; dropping the `addon_name` column fails claims 1 and 2;
dropping `'addon'` from `PeopleAdmin.list_filter` fails claims 1 and 2 (the sidebar example).

With no reachable Postgres the rendered half skips honestly and the suite stays green.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_person_addon_test_{os.getpid()}'

OPERATOR = 'person-addon-tests-operator'

ADDON = 'importer-a'
OTHER_ADDON = 'importer-b'

ANNA = 'li:anna'  # filed by ADDON
BORIS = 'li:boris'  # filed with no --addon

# `PeopleAdmin.list_display`, one cell per column (the admin offers an action, so a checkbox
# cell comes first).
ACTION_CHECKBOX = 1
ADDON_CELL = ACTION_CHECKBOX + 15  # the sixteenth column: 'addon_name', last

READ_DECLARATIONS = """
import json
import django
django.setup()
from django.contrib import admin
from social.admin import PERSON_RESEARCH_FIELDS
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
addon = People._meta.get_field('addon')
unsaved = People()
print(json.dumps({
    'addon_column': addon.db_column,
    'addon_target': addon.related_model.__name__,
    'addon_on_delete': addon.remote_field.on_delete.__name__,
    'addon_null': addon.null,
    'addon_editable': addon.editable,
    'list_display': list(model_admin.list_display),
    'list_filter': [e if isinstance(e, str) else e.__name__ for e in model_admin.list_filter],
    'protected': list(PERSON_RESEARCH_FIELDS),
    'readonly_on_add': list(model_admin.get_readonly_fields(request, None)),
    'readonly_on_change': list(model_admin.get_readonly_fields(request, unsaved)),
    'add_form_fields': list(model_admin.get_form(request)().fields),
    'change_form_fields': list(model_admin.get_form(request, unsaved)().fields),
}))
"""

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

OPERATOR = 'person-addon-tests-operator'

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
    if '<tbody>' not in body:
        return []
    table = body.split('<tbody>')[1].split('</tbody>')[0]
    return [[text_of(cell) for cell in CELL.findall(row)] for row in ROW.findall(table)]


def readonly_row(body, name):
    start = re.search(r'class="form-row[^"]*field-' + name + r'"', body)
    if start is None:
        return None
    cell = re.search(r'<div class="readonly">(.*?)</div>', body[start.end():], re.S)
    return None if cell is None else text_of(cell.group(1))
"""

RENDER_CHANGELIST = HTTP_PRELUDE + """
response = operator_client().get(
    reverse('admin:social_people_changelist') + os.environ.get('PROBE_QUERY', '')
)
body = response.content.decode('utf-8')
nav = body.split('<nav id="changelist-filter"')[1].split('</nav>')[0] if '<nav id="changelist-filter"' in body else ''
print(json.dumps({
    'status': response.status_code,
    'rows': rows_of(body),
    'filter_titles': re.findall(r'<details data-filter-title="([^"]*)"', nav),
}, ensure_ascii=False))
"""

RENDER_CHANGE_PAGE = HTTP_PRELUDE + """
response = operator_client().get(reverse('admin:social_people_change', args=[os.environ['PROBE_ID']]))
body = response.content.decode('utf-8')
print(json.dumps({
    'status': response.status_code,
    'addon': readonly_row(body, 'addon'),
    'inputs': sorted(form_payload(body, 'people_form')),
}, ensure_ascii=False))
"""

# Render the person's change form, run `PROBE_CONCURRENT_SQL` (what `soc person --addon` would do)
# immediately before `PeopleAdmin.save_model` -- after the view loaded the instance, before the
# UPDATE, the only window in which the instance is stale -- then submit what the form rendered.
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
url = reverse('admin:social_people_change', args=[os.environ['PROBE_ID']])
page = client.get(url)
payload = dict(form_payload(page.content.decode('utf-8'), 'people_form'))
payload.update(json.loads(os.environ['PROBE_OVERRIDES']))
payload['_save'] = 'Save'
response = client.post(url, payload)
print(json.dumps({'get_status': page.status_code, 'status': response.status_code}))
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
        for name in (ADDON, OTHER_ADDON):
            database.sql("insert into addons (name, note) values (%s, 'files people')", (name,))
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
        "insert into people (id, name, network, addon) values (%s, 'Anna Petrova', 'linkedin', %s)",
        (ANNA, ADDON),
    )
    database.sql(
        "insert into people (id, name, network) values (%s, 'Boris Smirnov', 'x')", (BORIS,)
    )


def _person(person_id):
    return database.sql('select * from people where id = %s', (person_id,))[0]


class DeclarationTest(unittest.TestCase):
    """Claim 1, no database."""

    def setUp(self):
        result = run_probe(
            READ_DECLARATIONS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.declared = json.loads(result.stdout)

    def test_the_addon_key_is_the_schema_column_nullable_protected_and_not_a_form_field(self):
        self.assertEqual(self.declared['addon_column'], 'addon')
        self.assertEqual(self.declared['addon_target'], 'Addons')
        self.assertEqual(self.declared['addon_on_delete'], 'PROTECT')
        self.assertTrue(self.declared['addon_null'], 'a person filed without --addon names none')
        self.assertFalse(self.declared['addon_editable'], 'a record, not a field to type')

    def test_the_changelist_ends_with_the_addon_column_and_filters_on_addon(self):
        self.assertEqual(self.declared['list_display'][-1], 'addon_name')
        self.assertEqual(self.declared['list_filter'][-1], 'addon')

    def test_the_addon_is_in_the_set_the_form_update_must_never_write(self):
        self.assertIn('addon', self.declared['protected'])

    def test_the_change_page_lays_it_out_read_only_before_the_history_and_no_form_offers_it(self):
        change = self.declared['readonly_on_change']
        self.assertIn('addon', change)
        self.assertEqual(change[-1], 'history')
        self.assertNotIn('addon', self.declared['readonly_on_add'])
        for form in ('add_form_fields', 'change_form_fields'):
            self.assertNotIn('addon', self.declared[form])


class RenderedTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        _reseed()

    def probe(self, script, **env):
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **env)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def addon_cells(self, query=''):
        """{person id: add-on cell} for every row of the rendered changelist."""
        out = self.probe(RENDER_CHANGELIST, PROBE_QUERY=query)
        self.assertEqual(out['status'], 200)
        self.last_filter_titles = out['filter_titles']
        for row in out['rows']:
            self.assertEqual(len(row), ADDON_CELL + 1, row)
        return {row[ACTION_CHECKBOX]: row[ADDON_CELL] for row in out['rows']}


class ChangelistTest(RenderedTestCase):
    """Claim 2."""

    def test_the_cell_names_the_addon_and_a_person_filed_with_none_shows_the_empty_marker(self):
        self.assertEqual(self.addon_cells(), {ANNA: ADDON, BORIS: '-'})

    def test_the_sidebar_offers_an_add_on_filter(self):
        self.addon_cells()
        self.assertIn('add-on', self.last_filter_titles)

    def test_the_addon_filter_keeps_only_that_addons_people(self):
        self.assertEqual(self.addon_cells(f'?addon__name__exact={ADDON}'), {ANNA: ADDON})

    def test_the_filter_for_an_addon_that_filed_nobody_is_empty(self):
        self.assertEqual(self.addon_cells(f'?addon__name__exact={OTHER_ADDON}'), {})


class ChangePageTest(RenderedTestCase):
    """Claim 3."""

    def test_the_change_page_shows_the_addon_read_only_and_offers_no_input_for_it(self):
        anna = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=ANNA)
        boris = self.probe(RENDER_CHANGE_PAGE, PROBE_ID=BORIS)
        self.assertEqual((anna['status'], boris['status']), (200, 200))
        # The read-only row renders the related row's own label, `Addons.__str__`.
        self.assertEqual(anna['addon'], f'{ADDON} [active]')
        self.assertEqual(boris['addon'], '-')
        self.assertNotIn('addon', anna['inputs'])


class LostUpdateGuardTest(RenderedTestCase):
    """Claim 4."""

    def submit(self, person, overrides, concurrent_sql=None):
        env = {'PROBE_ID': person, 'PROBE_OVERRIDES': json.dumps(overrides)}
        if concurrent_sql:
            env['PROBE_CONCURRENT_SQL'] = concurrent_sql
        out = self.probe(SUBMIT, **env)
        self.assertEqual((out['get_status'], out['status']), (200, 302))

    def test_an_addon_written_behind_an_open_form_survives_the_save_and_the_edit_is_saved(self):
        # Boris had no add-on when the form loaded him; `soc person --addon` then attributes him.
        self.submit(
            BORIS,
            {'status': 'contacted'},
            concurrent_sql="update people set addon = '%s' where id = '%s'" % (OTHER_ADDON, BORIS),
        )
        boris = _person(BORIS)
        self.assertEqual(boris['status'], 'contacted', 'the edit the form carries is saved')
        self.assertEqual(boris['addon'], OTHER_ADDON, 'the concurrent attribution was overwritten')

    def test_a_re_attribution_behind_an_open_form_is_not_reverted_to_the_loaded_addon(self):
        self.submit(
            ANNA,
            {},
            concurrent_sql="update people set addon = '%s' where id = '%s'" % (OTHER_ADDON, ANNA),
        )
        self.assertEqual(_person(ANNA)['addon'], OTHER_ADDON)

    def test_an_unedited_save_leaves_the_addon_as_it_was(self):
        self.submit(ANNA, {})
        self.assertEqual(_person(ANNA)['addon'], ADDON)
        self.assertIsNone(_person(BORIS)['addon'])


if __name__ == '__main__':
    unittest.main()
