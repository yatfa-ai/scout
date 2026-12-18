"""`people.attributes` round-trips through the admin and refuses what the column must not hold.

`attributes` is the per-target value store (`first_name`, `topic`, ...) a template's
`{{placeholder}}` would one day read. Storage only: nothing renders, approves or sends from it.
The column is a NOT NULL jsonb object, so two things the stock `forms.JSONField` does are wrong
for it and `social.admin.AttributesField` replaces them:

  * an empty box cleans to None, which the database would refuse on save. It is `{}` here;
  * any JSON is accepted, where the column's CHECK allows only an object, and a key a
    placeholder could never name or a non-string value would sit in the store unnoticed.
    The two rules `soc person` applies (`[a-z][a-z0-9_]*` keys, string values) are applied here.

Every write example GETs the page and submits what it rendered (`tests/_formfields.py`), so
"saving a person without touching the box leaves their attributes alone" is a statement about the
value the admin's own form sends.

Run with no reachable Postgres, the write half skips honestly, like its siblings.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_person_attributes_test_{os.getpid()}'
OPERATOR = 'person-attributes-tests-operator'
ANNA = 'li:anna'
NEW = 'li:new-person'

HTTP_PRELUDE = """
import json
import os
import re
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

from tests._formfields import form_payload

ERRORLIST = re.compile(r'<ul class="errorlist[^"]*"[^>]*>(.*?)</ul>', re.S)
TAG = re.compile(r'<[^>]+>')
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

# Render a form, put `overrides` back over what it rendered, submit, report. `PROBE_ROUTE` is the
# add or change route, `PROBE_ARGS` the change route's key.
RENDER_AND_POST = HTTP_PRELUDE + """
client = Client()
client.force_login(User.objects.get(username='%s'))
url = reverse(os.environ['PROBE_ROUTE'], args=json.loads(os.environ.get('PROBE_ARGS', '[]')))
page = client.get(url)
rendered = form_payload(page.content.decode('utf-8'), 'people_form')
payload = dict(rendered)
payload.update(json.loads(os.environ['PROBE_OVERRIDES']))
payload['_save'] = 'Save'
response = client.post(url, payload)
errors = []
if response.status_code == 200:
    for block in ERRORLIST.findall(response.content.decode('utf-8')):
        errors.append(' '.join(TAG.sub(' ', block).split()))
print(json.dumps({
    'get_status': page.status_code,
    'rendered': rendered,
    'status': response.status_code,
    'errors': errors,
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
        assert 'attributes' in _columns(), 'schema.sql did not add people.attributes'
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _columns():
    return [
        row['column_name']
        for row in database.sql(
            "select column_name from information_schema.columns where table_name = 'people'"
        )
    ]


def _attributes(person_id):
    rows = database.sql('select attributes from people where id = %s', (person_id,))
    return rows[0]['attributes'] if rows else None


class PersonAttributesAdminTest(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        database.sql('delete from contact_points')
        database.sql('delete from people')
        database.sql(
            "insert into people (id, name, network, attributes) values (%s, 'Anna', 'linkedin', %s::jsonb)",
            (ANNA, json.dumps({'first_name': 'Anna', 'topic': 'approvals'})),
        )

    def submit(self, route, overrides, args=()):
        result = run_probe(
            RENDER_AND_POST,
            DATABASE_URL=database.url,
            SECRET_KEY=DUMMY_SECRET,
            PROBE_ROUTE=route,
            PROBE_ARGS=json.dumps(list(args)),
            PROBE_OVERRIDES=json.dumps(overrides),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = json.loads(result.stdout)
        self.assertEqual(out['get_status'], 200, f'{route} must render')
        return out

    def change(self, overrides):
        return self.submit('admin:social_people_change', overrides, args=[ANNA])

    def test_the_change_form_shows_the_stored_object(self):
        out = self.change({})
        self.assertEqual(
            json.loads(out['rendered']['attributes']),
            {'first_name': 'Anna', 'topic': 'approvals'},
            'the box must carry the stored object as JSON',
        )

    def test_saving_the_form_as_rendered_leaves_the_stored_object_unchanged(self):
        out = self.change({})
        self.assertEqual(out['status'], 302, out['errors'])
        self.assertEqual(_attributes(ANNA), {'first_name': 'Anna', 'topic': 'approvals'})

    def test_editing_the_box_stores_the_new_object(self):
        out = self.change({'attributes': '{"first_name": "Ann", "company": "Acme"}'})
        self.assertEqual(out['status'], 302, out['errors'])
        self.assertEqual(_attributes(ANNA), {'first_name': 'Ann', 'company': 'Acme'})

    def test_an_emptied_box_stores_an_empty_object_not_null(self):
        out = self.change({'attributes': ''})
        self.assertEqual(out['status'], 302, f'an empty box must save: {out["errors"]}')
        self.assertEqual(_attributes(ANNA), {})

    def test_a_person_added_without_attributes_gets_an_empty_object(self):
        out = self.submit(
            'admin:social_people_add',
            {'id': NEW, 'name': 'New', 'network': 'x', 'status': 'watching', 'attributes': ''},
        )
        self.assertEqual(out['status'], 302, out['errors'])
        self.assertEqual(_attributes(NEW), {})

    def test_a_person_added_with_attributes_keeps_them(self):
        out = self.submit(
            'admin:social_people_add',
            {'id': NEW, 'name': 'New', 'network': 'x', 'status': 'watching',
             'attributes': '{"topic": "pricing"}'},
        )
        self.assertEqual(out['status'], 302, out['errors'])
        self.assertEqual(_attributes(NEW), {'topic': 'pricing'})

    def test_input_the_column_must_not_hold_is_refused_and_writes_nothing(self):
        refused = {
            'a list': '["first_name"]',
            'malformed JSON': '{"first_name": ',
            'a non-string value': '{"first_name": 3}',
            'a null value': '{"first_name": null}',
            'a nested value': '{"first_name": {"a": "b"}}',
            'an upper-case key': '{"First_name": "Ann"}',
            'a key with a space': '{"first name": "Ann"}',
            'an empty key': '{"": "Ann"}',
        }
        for what, text in refused.items():
            with self.subTest(what=what):
                out = self.change({'attributes': text})
                self.assertEqual(out['status'], 200, f'{what} must be refused, not saved')
                self.assertTrue(out['errors'], f'{what} must say why')
                self.assertEqual(
                    _attributes(ANNA),
                    {'first_name': 'Anna', 'topic': 'approvals'},
                    f'{what}: a refused save must write nothing',
                )


if __name__ == '__main__':
    unittest.main()
