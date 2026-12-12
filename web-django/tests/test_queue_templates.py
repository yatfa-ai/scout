"""Template approval on `/queue/templates/`, pinned against a real database.

A template is the text of an outreach message written once for a campaign. A
human approves that TEXT once, on its own page: `queue.approve_template` is one
guarded `UPDATE ... WHERE status = 'waiting'` and `queue.unapprove_template` its
mirror, with the same rules as the draft transitions — the precondition in the
`WHERE` clause, the stamp the database's own clock, no load-then-save, exactly
one row moved. `templates.status` is a plain CHECK with no trigger
(`schema.sql`), so a dropped precondition is silently legal SQL; that is why
these examples read the stored row rather than a return value.

What is pinned:

  1. waiting -> approved stamps `approved_at` DB-side; a `draft`, an already
     approved, an unknown id and an unusable id are refused with
     `queue.NO_CHANGE` and change nothing;
  2. unapprove reverses it and clears the stamp, and refuses every other status;
  3. approving one template leaves a sibling template and every `drafts` row
     untouched (the sibling is the positive control against a mass update);
  4. each transition is exactly ONE UPDATE whose WHERE clause carries the status
     and which is the first statement issued;
  5. the page lists only `waiting` and `approved` templates, shows the campaign,
     name, network, kind and the whole body with its placeholders visible, says
     that approval is of the text only, and costs the same number of statements
     at 3 and at 30 more templates;
  6. the routes: anonymous GET and POST are redirected to the admin login and
     write nothing, a GET on a write route is 405, a POST without a CSRF token
     is refused, and a refusal reaches the operator as a message.

The database is the scratch one `tests/_db.py` builds from `schema.sql`; every
example runs in a probe subprocess with `DATABASE_URL` pointed at it, the
convention of `tests/test_queue_transitions.py`. With no reachable Postgres the
examples skip honestly.
"""

import json
import os
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_queue_templates_test_{os.getpid()}'

TEMPLATE_COLUMNS = 'id, campaign_id, name, network, kind, body, status, approved_at'
BODY = 'Hi {{first_name}}, saw your post on {{topic}} <b>not markup</b>'

# One template per status, a sibling `waiting` one, and a `drafts` row.
FIXTURE = [
    ('waiting', 'intro', 'Alpha'),
    ('waiting', 'second', 'Alpha'),
    ('draft', 'still-writing', 'Alpha'),
    ('approved', 'ready', 'Beta'),
]

TRANSITION = """
import json
import os
import django
django.setup()
from django.db import connection
from django.test.utils import CaptureQueriesContext
from social import queue

ACTIONS = {
    'approve': queue.approve_template,
    'unapprove': queue.unapprove_template,
}
with CaptureQueriesContext(connection) as captured:
    row = ACTIONS[os.environ['PROBE_ACTION']](int(os.environ['PROBE_ID']))

print(json.dumps({
    'row': None if row is None else {'id': row.id, 'status': row.status},
    'queries': [query['sql'] for query in captured.captured_queries],
}))
"""

HTTP_PRELUDE = """
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse


def operator_client(csrf=False):
    client = Client(enforce_csrf_checks=csrf)
    client.force_login(User.objects.get(username='queue-templates-operator'))
    return client
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='queue-templates-operator',
    defaults={'is_staff': True, 'is_active': True},
)
print('ok')
"""

RENDER_PAGE = HTTP_PRELUDE + """
client = operator_client()
client.get(reverse('queue_templates'))  # warm the session and content-type caches
with CaptureQueriesContext(connection) as captured:
    response = client.get(reverse('queue_templates'))
print(json.dumps({
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
    'statements': len(captured),
}))
"""

POST_WRITE = HTTP_PRELUDE + """
csrf = os.environ.get('PROBE_CSRF') == '1'
if os.environ.get('PROBE_ANONYMOUS') == '1':
    client = Client(enforce_csrf_checks=csrf)
else:
    client = operator_client(csrf=csrf)

response = client.post(reverse(os.environ['PROBE_ROUTE']), {'id': os.environ['PROBE_ID']})
out = {'status': response.status_code, 'location': response.headers.get('Location')}
if os.environ.get('PROBE_FOLLOW') == '1' and out['location']:
    out['html'] = client.get(out['location']).content.decode('utf-8')
print(json.dumps(out))
"""

