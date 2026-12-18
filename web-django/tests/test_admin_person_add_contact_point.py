"""A person added on the admin's People add form is filed with their network contact point.

`soc person` (its CTE), `bin/import.mjs` and the `schema.sql` backfill file one contact point
for a person on their own network: channel is `people.network`, address the trimmed `profile`,
else the person's `id`. The add form was the one write path that did not, so a person added
there had no contact point until the next `soc migrate`. `PeopleAdmin.save_model` now files it on
the add path, through `bulk_create(ignore_conflicts=True)` (ON CONFLICT DO NOTHING), because the
unique index on (channel, lower(address)) is an expression index the model does not declare.

Claims, each asserted against the rows the database holds after a real form submission:

  1. an add WITH a profile files address = the trimmed profile on the network channel;
  2. an add WITHOUT a profile files address = the person's id;
  3. a second person with the same profile adds successfully (302) and files nothing: the
     later one keeps only `people.network`, and the first person's row is untouched;
  4. a change-form save files nothing and leaves existing contact points as they were;
  5. the person page's history "Contact points" table shows the new row.

Every write example GETs the form and submits what it rendered (`tests/_formfields.py`). With
no reachable Postgres the module skips honestly, like its siblings.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_add_contact_point_test_{os.getpid()}'
OPERATOR = 'add-contact-point-tests-operator'
ANNA = 'li:anna'
NEW = 'li:new-person'
SECOND = 'li:second-person'
PROFILE = 'https://www.linkedin.com/in/new-person-4417'
ANNA_EMAIL = 'anna.petrova@example.test'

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

TAG = re.compile(r'<[^>]+>')
TABLE = re.compile(r'<table class="scout-history-table">(.*?)</table>', re.S)
CAPTION = re.compile(r'<caption>(.*?)</caption>', re.S)
TR = re.compile(r'<tr>(.*?)</tr>', re.S)
TD = re.compile(r'<td[^>]*>(.*?)</td>', re.S)


def contact_point_rows(body):
    for match in TABLE.finditer(body):
        markup = match.group(1)
        caption = CAPTION.search(markup)
        if caption and entities.unescape(TAG.sub('', caption.group(1))).strip() == 'Contact points':
            return [
                [entities.unescape(TAG.sub('', cell)).strip() for cell in TD.findall(row)]
                for row in TR.findall(markup.split('</thead>')[1])
            ]
    return None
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

# Render a form, put `overrides` back over what it rendered, submit; after a redirect, read the
# person's change page and report its history "Contact points" table. `PROBE_ROUTE` is the add
# or change route, `PROBE_ARGS` the change route's key, `PROBE_PERSON` the person to read after.
RENDER_AND_POST = HTTP_PRELUDE + """
client = Client()
client.force_login(User.objects.get(username='%s'))
url = reverse(os.environ['PROBE_ROUTE'], args=json.loads(os.environ.get('PROBE_ARGS', '[]')))
page = client.get(url)
payload = dict(form_payload(page.content.decode('utf-8'), 'people_form'))
payload.update(json.loads(os.environ['PROBE_OVERRIDES']))
payload['_save'] = 'Save'
response = client.post(url, payload)
table = None
if response.status_code == 302:
    after = client.get(reverse('admin:social_people_change', args=[os.environ['PROBE_PERSON']]))
    table = contact_point_rows(after.content.decode('utf-8'))
print(json.dumps({
    'get_status': page.status_code,
    'status': response.status_code,
    'history_contact_points': table,
}))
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
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _contact_points(person=None):
    where = ' where person = %s' if person else ''
    return database.sql(
        'select person, channel, address, label, status, addon from contact_points'
        + where + ' order by id',
        (person,) if person else (),
    )


class AddFormContactPointTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        database.sql('delete from contact_points')
        database.sql('delete from people')

    def submit(self, route, overrides, args=(), person=NEW):
        result = run_probe(
            RENDER_AND_POST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_ROUTE=route,
            PROBE_ARGS=json.dumps(list(args)),
            PROBE_OVERRIDES=json.dumps(overrides),
            PROBE_PERSON=person,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out['get_status'], 200, f'{route} must render')
        return out

    def add(self, person_id, name, profile=None, network='linkedin'):
        overrides = {'id': person_id, 'name': name, 'network': network, 'status': 'watching'}
        if profile is not None:
            overrides['profile'] = profile
        return self.submit('admin:social_people_add', overrides, person=person_id)

    def test_an_add_with_a_profile_files_the_trimmed_profile_on_the_network_channel(self):
        out = self.add(NEW, 'New', profile=f'  {PROFILE}  ')
        self.assertEqual(out['status'], 302)
        rows = _contact_points(NEW)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual(
            (rows[0]['channel'], rows[0]['address'], rows[0]['status']),
            ('linkedin', PROFILE, 'active'),
        )
        self.assertIsNone(rows[0]['label'])
        self.assertIsNone(rows[0]['addon'])

    def test_an_add_without_a_profile_files_the_person_id_as_the_address(self):
        out = self.add(NEW, 'New', network='x')
        self.assertEqual(out['status'], 302)
        rows = _contact_points(NEW)
        self.assertEqual(len(rows), 1, rows)
        self.assertEqual((rows[0]['channel'], rows[0]['address']), ('x', NEW))

    def test_a_blank_profile_files_the_person_id_as_the_address(self):
        out = self.add(NEW, 'New', profile='   ')
        self.assertEqual(out['status'], 302)
        rows = _contact_points(NEW)
        self.assertEqual([(r['channel'], r['address']) for r in rows], [('linkedin', NEW)])

    def test_a_second_person_with_the_same_profile_adds_and_files_nothing(self):
        first = self.add(NEW, 'New', profile=PROFILE)
        self.assertEqual(first['status'], 302)
        second = self.add(SECOND, 'Second', profile=PROFILE.upper())
        self.assertEqual(second['status'], 302, 'a shared profile must not be a 500')
        self.assertEqual(
            [row['id'] for row in database.sql('select id from people order by id')],
            [NEW, SECOND],
        )
        self.assertEqual(_contact_points(SECOND), [], 'the later person files nothing')
        rows = _contact_points()
        self.assertEqual([(r['person'], r['address']) for r in rows], [(NEW, PROFILE)])
        self.assertEqual(
            database.sql('select network from people where id = %s', (SECOND,))[0]['network'],
            'linkedin',
            'the later person keeps people.network',
        )

    def test_a_change_form_save_files_nothing_and_keeps_existing_contact_points(self):
        database.sql(
            "insert into people (id, name, network, profile) values (%s, 'Anna', 'linkedin', %s)",
            (ANNA, PROFILE),
        )
        database.sql(
            "insert into contact_points (person, channel, address) values (%s, 'email', %s)",
            (ANNA, ANNA_EMAIL),
        )
        before = _contact_points()
        out = self.submit(
            'admin:social_people_change', {'name': 'Anna P.'}, args=[ANNA], person=ANNA
        )
        self.assertEqual(out['status'], 302)
        self.assertEqual(_contact_points(), before)
        self.assertEqual(len(before), 1, 'the change form must not have filed a network one')

    def test_the_person_page_history_shows_the_filed_contact_point(self):
        out = self.add(NEW, 'New', profile=PROFILE)
        self.assertEqual(out['status'], 302)
        rows = out['history_contact_points']
        self.assertIsNotNone(rows, 'the person page must carry a Contact points table')
        self.assertEqual(rows, [['linkedin', PROFILE, 'active', '-']])


if __name__ == '__main__':
    unittest.main()
