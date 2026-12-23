"""`GET /queue/mail/`: the read-only screen over the native mail passes' tables.

Pinned here:

  1. access — anonymous is sent to the admin login and a POST to the page itself is a 405; the three
     decision doors (confirm / dismiss an unrecorded send, dismiss held mail) answer GET with a 405
     for everyone, send an anonymous POST to the login without writing, and act for staff;
  2. empty tables render the "no pass has run" copy naming `manage.py jobs_worker`, no error;
  3. passes — one row per `mail_cursors` row with its status and error, `after_uid` NULL reading
     "no start date yet";
  4. outbox — `sent` rows are counted, `sending` and `failed` rows are listed with their error;
  5. held mail and unrecorded sends — only `held` / `flagged` rows are listed, `dismissed` and
     `filed` are not, the candidate person links to its admin page;
  6. escaping — a body with `<script>` and a `javascript:` string is rendered as text;
  7. a constant number of statements for 1 row and for 30 rows per table;
  8. every anchor on the page starts with `/`;
  9. the decisions — confirm files exactly one out-interaction under the row's own id and marks it
     `filed`, never on a guess and never twice; dismiss moves only a `flagged` / `held` row.

The database is a scratch one built from `schema.sql` by `tests/_db.py`; with no reachable Postgres
the examples skip honestly.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_queue_mail_test_{os.getpid()}'

SETUP = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='queue-mail-tests-operator',
    defaults={'is_staff': True, 'is_active': True},
)
print('ok')
"""

RENDER = """
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.db import connection
from django.test import Client
from django.test.utils import CaptureQueriesContext
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username='queue-mail-tests-operator'))
client.get(reverse('queue_mail'))  # warm the session and content-type caches
with CaptureQueriesContext(connection) as captured:
    response = client.get(reverse('queue_mail'))
print(json.dumps({
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
    'statements': len(captured.captured_queries),
}))
"""

ACCESS = """
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

anonymous = Client()
staff = Client()
staff.force_login(User.objects.get(username='queue-mail-tests-operator'))
response = anonymous.get(reverse('queue_mail'))
print(json.dumps({
    'url': reverse('queue_mail'),
    'anonymous_status': response.status_code,
    'anonymous_location': response.headers.get('Location'),
    'staff_post': staff.post(reverse('queue_mail'), {}).status_code,
    'anonymous_post': anonymous.post(reverse('queue_mail'), {}).status_code,
}))
"""

DECIDE = """
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client

anonymous = Client()
staff = Client()
staff.force_login(User.objects.get(username='queue-mail-tests-operator'))
out = []
for who, method, path, data in json.loads(os.environ['PROBE_REQUESTS']):
    client = staff if who == 'staff' else anonymous
    response = getattr(client, method)(path, data, follow=(who == 'staff' and method == 'post'))
    out.append({
        'status': response.status_code,
        'location': response.headers.get('Location'),
        'chain': response.redirect_chain if hasattr(response, 'redirect_chain') else [],
        'html': response.content.decode('utf-8') if method == 'post' and who == 'staff' else '',
    })
print(json.dumps(out))
"""

CONFIRM = '/queue/mail/unrecorded/confirm/'
DISMISS_UNRECORDED = '/queue/mail/unrecorded/dismiss/'
DISMISS_HELD = '/queue/mail/held/dismiss/'