GET_EVERY_ROUTE = HTTP_PRELUDE + """
staff = operator_client()
anonymous = Client()
page = anonymous.get(reverse('queue_templates'))
print(json.dumps({
    'staff_write_routes': {
        name: staff.get(reverse(name)).status_code
        for name in ('queue_template_approve', 'queue_template_unapprove')
    },
    'anonymous_page': {'status': page.status_code, 'location': page.headers.get('Location')},
}))
"""

database = None
ids = {}
baseline = {'templates': [], 'drafts': []}
campaigns = {}


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
        baseline['templates'] = _templates()
        baseline['drafts'] = _drafts()
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _seed():
    for name in ('Alpha', 'Beta'):
        campaigns[name] = database.sql(
            "insert into campaigns (name) values (%s) returning id", (name,)
        )[0]['id']
    for status, name, campaign in FIXTURE:
        row = database.sql(
            """insert into templates (campaign_id, name, network, kind, body, status)
               values (%s, %s, 'linkedin', 'connect', %s, %s) returning id""",
            (campaigns[campaign], name, f'{BODY} [{name}]', status),
        )[0]
        ids[name] = row['id']
    database.sql("update templates set approved_at = now() where id = %s", (ids['ready'],))
    database.sql(
        """insert into drafts (network, kind, status, body)
           values ('linkedin', 'comment', 'waiting', 'a waiting draft')"""
    )


def _templates():
    return database.sql(f'select {TEMPLATE_COLUMNS} from templates order by id')


def _drafts():
    return database.sql('select * from drafts order by id')


class TemplateTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def tearDown(self):
        if database is None:
            return
        # Drop whatever an example added, then restore the seeded rows.
        database.sql('delete from templates where id <> all(%s)', ([r['id'] for r in baseline['templates']],))
        database.sql(
            'delete from campaigns where id <> all(%s)', (list(campaigns.values()),)
        )
        for row in baseline['templates']:
            database.sql(
                'update templates set status = %s, approved_at = %s where id = %s',
                (row['status'], row['approved_at'], row['id']),
            )

    def row(self, template_id):
        rows = database.sql(
            f'select {TEMPLATE_COLUMNS} from templates where id = %s', (template_id,)
        )
        self.assertEqual(len(rows), 1, f'template {template_id} must exist')
        return rows[0]

    def probe(self, script, **overrides):
        result = run_probe(
            script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def transition(self, action, template_id):
        return self.probe(TRANSITION, PROBE_ACTION=action, PROBE_ID=str(template_id))


class GuardedTemplateTransitionsTest(TemplateTestCase):
    def test_approving_a_waiting_template_stamps_approved_at_from_the_database_clock(self):
        before = self.row(ids['intro'])
        self.assertEqual((before['status'], before['approved_at']), ('waiting', None))
        clock = database.sql('select now() as now')[0]['now']

        result = self.transition('approve', ids['intro'])

        self.assertEqual(result['row'], {'id': ids['intro'], 'status': 'approved'})
        row = self.row(ids['intro'])
        self.assertEqual(row['status'], 'approved')
        self.assertIsNotNone(row['approved_at'])
        self.assertGreaterEqual(row['approved_at'], clock, 'the stamp is the database clock')
        self.assertEqual(row['body'], before['body'], 'approving must not touch the text')

    def test_approve_refuses_a_draft_an_approved_and_an_unknown_template(self):
        for key in ('still-writing', 'ready', None):
            with self.subTest(template=key):
                template_id = ids[key] if key else 987654321
                before = self.row(template_id) if key else None

                result = self.transition('approve', template_id)

                self.assertIsNone(result['row'], 'the guarded UPDATE must match no row')
                if key:
                    self.assertEqual(self.row(template_id), before, 'no column may change')
        self.assertEqual(_templates(), baseline['templates'])

    def test_unapprove_returns_an_approved_template_to_waiting_and_clears_the_stamp(self):
        self.assertIsNotNone(self.row(ids['ready'])['approved_at'])

        result = self.transition('unapprove', ids['ready'])

        self.assertEqual(result['row'], {'id': ids['ready'], 'status': 'waiting'})
        row = self.row(ids['ready'])
        self.assertEqual(row['status'], 'waiting')
        self.assertIsNone(row['approved_at'])

    def test_unapprove_refuses_a_waiting_a_draft_and_an_unknown_template(self):
        for key in ('intro', 'still-writing', None):
            with self.subTest(template=key):
                self.assertIsNone(
                    self.transition('unapprove', ids[key] if key else 987654321)['row']
                )
        self.assertEqual(_templates(), baseline['templates'])

    def test_approving_one_template_leaves_every_other_row_untouched(self):
        sibling = self.row(ids['second'])
        self.assertEqual(sibling['status'], 'waiting', 'a mass update would move this one too')

        self.transition('approve', ids['intro'])

        for was, now in zip(baseline['templates'], _templates()):
            if now['id'] == ids['intro']:
                self.assertEqual(now['status'], 'approved')
                continue
            with self.subTest(template=now['id']):
                self.assertEqual(now, was)
        self.assertEqual(_drafts(), baseline['drafts'], 'no drafts row may be created or changed')

    def test_unapproving_one_template_leaves_every_other_row_untouched(self):
        self.transition('approve', ids['intro'])  # a second approved template: the sibling
        self.transition('unapprove', ids['ready'])

        self.assertEqual(self.row(ids['intro'])['status'], 'approved')
        self.assertEqual(self.row(ids['ready'])['status'], 'waiting')
        self.assertEqual(_drafts(), baseline['drafts'])


class OneGuardedTemplateStatementTest(TemplateTestCase):
    EXPECTED = {
        'approve': ('intro', 'waiting', 'STATEMENT_TIMESTAMP()'),
        'unapprove': ('ready', 'approved', 'NULL'),
    }

    def test_each_transition_is_one_update_first_whose_where_clause_carries_the_status(self):
        for action, (key, status, stamp) in self.EXPECTED.items():
            with self.subTest(action=action):
                queries = self.transition(action, ids[key])['queries']
                self.assertTrue(queries[0].lstrip().upper().startswith('UPDATE'), queries[0])
                updates = [q for q in queries if q.lstrip().upper().startswith('UPDATE')]
                self.assertEqual(len(updates), 1, updates)
                head, _, where = updates[0].partition(' WHERE ')
                self.assertIn('"status" = \'%s\'' % status, where, where)
                self.assertIn(stamp, head.upper(), f'{action} must stamp DB-side: {head!r}')
                self.assertNotIn('+00:00', head)


class TemplatesPageTest(TemplateTestCase):
    def setUp(self):
        super().setUp()
        self.page = self.probe(RENDER_PAGE)
        self.assertEqual(self.page['status'], 200)
        self.html = self.page['html']

    def test_only_waiting_and_approved_templates_are_listed(self):
        for name in ('intro', 'second', 'ready'):
            with self.subTest(template=name):
                self.assertIn(f'[{name}]', self.html)
        self.assertNotIn('[still-writing]', self.html, 'a draft template is not approvable')

    def test_a_card_shows_campaign_name_network_kind_and_the_body_with_its_placeholders(self):
        self.assertIn('{{first_name}}', self.html)
        self.assertIn('{{topic}}', self.html)
        self.assertIn('&lt;b&gt;not markup&lt;/b&gt;', self.html, 'the body is escaped')
        for shown in ('Alpha', 'Beta', 'intro', 'LinkedIn', 'connect'):
            with self.subTest(shown=shown):
                self.assertIn(shown, self.html)

    def test_the_button_follows_the_status_and_the_page_says_what_approval_means(self):
        self.assertEqual(self.html.count('Approve</button>'), 2)
        self.assertEqual(self.html.count('Withdraw approval</button>'), 1)
        self.assertIn('approves its TEXT, once', self.html)
        self.assertIn('creates no draft and sends nothing', self.html)
        self.assertIn('returns to waiting', self.html)

    def test_every_form_carries_a_csrf_token_and_no_template_syntax_leaks(self):
        forms = self.html.count('<form')
        self.assertEqual(forms, 3)
        self.assertEqual(self.html.count('name="csrfmiddlewaretoken"'), forms)
        for marker in ('{#', '{%'):
            with self.subTest(marker=marker):
                self.assertNotIn(marker, self.html)

    def test_the_campaign_is_loaded_with_the_templates_in_a_constant_number_of_statements(self):
        few = self.page['statements']
        for index in range(30):
            campaign = database.sql(
                'insert into campaigns (name) values (%s) returning id', (f'Bulk {index}',)
            )[0]['id']
            database.sql(
                """insert into templates (campaign_id, name, network, kind, body, status)
                   values (%s, 'bulk', 'x', 'post', 'text', 'waiting')""",
                (campaign,),
            )

        many = self.probe(RENDER_PAGE)

        self.assertEqual(many['html'].count('Approve</button>'), 32, 'the bulk rows are listed')
        self.assertEqual(many['statements'], few, 'a per-card campaign query would grow this')


class TemplateRoutesTest(TemplateTestCase):
    def test_a_get_on_a_write_route_is_405(self):
        self.assertEqual(
            self.probe(GET_EVERY_ROUTE)['staff_write_routes'],
            {'queue_template_approve': 405, 'queue_template_unapprove': 405},
        )

    def test_an_anonymous_request_neither_reads_the_page_nor_writes_a_row(self):
        page = self.probe(GET_EVERY_ROUTE)['anonymous_page']
        self.assertEqual(page['status'], 302)
        self.assertIn('/admin/login/', page['location'])

        for route, key in (('queue_template_approve', 'intro'), ('queue_template_unapprove', 'ready')):
            with self.subTest(route=route):
                write = self.probe(
                    POST_WRITE, PROBE_ROUTE=route, PROBE_ID=str(ids[key]), PROBE_ANONYMOUS='1'
                )
                self.assertEqual(write['status'], 302)
                self.assertIn('/admin/login/', write['location'])
        self.assertEqual(_templates(), baseline['templates'])

    def test_a_post_without_a_csrf_token_is_refused_and_writes_nothing(self):
        result = self.probe(
            POST_WRITE, PROBE_ROUTE='queue_template_approve', PROBE_ID=str(ids['intro']), PROBE_CSRF='1'
        )
        self.assertEqual(result['status'], 403)
        self.assertEqual(_templates(), baseline['templates'])

    def test_approving_and_withdrawing_through_the_page_move_the_row_and_redirect_back(self):
        approved = self.probe(
            POST_WRITE, PROBE_ROUTE='queue_template_approve', PROBE_ID=str(ids['intro'])
        )
        self.assertEqual((approved['status'], approved['location']), (302, '/queue/templates/'))
        self.assertEqual(self.row(ids['intro'])['status'], 'approved')

        withdrawn = self.probe(
            POST_WRITE, PROBE_ROUTE='queue_template_unapprove', PROBE_ID=str(ids['intro'])
        )
        self.assertEqual((withdrawn['status'], withdrawn['location']), (302, '/queue/templates/'))
        row = self.row(ids['intro'])
        self.assertEqual((row['status'], row['approved_at']), ('waiting', None))

    def test_a_refusal_reaches_the_operator_as_a_message_and_changes_nothing(self):
        for route, key in (
            ('queue_template_approve', 'still-writing'),
            ('queue_template_approve', 'ready'),
            ('queue_template_unapprove', 'intro'),
        ):
            with self.subTest(route=route, template=key):
                result = self.probe(
                    POST_WRITE, PROBE_ROUTE=route, PROBE_ID=str(ids[key]), PROBE_FOLLOW='1'
                )
                self.assertEqual(result['status'], 302)
                self.assertIn('nothing changed (wrong status)', result['html'])
        self.assertEqual(_templates(), baseline['templates'])

    def test_an_unusable_id_is_a_refusal_rather_than_a_server_error(self):
        result = self.probe(
            POST_WRITE, PROBE_ROUTE='queue_template_approve', PROBE_ID='abc', PROBE_FOLLOW='1'
        )
        self.assertEqual(result['status'], 302)
        self.assertIn('nothing changed (wrong status)', result['html'])
        self.assertEqual(_templates(), baseline['templates'])


if __name__ == '__main__':
    unittest.main()
