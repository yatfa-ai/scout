"""`leads.deferred_until` in the Django Leads pane: a read-only 'due back' column and filter.

The date is written by `lead.mjs stage --until` and cleared by the `leads_stage_at`
trigger; the admin only shows it. Each example below is read back from a real admin page
on a scratch database built from `schema.sql`:

  1. the changelist's 'due back' column shows the date and whole days relative to the
     DATABASE's current date: `in N d`, `N d overdue`, `today`, empty with no date;
  2. the change page shows the date read-only, with no `name="deferred_until"` input;
  3. each `?due_back=` bucket selects exactly the planted rows, and a deferred lead with no
     date appears only under 'no date';
  4. an admin save with an unchanged stage keeps the date, and moving the stage on clears it.

With no reachable Postgres the examples skip honestly, like the sibling modules.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_lead_due_back_test_{os.getpid()}'

PEOPLE = {
    'overdue': 'li:db-overdue',
    'today': 'li:db-today',
    'soon': 'li:db-soon',
    'edge30': 'li:db-edge30',
    'later': 'li:db-later',
    'nodate': 'li:db-nodate',
    'talking': 'li:db-talking',
}
# Offsets from the DATABASE's current date, in days.
OFFSETS = {'overdue': -15, 'today': 0, 'soon': 5, 'edge30': 30, 'later': 74}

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
client.force_login(User.objects.get(username='lead-due-back-tests-operator'))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='lead-due-back-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

ADMIN_POST = PRELUDE + """
lead_id = int(os.environ['PROBE_LEAD'])
response = client.post(
    reverse('admin:social_leads_change', args=[lead_id]), json.loads(os.environ['PROBE_PAYLOAD'])
)
print(json.dumps({'status': response.status_code}))
"""

ADMIN_GET = PRELUDE + """
lead_id = int(os.environ['PROBE_LEAD'])
query = os.environ.get('PROBE_QUERY', '')
change = client.get(reverse('admin:social_leads_change', args=[lead_id])).content.decode()
response = client.get(reverse('admin:social_leads_changelist') + query)
print(json.dumps({'change': change, 'changelist': response.content.decode(), 'status': response.status_code}))
"""

database = None
lead_ids = {}


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        for key, person in PEOPLE.items():
            database.sql(
                'insert into people (id, name, network) values (%s, %s, %s)',
                (person, f'Person {key}', 'linkedin'),
            )
            stage = 'deferred' if key != 'talking' else 'talking'
            lead_ids[key] = database.sql(
                'insert into leads (person, stage) values (%s, %s) returning id', (person, stage)
            )[0]['id']
        for key, offset in OFFSETS.items():
            database.sql(
                'update leads set deferred_until = current_date + %s where id = %s',
                (offset, lead_ids[key]),
            )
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


def _date(key):
    return database.sql(
        'select deferred_until as d from leads where id = %s', (lead_ids[key],)
    )[0]['d']


def _pages(key='today', query=''):
    result = run_probe(
        ADMIN_GET,
        DATABASE_URL=database.url,
        SECRET_KEY=DUMMY_SECRET,
        PROBE_LEAD=str(lead_ids[key]),
        PROBE_QUERY=query,
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


def _listed(changelist):
    """The person ids on a changelist page, as the keys of PEOPLE."""
    return {key for key, person in PEOPLE.items() if person in changelist}


class DueBackColumnTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def test_the_column_shows_the_date_and_days_relative_to_the_database_date(self):
        changelist = _pages()['changelist']
        self.assertIn(f'{_date("later")}, in 74 d', changelist)
        self.assertIn(f'{_date("overdue")}, 15 d overdue', changelist)
        self.assertIn(f'{_date("soon")}, in 5 d', changelist)

    def test_a_date_planted_as_today_reads_today(self):
        today = database.sql('select current_date as d')[0]['d']
        self.assertEqual(_date('today'), today)
        self.assertIn(f'{today.isoformat()}, today', _pages()['changelist'])

    def test_a_lead_without_a_date_shows_no_relative_days(self):
        changelist = _pages('nodate', '?due_back=nodate')['changelist']
        self.assertIn('li:db-nodate', changelist)
        self.assertNotRegex(changelist, r'\d+ d overdue')
        self.assertNotRegex(changelist, r'\d{4}-\d\d-\d\d, (in \d+ d|today|\d+ d overdue)')

    def test_the_column_header_sorts_by_the_stored_date(self):
        # Column 7 of the changelist is 'due back' (the action checkbox is column 0).
        order = ['overdue', 'today', 'soon', 'edge30', 'later']
        for sort, expected in (('7', order), ('-7', order[::-1])):
            pages = _pages(query=f'?o={sort}&stage__exact=deferred')
            self.assertEqual(pages['status'], 200)
            positions = {k: pages['changelist'].index(PEOPLE[k]) for k in order}
            self.assertEqual(sorted(order, key=positions.get), expected)


class DueBackChangePageTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def test_the_change_page_shows_the_date_read_only(self):
        change = _pages('later')['change']
        due = re.search(r'field-deferred_until.*?class="readonly">([^<]*)<', change, re.S)
        self.assertIsNotNone(due, 'the due-back date renders as a read-only row')
        self.assertIn(str(_date('later').year), due.group(1))
        self.assertIn(str(_date('later').day), due.group(1))
        self.assertNotIn('name="deferred_until"', change, 'the date is read-only, not a form field')


class DueBackFilterTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def selected(self, bucket):
        pages = _pages(query=f'?due_back={bucket}')
        self.assertEqual(pages['status'], 200)
        return _listed(pages['changelist'])

    def test_due_selects_today_and_overdue_only(self):
        self.assertEqual(self.selected('due'), {'overdue', 'today'})

    def test_soon_selects_one_to_thirty_days_ahead(self):
        self.assertEqual(self.selected('soon'), {'soon', 'edge30'})

    def test_later_selects_beyond_thirty_days(self):
        self.assertEqual(self.selected('later'), {'later'})

    def test_a_deferred_lead_with_no_date_appears_only_under_no_date(self):
        self.assertEqual(self.selected('nodate'), {'nodate'})
        for bucket in ('due', 'soon', 'later'):
            self.assertNotIn('nodate', self.selected(bucket))

    def test_an_unknown_value_narrows_nothing(self):
        self.assertEqual(self.selected('bogus'), set(PEOPLE))


class DueBackThroughTheAdminSaveTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        database.sql("update leads set stage = 'deferred' where id = %s", (lead_ids['soon'],))
        database.sql(
            "update leads set deferred_until = current_date + 5 where id = %s", (lead_ids['soon'],)
        )

    def save(self, **overrides):
        payload = {
            'person': PEOPLE['soon'],
            'stage': 'deferred',
            'source_url': '',
            'pain': '',
            'next_step': '',
            '_save': 'Save',
        }
        payload.update(overrides)
        result = run_probe(
            ADMIN_POST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_LEAD=str(lead_ids['soon']),
            PROBE_PAYLOAD=json.dumps(payload),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout)['status'], 302, 'the admin save must go through')

    def test_saving_with_an_unchanged_stage_keeps_the_date(self):
        before = _date('soon')
        self.save(next_step='ping in a week')
        self.assertEqual(_date('soon'), before)

    def test_a_submitted_date_is_ignored(self):
        before = _date('soon')
        self.save(deferred_until='2030-01-01')
        self.assertEqual(_date('soon'), before, 'the date has no form field to write through')

    def test_moving_the_stage_on_clears_the_date(self):
        self.save(stage='talking')
        self.assertIsNone(_date('soon'))


if __name__ == '__main__':
    unittest.main()