database = None


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        result = run_probe(SETUP, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        assert result.returncode == 0, result.stderr
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


class MailPageTestCase(unittest.TestCase):
    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        self.clear()

    def tearDown(self):
        if database is not None:
            self.clear()

    def clear(self):
        for table in ('mail_cursors', 'mail_outbox', 'mail_held', 'unrecorded_sends'):
            database.sql(f'delete from {table}')
        database.sql('delete from interactions')
        database.sql('delete from drafts')
        database.sql('delete from people')

    def probe(self, script):
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def page(self):
        out = self.probe(RENDER)
        self.assertEqual(out['status'], 200)
        return out

    def decide(self, requests):
        result = run_probe(
            DECIDE, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET,
            PROBE_REQUESTS=json.dumps(requests),
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def post(self, path, data):
        """One staff POST, followed back to the page: the response with its final HTML."""
        response = self.decide([('staff', 'post', path, data)])[0]
        self.assertEqual(response['status'], 200, response)
        self.assertEqual([url for url, _ in response['chain']], ['/queue/mail/'])
        return response['html']

    def status(self, table, row_id):
        return database.sql(f'select status from {table} where id = %s', (row_id,))[0]['status']

    def interactions(self):
        return database.sql('select * from interactions order by id')

    def draft(self, n=1):
        return database.sql(
            "insert into drafts (network, kind, body) values ('linkedin', 'post', %s) returning id",
            (f'body {n}',),
        )[0]['id']

    def cursor_row(self, n, status='ok', error=None, after_uid=10):
        database.sql(
            """insert into mail_cursors (mailbox, folder, uidvalidity, after_uid, last_pass_at,
                                         last_status, last_error)
               values (%s, %s, 1, %s, now(), %s, %s)""",
            (f'user{n}@example.test', 'INBOX', after_uid, status, error),
        )

    def held_row(self, n, status='held', **overrides):
        values = {
            'kind': 'unmatched', 'from_addr': f'a{n}@example.test', 'subject': f'subject {n}',
            'reason': f'reason {n}', 'bounced': None, 'permanent': None,
        }
        values.update(overrides)
        database.sql(
            """insert into mail_held (id, kind, from_addr, subject, reason, bounced, permanent, ts, status)
               values (%s, %s, %s, %s, %s, %s, %s, '2026-12-01 10:00', %s)""",
            (f'held-{n}', values['kind'], values['from_addr'], values['subject'], values['reason'],
             values['bounced'], values['permanent'], status),
        )

    def unrecorded_row(self, n, status='flagged', person=None, subject=None, text='hand-written text'):
        database.sql(
            """insert into unrecorded_sends (id, message_id, to_addrs, subject, text, ts, candidate_person, status)
               values (%s, %s, %s, %s, %s, '2026-12-01 11:00', %s, %s)""",
            (f'unrec-{n}', f'<m{n}@example.test>', [f'to{n}@example.test'],
             subject or f'sent subject {n}', text, person, status),
        )


class AccessTest(MailPageTestCase):
    def test_anonymous_is_sent_to_the_admin_login_and_a_post_to_the_page_is_a_405(self):
        out = self.probe(ACCESS)
        self.assertEqual(out['url'], '/queue/mail/')
        self.assertEqual(out['anonymous_status'], 302)
        self.assertTrue(out['anonymous_location'].startswith('/admin/login/'), out)
        self.assertEqual(out['staff_post'], 405)
        self.assertEqual(out['anonymous_post'], 405)

    def test_a_get_on_each_decision_door_is_a_405_for_everyone(self):
        out = self.decide(
            [(who, 'get', path, {}) for path in (CONFIRM, DISMISS_UNRECORDED, DISMISS_HELD)
             for who in ('staff', 'anonymous')]
        )
        self.assertEqual([r['status'] for r in out], [405] * 6)

    def test_an_anonymous_post_goes_to_the_login_and_writes_nothing(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        self.unrecorded_row(1, person='p1')
        self.held_row(1)
        out = self.decide([
            ('anonymous', 'post', CONFIRM, {'id': 'unrec-1'}),
            ('anonymous', 'post', DISMISS_UNRECORDED, {'id': 'unrec-1'}),
            ('anonymous', 'post', DISMISS_HELD, {'id': 'held-1'}),
        ])
        for response in out:
            self.assertEqual(response['status'], 302)
            self.assertTrue(response['location'].startswith('/admin/login/'), response)
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')
        self.assertEqual(database.sql('select count(*) as n from interactions')[0]['n'], 0)

    def test_the_page_has_a_confirm_and_dismiss_form_per_unrecorded_send_and_a_dismiss_per_held_row(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        self.unrecorded_row(1, person='p1')
        self.unrecorded_row(2)
        self.held_row(1)
        html = self.page()['html']
        self.assertEqual(html.count(f'action="{CONFIRM}"'), 2)
        self.assertEqual(html.count(f'action="{DISMISS_UNRECORDED}"'), 2)
        self.assertEqual(html.count(f'action="{DISMISS_HELD}"'), 1)
        self.assertEqual(html.count('name="csrfmiddlewaretoken"'), 5)
        self.assertIn('name="id" value="unrec-1"', html)
        self.assertIn('Person (default p1)', html)
        self.assertIn('Person id (required: no single candidate)', html)


class EmptyTest(MailPageTestCase):
    def test_empty_tables_say_no_pass_has_run_and_name_the_worker_command(self):
        html = self.page()['html']
        self.assertIn('No pass has run yet', html)
        self.assertIn('manage.py jobs_worker', html)
        self.assertIn('No held mail.', html)
        self.assertIn('No unrecorded send is flagged.', html)
        self.assertIn('Nothing is stuck', html)


class PassesTest(MailPageTestCase):
    STATUSES = ('ok', 'needs_start', 'not_configured', 'config_error', 'uidvalidity_changed',
                'fetch_error', 'error')

    def test_every_status_and_its_error_is_shown_one_row_per_cursor(self):
        for n, status in enumerate(self.STATUSES):
            self.cursor_row(n, status=status, error=None if status == 'ok' else f'oops-{status}')
        html = self.page()['html']
        for status in self.STATUSES:
            with self.subTest(status=status):
                self.assertIn(f'data-status="{status}"', html)
                if status != 'ok':
                    self.assertIn(f'oops-{status}', html)
        self.assertEqual(html.count('data-status='), len(self.STATUSES))

    def test_a_null_after_uid_reads_no_start_date_yet(self):
        self.cursor_row(1, status='needs_start', after_uid=None)
        self.cursor_row(2, status='ok', after_uid=42)
        html = self.page()['html']
        self.assertEqual(html.count('no start date yet'), 1)
        self.assertIn('after UID 42', html)
        self.assertNotIn('No pass has run yet', html)


class OutboxTest(MailPageTestCase):
    def test_sent_rows_are_counted_and_not_listed_stuck_ones_are_listed_with_their_error(self):
        sent, sending, failed = self.draft(1), self.draft(2), self.draft(3)
        for draft_id, state, error in ((sent, 'sent', None), (sending, 'sending', None),
                                       (failed, 'failed', 'smtp said no')):
            database.sql(
                'insert into mail_outbox (draft_id, message_id, state, error) values (%s, %s, %s, %s)',
                (draft_id, f'<mid-{draft_id}@example.test>', state, error),
            )
        html = self.page()['html']
        self.assertIn('data-outbox-state="sent">sent: 1<', html)
        self.assertIn('data-outbox-state="sending">sending: 1<', html)
        self.assertIn('data-outbox-state="failed">failed: 1<', html)
        self.assertNotIn(f'mid-{sent}@', html)
        self.assertIn(f'mid-{sending}@', html)
        self.assertIn(f'mid-{failed}@', html)
        self.assertIn('smtp said no', html)
        self.assertIn(f'/admin/social/drafts/{failed}/change/', html)
        self.assertIn('never retried', html)

    def test_with_only_sent_rows_nothing_is_listed(self):
        database.sql(
            "insert into mail_outbox (draft_id, message_id, state) values (%s, '<x@e.test>', 'sent')",
            (self.draft(),),
        )
        html = self.page()['html']
        self.assertIn('Nothing is stuck', html)
        self.assertNotIn('x@e.test', html)


class HeldAndUnrecordedTest(MailPageTestCase):
    def test_only_held_and_flagged_rows_are_listed(self):
        self.held_row(1)
        self.held_row(2, status='dismissed')
        self.held_row(3, status='filed')
        self.unrecorded_row(1)
        self.unrecorded_row(2, status='dismissed')
        self.unrecorded_row(3, status='filed')
        html = self.page()['html']
        self.assertIn('subject 1', html)
        self.assertNotIn('subject 2', html)
        self.assertNotIn('subject 3', html)
        self.assertIn('sent subject 1', html)
        self.assertNotIn('sent subject 2', html)
        self.assertNotIn('sent subject 3', html)

    def test_a_held_bounce_shows_its_addresses_and_whether_it_is_permanent(self):
        self.held_row(1, kind='bounce', bounced=['gone@example.test', 'also@example.test'],
                      permanent=True)
        html = self.page()['html']
        self.assertIn('gone@example.test, also@example.test', html)
        self.assertIn('<td>yes</td>', html)

    def test_the_candidate_person_links_to_its_admin_page(self):
        database.sql("insert into people (id, name, network) values ('p/1', 'Pat', 'linkedin')")
        self.unrecorded_row(1, person='p/1')
        self.unrecorded_row(2)
        html = self.page()['html']
        self.assertEqual(len(re.findall(r'<a href="/admin/social/people/[^"]*/change/">p/1</a>', html)), 1)

    def test_lists_are_capped_at_fifty_and_say_how_many_more(self):
        for n in range(53):
            self.held_row(n)
            self.unrecorded_row(n)
        html = self.page()['html']
        self.assertEqual(html.count('>unmatched<'), 50)
        self.assertEqual(html.count('3 more not shown.'), 2)


class EscapingTest(MailPageTestCase):
    def test_markup_and_a_javascript_url_in_mail_text_are_text_not_markup(self):
        hostile = '<script>alert(1)</script> javascript:alert(2)'
        self.held_row(1, subject=hostile, reason='<img src=x onerror=alert(3)>')
        self.unrecorded_row(1, subject=hostile)
        self.cursor_row(1, status='error', error='<script>alert(4)</script>')
        html = self.page()['html']
        self.assertNotIn('<script>alert', html)
        self.assertNotIn('<img src=x', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; javascript:alert(2)', html)
        self.assertNotRegex(html, r'href="javascript:')


class AnchorsAndCostTest(MailPageTestCase):
    def seed(self, rows):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        for n in range(rows):
            self.cursor_row(n)
            self.held_row(n)
            self.unrecorded_row(n, person='p1')
            draft_id = self.draft(n)
            database.sql(
                "insert into mail_outbox (draft_id, message_id, state, error) values (%s, %s, 'failed', 'e')",
                (draft_id, f'<m{n}@example.test>'),
            )

    def test_the_statement_count_is_the_same_for_one_row_and_thirty_rows_per_table(self):
        self.seed(1)
        one = self.page()['statements']
        self.clear()
        self.seed(30)
        thirty = self.page()['statements']
        self.assertEqual(one, thirty)

    def test_every_anchor_starts_with_a_slash(self):
        self.seed(2)
        html = self.page()['html']
        hrefs = re.findall(r'<a\b[^>]*\bhref="([^"]*)"', html)
        self.assertTrue(hrefs)
        for href in hrefs:
            with self.subTest(href=href):
                self.assertTrue(href.startswith('/'), href)


class ConfirmUnrecordedTest(MailPageTestCase):
    def setUp(self):
        super().setUp()
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into people (id, name, network) values ('p2', 'Sam', 'linkedin')")

    def test_confirm_with_a_candidate_files_one_out_interaction_under_the_rows_own_id(self):
        self.unrecorded_row(1, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1'})
        rows = self.interactions()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['id'], row['direction'], row['network'], row['kind'], row['person']),
                         ('unrec-1', 'out', 'email', 'dm', 'p1'))
        self.assertEqual((row['ts'], row['text']), ('2026-12-01 11:00', 'hand-written text'))
        self.assertIsNone(row['note'])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'filed')
        self.assertIsNotNone(
            database.sql("select decided_at from unrecorded_sends where id = 'unrec-1'")[0]['decided_at']
        )

    def test_a_second_confirm_is_refused_and_inserts_nothing(self):
        self.unrecorded_row(1, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1'})
        html = self.post(CONFIRM, {'id': 'unrec-1'})
        self.assertIn('is filed, not flagged', html)
        self.assertEqual(len(self.interactions()), 1)

    def test_no_candidate_and_no_person_is_refused_with_nothing_written(self):
        self.unrecorded_row(1)
        html = self.post(CONFIRM, {'id': 'unrec-1', 'person': '  '})
        self.assertIn('no candidate person', html)
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')

    def test_an_unknown_person_is_refused_with_nothing_written(self):
        self.unrecorded_row(1, person='p1')
        html = self.post(CONFIRM, {'id': 'unrec-1', 'person': 'nobody'})
        self.assertIn('no such person nobody', html)
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')

    def test_a_named_person_fills_a_null_candidate_and_overrides_a_set_one(self):
        self.unrecorded_row(1)
        self.unrecorded_row(2, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1', 'person': 'p2'})
        self.post(CONFIRM, {'id': 'unrec-2', 'person': 'p2'})
        self.assertEqual({r['id']: r['person'] for r in self.interactions()},
                         {'unrec-1': 'p2', 'unrec-2': 'p2'})

    def test_a_dismissed_or_unknown_row_is_refused_and_inserts_nothing(self):
        self.unrecorded_row(1, status='dismissed', person='p1')
        self.assertIn('is dismissed, not flagged', self.post(CONFIRM, {'id': 'unrec-1'}))
        self.assertIn('no unrecorded send nope', self.post(CONFIRM, {'id': 'nope'}))
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'dismissed')

    def test_a_pre_existing_interaction_with_the_same_id_stays_one_row_and_the_row_is_still_filed(self):
        self.unrecorded_row(1, person='p1')
        database.sql(
            "insert into interactions (id, ts, network, direction, kind, person) "
            "values ('unrec-1', '2026-11-01 09:00', 'email', 'out', 'dm', 'p2')"
        )
        self.post(CONFIRM, {'id': 'unrec-1'})
        rows = self.interactions()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['person'], 'p2')
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'filed')

    def test_a_null_text_is_filed_as_an_empty_string(self):
        self.unrecorded_row(1, person='p1', text=None)
        self.post(CONFIRM, {'id': 'unrec-1'})
        self.assertEqual(self.interactions()[0]['text'], '')

    def test_the_insert_is_the_one_mailflow_sent_uses(self):
        script = (
            "import json\n"
            "import django\n"
            "django.setup()\n"
            "from mailflow.sent import OUTBOUND_INSERT as a\n"
            "from social.mail_queue import OUTBOUND_INSERT as b\n"
            "print(json.dumps(a == b))\n"
        )
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        if result.returncode != 0 and 'scout_mail' in result.stderr:
            self.skipTest('scout_mail is not importable here')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), True)


