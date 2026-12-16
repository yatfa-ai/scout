"""The `invited` lead stage and `leads.stage_at`, through the Django admin.

`leads.stage_at` ("since when the lead has been at its current stage") is set by a
database trigger, not by any writer: the admin saves every column its model maps
(`Leads` maps it read-only, `editable=False`, and the trigger discards any written value, so
mapping it is safe), so a rule living in the app would either
move the date on every unrelated save or never move it. These examples pin what that
means at the operator's surface, each as a row read back from the database:

  1. saving a lead with its stage unchanged leaves `stage_at` where it was, whatever else
     the form changed;
  2. saving it with a new stage moves `stage_at`;
  3. `invited` is a stage the admin form accepts and a stored `invited` row renders as
     itself on the changelist and the change page;
  4. the changelist's 'in stage' column shows the stored date and the whole days since it, on
     the database clock, and the change page shows the date read-only.

Scratch database built from `schema.sql` by `tests/_db.py`; with no reachable Postgres the
examples skip honestly, like the sibling modules.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_lead_stage_at_test_{os.getpid()}'

OPERATOR = 'lead-stage-at-tests-operator'
ANNA = 'li:stage-anna'
LONG_AGO = '2020-01-02 03:04:05+00'

PRELUDE = """
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username='lead-stage-at-tests-operator'))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='lead-stage-at-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

ADMIN_POST = PRELUDE + """
lead_id = int(os.environ['PROBE_LEAD'])
response = client.post(
    reverse('admin:social_leads_change', args=[lead_id]), json.loads(os.environ['PROBE_PAYLOAD'])
)
print(json.dumps({'status': response.status_code, 'body_has_errors': 'errornote' in response.content.decode()}))
"""

ADMIN_GET = PRELUDE + """
lead_id = int(os.environ['PROBE_LEAD'])
change = client.get(reverse('admin:social_leads_change', args=[lead_id])).content.decode()
changelist = client.get(reverse('admin:social_leads_changelist')).content.decode()
print(json.dumps({'change': change, 'changelist': changelist}))
"""

database = None
lead_id = None


def setUpModule():
    global database, lead_id
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (ANNA, 'Anna Petrova', 'linkedin'),
        )
        lead_id = database.sql(
            "insert into leads (person, stage, pain) values (%s, 'commented', 'slow approvals') returning id",
            (ANNA,),
        )[0]['id']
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


def _plant_stage_at(stage, stage_at):
    """Put a lead at `stage` with a known `stage_at`: the trigger is off for the write."""
    database.sql('alter table leads disable trigger leads_stage_at')
    database.sql(
        'update leads set stage = %s, stage_at = %s where id = %s', (stage, stage_at, lead_id)
    )
    database.sql('alter table leads enable trigger leads_stage_at')


def _lead():
    return database.sql(
        'select stage, stage_at, pain, next_step, updated_at from leads where id = %s', (lead_id,)
    )[0]


class LeadStageAtThroughTheAdminTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        _plant_stage_at('commented', LONG_AGO)

    def save(self, **overrides):
        payload = {
            'person': ANNA,
            'stage': _lead()['stage'],
            'source_url': '',
            'pain': 'slow approvals',
            'next_step': '',
            '_save': 'Save',
        }
        payload.update(overrides)
        result = run_probe(
            ADMIN_POST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_LEAD=str(lead_id),
            PROBE_PAYLOAD=json.dumps(payload),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        outcome = json.loads(result.stdout)
        self.assertEqual(outcome['status'], 302, 'the admin save must go through')

    def test_saving_a_lead_with_an_unchanged_stage_leaves_stage_at(self):
        before = _lead()
        self.save(next_step='call on Thursday', pain='slower approvals')
        after = _lead()
        self.assertEqual(after['next_step'], 'call on Thursday', 'the save must land')
        self.assertGreater(after['updated_at'], before['updated_at'], 'a full-row save did happen')
        self.assertEqual(after['stage'], 'commented')
        self.assertEqual(
            after['stage_at'], before['stage_at'],
            'the admin writes the stage back on every save; that must not read as a stage change',
        )

    def test_saving_a_lead_with_a_new_stage_moves_stage_at(self):
        before = _lead()
        self.save(stage='invited')
        after = _lead()
        self.assertEqual(after['stage'], 'invited', 'the admin form must accept the invited stage')
        self.assertGreater(after['stage_at'], before['stage_at'], 'a stage change moves stage_at')
        self.assertGreater(after['stage_at'].year, 2024)

    def test_the_admin_form_accepts_the_deferred_stage_and_moving_a_deferred_lead_on_clears_its_date(self):
        # `deferred_until` is mapped read-only, so the form can only move the stage and writes
        # the loaded date back; the trigger owns the date. Plant a deferred lead WITH a date, then
        # save it onward through the admin: without the trigger's clearing that save is a CHECK
        # violation, and without 'deferred' in LEAD_STAGE_CHOICES the first save is "Select a
        # valid choice".
        self.save(stage='deferred')
        self.assertEqual(_lead()['stage'], 'deferred', 'the admin form must accept the deferred stage')
        database.sql("update leads set deferred_until = '2027-03-01' where id = %s", (lead_id,))
        self.save(stage='talking')
        self.assertEqual(_lead()['stage'], 'talking')
        self.assertIsNone(
            database.sql('select deferred_until from leads where id = %s', (lead_id,))[0]['deferred_until'],
            'moving the lead on through the admin must clear the due-back date',
        )

    def test_an_invited_row_renders_as_itself(self):
        _plant_stage_at('invited', LONG_AGO)
        result = run_probe(
            ADMIN_GET, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, PROBE_LEAD=str(lead_id)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = json.loads(result.stdout)
        self.assertIn('<option value="invited" selected>invited</option>', pages['change'])
        self.assertIn('invited', pages['changelist'])
        self.assertIn('li:stage-anna', pages['changelist'])

    def test_the_changelist_shows_the_planted_date_and_whole_days_in_stage(self):
        _plant_stage_at('commented', LONG_AGO)
        expected_days = database.sql(
            'select floor(extract(epoch from now() - stage_at) / 86400)::int as d from leads '
            'where id = %s',
            (lead_id,),
        )[0]['d']
        result = run_probe(
            ADMIN_GET, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, PROBE_LEAD=str(lead_id)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        pages = json.loads(result.stdout)
        self.assertGreater(expected_days, 2000, 'the planted date is years ago')
        self.assertIn(f'2020-01-02, {expected_days} d', pages['changelist'])
        self.assertIn('2020', pages['change'])
        self.assertNotIn('name="stage_at"', pages['change'], 'the date is read-only, not a form field')

    def test_a_lead_23_hours_in_stage_is_zero_days(self):
        database.sql('alter table leads disable trigger leads_stage_at')
        database.sql("update leads set stage_at = now() - interval '23 hours' where id = %s", (lead_id,))
        database.sql('alter table leads enable trigger leads_stage_at')
        result = run_probe(
            ADMIN_GET, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, PROBE_LEAD=str(lead_id)
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(', 0 d', json.loads(result.stdout)['changelist'])


if __name__ == '__main__':
    unittest.main()