class DismissTest(MailPageTestCase):
    def test_dismiss_unrecorded_changes_only_a_flagged_row_and_it_leaves_the_page(self):
        self.unrecorded_row(1)
        self.unrecorded_row(2, status='filed')
        html = self.post(DISMISS_UNRECORDED, {'id': 'unrec-1'})
        self.assertNotIn('sent subject 1', html)
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'dismissed')
        self.assertIsNotNone(
            database.sql("select decided_at from unrecorded_sends where id = 'unrec-1'")[0]['decided_at']
        )
        self.assertEqual(self.interactions(), [])
        html = self.post(DISMISS_UNRECORDED, {'id': 'unrec-2'})
        self.assertIn('nothing changed (wrong status)', html)
        self.assertEqual(self.status('unrecorded_sends', 'unrec-2'), 'filed')

    def test_dismiss_held_changes_only_a_held_row_and_it_leaves_the_page(self):
        self.held_row(1)
        self.held_row(2, status='filed')
        html = self.post(DISMISS_HELD, {'id': 'held-1'})
        self.assertNotIn('subject 1', html)
        self.assertEqual(self.status('mail_held', 'held-1'), 'dismissed')
        html = self.post(DISMISS_HELD, {'id': 'held-2'})
        self.assertIn('nothing changed (wrong status)', html)
        self.assertEqual(self.status('mail_held', 'held-2'), 'filed')

    def test_an_unknown_or_missing_id_is_refused_and_changes_nothing(self):
        self.unrecorded_row(1)
        self.held_row(1)
        for path in (DISMISS_UNRECORDED, DISMISS_HELD):
            for data in ({'id': 'nope'}, {}):
                with self.subTest(path=path, data=data):
                    self.assertIn('nothing changed (wrong status)', self.post(path, data))
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')

    def test_a_dismissed_held_row_is_not_held_again_by_the_pass_insert(self):
        self.held_row(1)
        self.post(DISMISS_HELD, {'id': 'held-1'})
        database.sql(
            "insert into mail_held (id, kind, ts) values ('held-1', 'unmatched', 'x') on conflict (id) do nothing"
        )
        self.assertEqual(self.status('mail_held', 'held-1'), 'dismissed')
