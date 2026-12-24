"""`GET /queue/mail/`: the screen over the native mail passes' tables, and its decision doors.

Pinned here:

  1. access — anonymous is sent to the admin login and a POST to the page itself is a 405; the three
     decision doors (confirm / dismiss an unrecorded send, dismiss held mail, file a held reply) answer GET with a 405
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
     `filed`, never on a guess and never twice; dismiss moves only a `flagged` / `held` row;
  9b. confirm with a draft id settles an approved email draft of that person as sent: the draft,
     the ledger row and the draft-linked out-interaction are what `mailflow.send.record_sent` writes
     (drift test) except the message's own date, no loose interaction is filed, every refusal writes
     nothing, the hand-out stops offering the draft and a second Sent pass finds the message known;
     the card hints at the candidate person's eligible drafts in the same statements as before;
 10. the outbox doors — "it went out" records a `sending` / `failed` row's send exactly as
     `mailflow.send.record_sent` does (a drift test runs both over identical drafts), never twice and
     never for a draft that is no longer `approved`; "it did not go out" deletes only a `failed` or
     an aged `sending` row, after which the hand-out offers the draft again; a young `sending` row
     (a pass may still have the SMTP call in flight) is refused by both and shows no form;
 11. the send switch — Pause stores the stripped reason (blank is NULL) and the stamp, pausing a paused
     switch and resuming one that is not paused are refused with the first reason and stamp kept,
     Resume clears both; no row is "not paused"; the card states only the stored pause and that the
     worker's own switch is also needed.

The database is a scratch one built from `schema.sql` by `tests/_db.py`; with no reachable Postgres
the examples skip honestly.
"""

import json
import os
import re
import unittest
from datetime import datetime, timezone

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
CONFIRM_HELD = '/queue/mail/held/confirm/'
DISMISS_UNRECORDED = '/queue/mail/unrecorded/dismiss/'
DISMISS_HELD = '/queue/mail/held/dismiss/'
OUTBOX_SENT = '/queue/mail/outbox/sent/'
OUTBOX_RELEASE = '/queue/mail/outbox/release/'
SEND_PAUSE = '/queue/mail/send/pause/'
SEND_RESUME = '/queue/mail/send/resume/'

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
        for table in ('mail_cursors', 'mail_outbox', 'mail_held', 'unrecorded_sends', 'mail_send_pause'):
            database.sql(f'delete from {table}')
        database.sql('delete from interactions')
        database.sql('delete from ledger')
        database.sql('delete from drafts')
        database.sql('delete from campaigns')
        database.sql('delete from contact_points')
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

    def approved_draft(self, n=1, network='email', **columns):
        values = {'kind': 'dm', 'body': f'Hello {n}', 'target_note': f'note {n}',
                  'target_url': f'https://example.test/{n}', 'target_person': None, 'campaign_id': None}
        values.update(columns)
        return database.sql(
            """insert into drafts (network, kind, status, target_person, target_url, target_note, body,
                                  campaign_id, approved_at)
               values (%s, %s, 'approved', %s, %s, %s, %s, %s, now()) returning id""",
            (network, values['kind'], values['target_person'], values['target_url'],
             values['target_note'], values['body'], values['campaign_id']),
        )[0]['id']

    def outbox_row(self, state, age_minutes=0, message_id=None, error=None, **draft_columns):
        """An approved email draft with an outbox row of `state` last touched `age_minutes` ago."""
        draft_id = self.approved_draft(**draft_columns)
        database.sql(
            """insert into mail_outbox (draft_id, message_id, state, error, created_at, updated_at)
               values (%s, %s, %s, %s, now() - make_interval(mins => %s), now() - make_interval(mins => %s))""",
            (draft_id, message_id or f'<ob-{draft_id}@scout.example>', state, error, age_minutes, age_minutes),
        )
        return draft_id

    def outbox_state(self, draft_id):
        rows = database.sql('select state from mail_outbox where draft_id = %s', (draft_id,))
        return rows[0]['state'] if rows else None

    def draft_status(self, draft_id):
        return database.sql('select status from drafts where id = %s', (draft_id,))[0]['status']

    def held_row(self, n, status='held', **overrides):
        values = {
            'kind': 'unmatched', 'from_addr': f'a{n}@example.test', 'subject': f'subject {n}',
            'reason': f'reason {n}', 'bounced': None, 'permanent': None,
            'message_id': None, 'text': None, 'ts': '2026-12-01 10:00',
        }
        values.update(overrides)
        database.sql(
            """insert into mail_held (id, kind, message_id, from_addr, subject, text, reason, bounced, permanent, ts, status)
               values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
            (f'held-{n}', values['kind'], values['message_id'], values['from_addr'], values['subject'],
             values['text'], values['reason'], values['bounced'], values['permanent'], values['ts'], status),
        )

    def held_reply(self, n, status='held', **overrides):
        """A held reply the owner may file: kind `reply`, a Message-ID and a text."""
        values = {'kind': 'reply', 'message_id': f'<r{n}@example.test>', 'text': f'reply text {n}',
                  'reason': 'no thread'}
        values.update(overrides)
        self.held_row(n, status=status, **values)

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
            [(who, 'get', path, {}) for path in (CONFIRM, DISMISS_UNRECORDED, DISMISS_HELD, CONFIRM_HELD, OUTBOX_SENT, OUTBOX_RELEASE,
                          SEND_PAUSE, SEND_RESUME)
             for who in ('staff', 'anonymous')]
        )
        self.assertEqual([r['status'] for r in out], [405] * 16)

    def test_an_anonymous_post_goes_to_the_login_and_writes_nothing(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        self.unrecorded_row(1, person='p1')
        self.held_row(1)
        self.held_reply(2)
        stuck = self.outbox_row('failed', age_minutes=120)
        out = self.decide([
            ('anonymous', 'post', CONFIRM, {'id': 'unrec-1'}),
            ('anonymous', 'post', DISMISS_UNRECORDED, {'id': 'unrec-1'}),
            ('anonymous', 'post', DISMISS_HELD, {'id': 'held-1'}),
            ('anonymous', 'post', CONFIRM_HELD, {'id': 'held-2', 'person': 'p1'}),
            ('anonymous', 'post', OUTBOX_SENT, {'draft_id': stuck}),
            ('anonymous', 'post', OUTBOX_RELEASE, {'draft_id': stuck}),
            ('anonymous', 'post', SEND_PAUSE, {'reason': 'nope'}),
        ])
        for response in out:
            self.assertEqual(response['status'], 302)
            self.assertTrue(response['location'].startswith('/admin/login/'), response)
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')
        self.assertEqual(self.status('mail_held', 'held-2'), 'held')
        self.assertEqual(database.sql('select count(*) as n from interactions')[0]['n'], 0)
        self.assertEqual(self.outbox_state(stuck), 'failed')
        self.assertEqual(self.draft_status(stuck), 'approved')
        self.assertEqual(database.sql('select count(*) as n from mail_send_pause')[0]['n'], 0)

    def test_the_page_has_a_confirm_and_dismiss_form_per_unrecorded_send_and_a_dismiss_per_held_row(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        self.unrecorded_row(1, person='p1')
        self.unrecorded_row(2)
        self.held_row(1)
        html = self.page()['html']
        self.assertEqual(html.count(f'action="{CONFIRM}"'), 2)
        self.assertEqual(html.count(f'action="{DISMISS_UNRECORDED}"'), 2)
        self.assertEqual(html.count(f'action="{DISMISS_HELD}"'), 1)
        self.assertEqual(html.count(f'action="{CONFIRM_HELD}"'), 0)
        self.assertEqual(html.count('name="csrfmiddlewaretoken"'), 6)  # five row forms + the Pause form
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
        database.sql(
            "insert into contact_points (person, channel, address) values ('p1', 'email', 'Pat@example.test')"
        )
        for n in range(rows):
            self.cursor_row(n)
            self.held_row(n)
            self.held_reply(1000 + n, from_addr='pat@example.test')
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


class ConfirmUnrecordedDraftTest(MailPageTestCase):
    """Confirm with a draft id: the unrecorded row settles an approved draft as sent (`record_sent`)."""

    def setUp(self):
        super().setUp()
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into people (id, name, network) values ('p2', 'Sam', 'linkedin')")

    def untouched(self, draft_id, row='unrec-1'):
        """Nothing was written: the draft is still approved and unsent, no interaction, no ledger row."""
        self.assertEqual(self.draft_status(draft_id), 'approved')
        self.assertIsNone(database.sql('select sent_url from drafts where id = %s', (draft_id,))[0]['sent_url'])
        self.assertIsNone(database.sql('select sent_at from drafts where id = %s', (draft_id,))[0]['sent_at'])
        self.assertEqual(self.interactions(), [])
        self.assertEqual(database.sql('select * from ledger'), [])
        self.assertEqual(self.status('unrecorded_sends', row), 'flagged')

    def test_a_draft_settles_as_sent_with_the_messages_own_facts_and_no_loose_interaction(self):
        draft_id = self.approved_draft(target_person='p1')
        self.unrecorded_row(1, person='p1')
        html = self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
        self.assertNotIn('nothing was written', html)
        draft = database.sql(
            "select status, sent_url, sent_at at time zone 'UTC' as sent_at from drafts where id = %s", (draft_id,)
        )[0]
        self.assertEqual(draft['status'], 'sent')
        self.assertEqual(draft['sent_url'], 'mid:m1@example.test')
        self.assertEqual(draft['sent_at'], datetime(2026, 12, 1, 11, 0))
        interactions = self.interactions()
        self.assertEqual([r['id'] for r in interactions], [f'em-20261201-d{draft_id}'])
        row = interactions[0]
        self.assertEqual((row['direction'], row['network'], row['person'], row['draft_id'], row['ts'], row['post_url']),
                         ('out', 'email', 'p1', draft_id, '2026-12-01 11:00', 'mid:m1@example.test'))
        ledger = database.sql('select * from ledger')
        self.assertEqual([(r['at'], r['network'], r['url']) for r in ledger],
                         [('2026-12-01 11:00', 'email', 'mid:m1@example.test')])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'filed')
        self.assertIsNotNone(
            database.sql("select decided_at from unrecorded_sends where id = 'unrec-1'")[0]['decided_at']
        )

    def test_the_owner_may_name_both_the_person_and_the_draft_when_there_is_no_candidate(self):
        draft_id = self.approved_draft(target_person='p2')
        self.unrecorded_row(1)
        self.post(CONFIRM, {'id': 'unrec-1', 'person': 'p2', 'draft': f' {draft_id} '})
        self.assertEqual(self.draft_status(draft_id), 'sent')
        self.assertEqual(self.interactions()[0]['person'], 'p2')

    def test_refusals_write_nothing(self):
        approved = self.approved_draft(target_person='p1')
        other_person = self.approved_draft(2, target_person='p2')
        no_person = self.approved_draft(3)
        other_network = self.approved_draft(4, network='linkedin', target_person='p1')
        has_outbox = self.outbox_row('failed', age_minutes=90, n=5, target_person='p1')
        not_approved = self.approved_draft(6, target_person='p1')
        database.sql("update drafts set status = 'skipped' where id = %s", (not_approved,))
        cases = [
            (other_person, f'draft {other_person} is not addressed to p1'),
            (no_person, f'draft {no_person} is not addressed to p1'),
            (other_network, f'draft {other_network} is a linkedin draft, not an email'),
            (has_outbox, f'draft {has_outbox} has an outbox row'),
            (not_approved, f'draft {not_approved} is skipped, not approved'),
            (99999999, 'no such draft 99999999'),
            ('nope', 'no such draft nope'),
            ('12 34', 'no such draft 12 34'),
        ]
        self.unrecorded_row(1, person='p1')
        for draft_id, sentence in cases:
            with self.subTest(draft=draft_id):
                html = self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
                self.assertIn(sentence, html)
                self.assertIn('nothing was written', html)
                self.assertEqual(self.interactions(), [])
                self.assertEqual(database.sql('select * from ledger'), [])
                self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'flagged')
        self.assertEqual(self.draft_status(approved), 'approved')
        self.assertEqual(self.outbox_state(has_outbox), 'failed')
        self.assertEqual(self.draft_status(has_outbox), 'approved')

    def test_a_row_that_is_not_flagged_is_refused_and_the_draft_stays_approved(self):
        draft_id = self.approved_draft(target_person='p1')
        self.unrecorded_row(1, status='dismissed', person='p1')
        self.unrecorded_row(2, status='filed', person='p1')
        for row in ('unrec-1', 'unrec-2'):
            html = self.post(CONFIRM, {'id': row, 'draft': str(draft_id)})
            self.assertIn('not flagged', html)
        html = self.post(CONFIRM, {'id': 'nope', 'draft': str(draft_id)})
        self.assertIn('no unrecorded send nope', html)
        self.assertEqual(self.draft_status(draft_id), 'approved')
        self.assertEqual(self.interactions(), [])
        self.assertEqual(database.sql('select * from ledger'), [])
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'dismissed')
        self.assertEqual(self.status('unrecorded_sends', 'unrec-2'), 'filed')

    def test_an_unknown_person_is_refused_before_the_draft_is_touched(self):
        draft_id = self.approved_draft(target_person='p1')
        self.unrecorded_row(1, person='p1')
        html = self.post(CONFIRM, {'id': 'unrec-1', 'person': 'nobody', 'draft': str(draft_id)})
        self.assertIn('no such person nobody', html)
        self.untouched(draft_id)

    def test_a_second_confirm_is_refused_and_doubles_nothing(self):
        draft_id = self.approved_draft(target_person='p1')
        self.unrecorded_row(1, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
        html = self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
        self.assertIn('is filed, not flagged', html)
        self.assertEqual(len(self.interactions()), 1)
        self.assertEqual(len(database.sql('select * from ledger')), 1)

    def test_a_sent_draft_cannot_be_settled_a_second_time_by_another_row(self):
        draft_id = self.approved_draft(target_person='p1')
        self.unrecorded_row(1, person='p1')
        self.unrecorded_row(2, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
        html = self.post(CONFIRM, {'id': 'unrec-2', 'draft': str(draft_id)})
        self.assertIn(f'draft {draft_id} is sent, not approved', html)
        self.assertEqual(len(database.sql('select * from ledger')), 1)
        self.assertEqual(self.status('unrecorded_sends', 'unrec-2'), 'flagged')

    def test_the_send_pass_hand_out_no_longer_offers_the_draft_and_the_sent_pass_flags_nothing_again(self):
        try:
            from mailflow import send, sent
        except ImportError:
            self.skipTest('scout_mail is not importable here')
        draft_id = self.approved_draft(target_person='p1')
        with _db.connect(database.url) as conn:
            self.assertEqual([r['id'] for r in send.handout(conn)], [draft_id])
        self.unrecorded_row(1, person='p1')
        self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(draft_id)})
        line = {'id': 'unrec-1', 'message_id': '<m1@example.test>', 'to': ['to1@example.test'],
                'subject': 's', 'text': 'hand-written text', 'ts': '2026-12-01 11:00'}
        with _db.connect(database.url) as conn:
            self.assertEqual(send.handout(conn), [])
            # The row is `filed`, and not even the loose interaction under the row's id exists: the
            # Sent pass recognises the message by the draft's `sent_url` alone.
            self.assertEqual(
                database.sql("select 1 from interactions where id = 'unrec-1'"), []
            )
            with conn.cursor() as cursor:
                counts = sent.flag_unrecorded(cursor, [line])
        self.assertEqual((counts['flagged'], counts['already_known']), (0, 1))
        self.assertEqual(self.status('unrecorded_sends', 'unrec-1'), 'filed')

    def test_the_door_writes_what_mailflow_send_record_sent_writes(self):
        try:
            from mailflow import send
        except ImportError:
            self.skipTest('scout_mail is not importable here')
        message_time = datetime(2026, 12, 1, 11, 0, tzinfo=timezone.utc)
        for columns in (
            {'target_person': 'p1', 'campaign_id': True},
            {'target_person': 'p1', 'campaign_id': None, 'target_note': None, 'target_url': None},
            {'target_person': 'p1', 'kind': 'reply', 'body': 'b' * 300, 'target_note': None},
        ):
            with self.subTest(columns=columns):
                self.clear()
                database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'email')")
                campaign = database.sql("insert into campaigns (name) values ('c') returning id")[0]['id']
                columns = {'body': 'same body', 'target_note': 'same note', 'target_url': 'https://example.test/same',
                           **columns, 'campaign_id': campaign if columns.get('campaign_id') else None}
                by_hand = self.approved_draft(1, **columns)
                by_pass = self.approved_draft(2, **columns)
                self.unrecorded_row(1, person='p1')
                with _db.connect(database.url) as conn:
                    names = ('id', 'network', 'kind', 'target_person', 'target_url', 'target_note', 'body', 'campaign_id')
                    row = conn.execute(f'select {", ".join(names)} from drafts where id = %s', (by_pass,)).fetchone()
                    send.record_sent(conn, row, '<m1@example.test>', message_time)
                self.post(CONFIRM, {'id': 'unrec-1', 'draft': str(by_hand)})
                self.assertEqual(self.written(by_hand), self.written(by_pass))
                self.assertEqual(self.written(by_hand)['draft']['status'], 'sent')
                # The deliberate differences: `sent_at` is the message's, not the database's now().
                self.assertEqual(
                    database.sql("select sent_at at time zone 'UTC' as t from drafts where id = %s", (by_hand,))[0]['t'],
                    datetime(2026, 12, 1, 11, 0),
                )
                ledger = [{k: v for k, v in r.items() if k != 'id'} for r in database.sql('select * from ledger')]
                self.assertEqual(len(ledger), 2)
                self.assertEqual(ledger[0], ledger[1])

    def written(self, draft_id):
        """Every column a send's record wrote for `draft_id`, minus the keys that name the draft."""
        draft = database.sql('select status, sent_url, sent_at is not null as has_sent_at from drafts where id = %s',
                             (draft_id,))[0]
        interactions = database.sql('select * from interactions where draft_id = %s', (draft_id,))
        for row in interactions:
            self.assertEqual(row.pop('id'), f'em-20261201-d{draft_id}')
            row.pop('draft_id')
        return {'draft': draft, 'interactions': interactions}


class UnrecordedDraftHintTest(MailPageTestCase):
    def setUp(self):
        super().setUp()
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into people (id, name, network) values ('p2', 'Sam', 'linkedin')")

    def test_every_flagged_row_has_a_draft_field_and_the_candidates_name_only_eligible_drafts(self):
        eligible = self.approved_draft(1, target_person='p1')
        self.approved_draft(2, target_person='p2')
        self.approved_draft(3, network='linkedin', target_person='p1')
        sent = self.approved_draft(4, target_person='p1')
        database.sql("update drafts set status = 'sent' where id = %s", (sent,))
        self.outbox_row('failed', n=5, target_person='p1')
        self.unrecorded_row(1, person='p1')
        self.unrecorded_row(2)
        html = self.page()['html']
        self.assertEqual(html.count('name="draft"'), 2)
        self.assertEqual(html.count('approved drafts of p1: '), 1)
        self.assertIn(f'approved drafts of p1: {eligible}<', html)

    def test_no_candidate_person_means_no_hint_but_the_field_is_still_there(self):
        self.approved_draft(1, target_person='p1')
        self.unrecorded_row(1)
        html = self.page()['html']
        self.assertNotIn('approved drafts of', html)
        self.assertEqual(html.count('name="draft"'), 1)

    def test_the_hint_is_capped_per_row(self):
        for n in range(1, 9):
            self.approved_draft(n, target_person='p1')
        self.unrecorded_row(1, person='p1')
        html = self.page()['html']
        match = re.search(r'approved drafts of p1: ([0-9, ]+)<', html)
        self.assertIsNotNone(match)
        self.assertEqual(len(match.group(1).split(', ')), 5)

    def test_the_hint_adds_no_statement_per_row(self):
        counts = []
        for rows in (1, 30):
            self.clear()
            database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
            for n in range(rows):
                self.approved_draft(n, target_person='p1')
                self.unrecorded_row(n, person='p1')
            counts.append(self.page()['statements'])
        self.assertEqual(counts[0], counts[1])


class HeldReplyFormTest(MailPageTestCase):
    def test_only_an_eligible_held_reply_has_a_file_form_and_every_held_row_keeps_dismiss(self):
        self.held_reply(1)
        self.held_row(2, kind='auto_reply')
        self.held_row(3, kind='bounce', bounced=['gone@example.test'], permanent=True)
        self.held_reply(4, text='')
        self.held_reply(5, message_id=None)
        self.held_row(6, kind='reply', reason='no thread')
        html = self.page()['html']
        self.assertEqual(html.count(f'action="{CONFIRM_HELD}"'), 1)
        self.assertEqual(html.count(f'action="{DISMISS_HELD}"'), 6)
        self.assertEqual(html.count('name="id" value="held-1"'), 2)
        self.assertEqual(html.count('name="csrfmiddlewaretoken"'), 8)  # + the Pause form
        self.assertEqual(html.count('name="draft"'), 1)

    def test_one_exact_address_candidate_is_named_as_the_default_and_none_or_several_make_the_person_required(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into people (id, name, network) values ('p2', 'Sam', 'linkedin')")
        database.sql(
            "insert into contact_points (person, channel, address, status) values "
            "('p1', 'email', 'Pat@Example.test', 'bounced'), ('p2', 'linkedin', 'sam@example.test', 'active')"
        )
        self.held_reply(1, from_addr='pat@example.test')
        self.held_reply(2, from_addr='sam@example.test')
        self.held_reply(3, from_addr='patty@example.test')
        html = self.page()['html']
        self.assertEqual(html.count('Person (default p1)'), 1)
        self.assertEqual(html.count('Person id (required: no single candidate)'), 2)

    def test_the_candidate_matches_the_address_exactly_not_by_domain_or_substring(self):
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into contact_points (person, channel, address) values ('p1', 'email', 'pat@example.test')")
        self.held_reply(1, from_addr='xpat@example.test')
        self.held_reply(2, from_addr='pat@other.test')
        html = self.page()['html']
        self.assertNotIn('Person (default', html)
        self.assertEqual(html.count('Person id (required: no single candidate)'), 2)


class ConfirmHeldReplyTest(MailPageTestCase):
    def setUp(self):
        super().setUp()
        database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'linkedin')")
        database.sql("insert into people (id, name, network) values ('p2', 'Sam', 'linkedin')")
        self.campaign = database.sql("insert into campaigns (name) values ('Campaign one') returning id")[0]['id']

    def outgoing(self, draft_id, interaction_id='em-20261201-d1', ts='2026-12-01 09:00', campaign=None):
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person, draft_id, campaign_id)
               values (%s, %s, 'email', 'out', 'dm', 'p1', %s, %s)""",
            (interaction_id, ts, draft_id, campaign or self.campaign),
        )
        return interaction_id

    def test_confirm_files_one_in_interaction_under_the_rows_own_id_with_the_thread_and_campaign_of_the_draft(self):
        self.held_reply(1)
        draft = self.draft()
        self.outgoing(draft, 'out-late', ts='2026-12-02 09:00')
        first = self.outgoing(draft, 'out-early', ts='2026-12-01 09:00')
        html = self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1', 'draft': str(draft)})
        self.assertNotIn('class="error"', html)
        rows = [r for r in self.interactions() if r['direction'] == 'in']
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual((row['id'], row['direction'], row['network'], row['kind'], row['person']),
                         ('held-1', 'in', 'email', 'reply', 'p1'))
        self.assertEqual((row['ts'], row['text'], row['in_reply_to'], row['campaign_id']),
                         ('2026-12-01 10:00', 'reply text 1', first, self.campaign))
        self.assertIsNone(row['post_url'])
        self.assertIsNone(row['note'])
        self.assertIsNone(row['draft_id'])
        self.assertIsNone(row['addon'])
        self.assertEqual(self.status('mail_held', 'held-1'), 'filed')
        self.assertNotIn('subject 1', html)

    def test_without_a_draft_the_reply_has_no_thread_and_no_campaign(self):
        self.held_reply(1)
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p2'})
        row = self.interactions()[0]
        self.assertEqual((row['person'], row['in_reply_to'], row['campaign_id']), ('p2', None, None))
        self.assertEqual(self.status('mail_held', 'held-1'), 'filed')

    def test_a_blank_person_uses_the_single_exact_address_candidate(self):
        database.sql("insert into contact_points (person, channel, address) values ('p2', 'email', 'SAM@example.test')")
        self.held_reply(1, from_addr='sam@example.test')
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': '  '})
        self.assertEqual([r['person'] for r in self.interactions()], ['p2'])

    def test_a_blank_person_with_no_candidate_is_refused_with_nothing_written(self):
        self.held_reply(1)
        html = self.post(CONFIRM_HELD, {'id': 'held-1'})
        self.assertIn('name the person', html)
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')

    def test_a_named_person_overrides_the_candidate(self):
        database.sql("insert into contact_points (person, channel, address) values ('p2', 'email', 'sam@example.test')")
        self.held_reply(1, from_addr='sam@example.test')
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1'})
        self.assertEqual([r['person'] for r in self.interactions()], ['p1'])

    def test_a_missing_ts_is_the_current_utc_minute(self):
        self.held_reply(1, ts=None)
        script = (
            "import json\nfrom datetime import datetime, timezone\nimport django\ndjango.setup()\n"
            "from social.mail_queue import confirm_held_reply\n"
            "print(json.dumps(confirm_held_reply('held-1', 'p1', now=datetime(2026, 12, 23, 22, 45, 59, tzinfo=timezone.utc))))\n"
        )
        self.assertIsNone(self.probe(script))
        self.assertEqual(self.interactions()[0]['ts'], '2026-12-23 22:45')

    def test_a_second_confirm_is_refused_and_inserts_nothing_more(self):
        self.held_reply(1)
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1'})
        html = self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p2'})
        self.assertIn('is filed, not held', html)
        rows = self.interactions()
        self.assertEqual([(r['id'], r['person']) for r in rows], [('held-1', 'p1')])

    def test_a_dismissed_or_unknown_row_is_refused_and_inserts_nothing(self):
        self.held_reply(1, status='dismissed')
        self.assertIn('is dismissed, not held', self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1'}))
        self.assertIn('no held message nope', self.post(CONFIRM_HELD, {'id': 'nope', 'person': 'p1'}))
        self.assertIn('no held message', self.post(CONFIRM_HELD, {'person': 'p1'}))
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('mail_held', 'held-1'), 'dismissed')

    def test_an_unknown_person_is_refused_with_nothing_written(self):
        self.held_reply(1)
        html = self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'nobody'})
        self.assertIn('no such person nobody', html)
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')

    def test_a_row_that_is_not_a_reply_with_a_message_id_and_a_text_is_refused_with_nothing_written(self):
        self.held_row(1, kind='auto_reply', message_id='<a@example.test>', text='ooo')
        self.held_row(2, kind='bounce', message_id='<b@example.test>', text='gone')
        self.held_row(3, kind='sent', message_id='<s@example.test>', text='sent text')
        self.held_reply(4, text='')
        self.held_reply(5, text=None)
        self.held_reply(6, message_id=None)
        self.held_reply(7, message_id='  ')
        for n in range(1, 8):
            with self.subTest(row=n):
                html = self.post(CONFIRM_HELD, {'id': f'held-{n}', 'person': 'p1'})
                self.assertIn('is not a reply with a Message-ID and a text', html)
                self.assertEqual(self.status('mail_held', f'held-{n}'), 'held')
        self.assertEqual(self.interactions(), [])

    def test_an_unknown_draft_or_one_without_an_out_interaction_is_refused_with_nothing_written(self):
        self.held_reply(1)
        bare = self.draft()
        for value, expected in (
            ('999999', 'no such draft 999999'),
            ('abc', 'no such draft abc'),
            ('1' * 19, 'no such draft'),
            (str(bare), f'draft {bare} has no outgoing email filed yet'),
        ):
            with self.subTest(draft=value):
                html = self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1', 'draft': value})
                self.assertIn(expected, html)
        self.assertEqual(self.interactions(), [])
        self.assertEqual(self.status('mail_held', 'held-1'), 'held')

    def test_an_incoming_interaction_of_the_draft_is_not_a_thread_target(self):
        self.held_reply(1)
        draft = self.draft()
        database.sql(
            """insert into interactions (id, ts, network, direction, kind, person, draft_id)
               values ('in-only', '2026-12-01 09:00', 'email', 'in', 'reply', 'p1', %s)""",
            (draft,),
        )
        html = self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1', 'draft': str(draft)})
        self.assertIn('has no outgoing email filed yet', html)
        self.assertEqual([r['id'] for r in self.interactions()], ['in-only'])

    def test_a_pre_existing_interaction_with_the_same_id_stays_one_row_and_the_row_is_still_filed(self):
        self.held_reply(1)
        database.sql(
            "insert into interactions (id, ts, network, direction, kind, person) "
            "values ('held-1', '2026-11-01 09:00', 'email', 'in', 'reply', 'p2')"
        )
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1'})
        rows = self.interactions()
        self.assertEqual([(r['id'], r['person']) for r in rows], [('held-1', 'p2')])
        self.assertEqual(self.status('mail_held', 'held-1'), 'filed')

    def test_a_filed_row_is_not_held_again_by_the_pass_insert(self):
        self.held_reply(1)
        self.post(CONFIRM_HELD, {'id': 'held-1', 'person': 'p1'})
        database.sql(
            "insert into mail_held (id, kind, ts) values ('held-1', 'reply', 'x') on conflict (id) do nothing"
        )
        self.assertEqual(self.status('mail_held', 'held-1'), 'filed')

    def test_the_insert_and_the_lookup_are_the_ones_mailflow_inbox_uses(self):
        script = (
            "import json\n"
            "import django\n"
            "django.setup()\n"
            "from mailflow.inbox import INBOUND_INSERT as a, OUT_INTERACTION as c\n"
            "from social.mail_queue import INBOUND_INSERT as b, OUT_INTERACTION as d\n"
            "print(json.dumps([a == b, c == d]))\n"
        )
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        if result.returncode != 0 and 'scout_mail' in result.stderr:
            self.skipTest('scout_mail is not importable here')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [True, True])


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


PROBE_CONFIRM_AT = """
import json
import os
from datetime import datetime
import django
django.setup()
from social.mail_queue import outbox_confirm_sent
print(json.dumps(outbox_confirm_sent(os.environ['PROBE_DRAFT'], now=datetime.fromisoformat(os.environ['PROBE_NOW']))))
"""

NOW = '2026-12-23T22:45:30+00:00'


class OutboxConfirmSentTest(MailPageTestCase):
    def written(self, draft_id):
        """Every column the send's record wrote for `draft_id`, minus the keys that name the draft."""
        draft = database.sql(
            'select status, sent_url, sent_at is not null as has_sent_at from drafts where id = %s', (draft_id,)
        )[0]
        interactions = database.sql('select * from interactions where draft_id = %s', (draft_id,))
        for row in interactions:
            row.pop('id'), row.pop('draft_id')
        outbox = database.sql('select message_id, state, error from mail_outbox where draft_id = %s', (draft_id,))
        return {'draft': draft, 'interactions': interactions, 'outbox': outbox}

    def test_a_sending_and_a_failed_row_each_file_one_out_interaction_and_become_sent(self):
        for state, error in (('sending', None), ('failed', 'connection reset')):
            with self.subTest(state=state):
                self.clear()
                draft_id = self.outbox_row(state, age_minutes=120, message_id='<abc@scout.example>', error=error)
                html = self.post(OUTBOX_SENT, {'draft_id': draft_id})
                self.assertNotIn('nothing was written', html)
                self.assertEqual(self.draft_status(draft_id), 'sent')
                draft = database.sql('select sent_url, sent_at from drafts where id = %s', (draft_id,))[0]
                self.assertEqual(draft['sent_url'], 'mid:abc@scout.example')
                self.assertIsNotNone(draft['sent_at'])
                out = self.interactions()
                self.assertEqual(len(out), 1)
                self.assertEqual(out[0]['direction'], 'out')
                self.assertEqual(out[0]['draft_id'], draft_id)
                self.assertRegex(out[0]['id'], rf'^em-\d{{8}}-d{draft_id}$')
                self.assertEqual(out[0]['post_url'], 'mid:abc@scout.example')
                ledger = database.sql('select * from ledger')
                self.assertEqual([(r['network'], r['url']) for r in ledger], [('email', 'mid:abc@scout.example')])
                row = database.sql('select state, error from mail_outbox where draft_id = %s', (draft_id,))[0]
                self.assertEqual((row['state'], row['error']), ('sent', None))

    def test_a_second_confirm_is_refused_and_doubles_nothing(self):
        draft_id = self.outbox_row('failed')
        self.post(OUTBOX_SENT, {'draft_id': draft_id})
        html = self.post(OUTBOX_SENT, {'draft_id': draft_id})
        self.assertIn('is sent, not sending or failed', html)
        self.assertEqual(len(self.interactions()), 1)
        self.assertEqual(len(database.sql('select * from ledger')), 1)

    def test_a_draft_that_is_no_longer_approved_is_refused_and_nothing_is_written(self):
        draft_id = self.outbox_row('failed')
        database.sql("update drafts set status = 'skipped' where id = %s", (draft_id,))
        html = self.post(OUTBOX_SENT, {'draft_id': draft_id})
        self.assertIn('is skipped, not approved', html)
        self.assertEqual(self.outbox_state(draft_id), 'failed')
        self.assertEqual(self.draft_status(draft_id), 'skipped')
        self.assertEqual(self.interactions(), [])
        self.assertEqual(database.sql('select * from ledger'), [])

    def test_a_sent_row_a_young_sending_row_and_an_unknown_or_bad_draft_are_refused_and_untouched(self):
        sent = self.outbox_row('sent', age_minutes=120)
        young = self.outbox_row('sending', age_minutes=5)
        for draft_id in (sent, young, 99999999, 'nope', ''):
            with self.subTest(draft_id=draft_id):
                html = self.post(OUTBOX_SENT, {'draft_id': draft_id})
                self.assertIn('nothing was written', html)
        self.assertEqual(self.outbox_state(young), 'sending')
        self.assertEqual(self.draft_status(young), 'approved')
        self.assertEqual(self.interactions(), [])
        self.assertEqual(database.sql('select * from ledger'), [])
        self.assertIn('may still be in flight', self.post(OUTBOX_SENT, {'draft_id': young}))

    def test_a_pre_existing_interaction_with_the_same_id_stays_one_row_and_the_row_is_still_settled(self):
        draft_id = self.outbox_row('failed')
        database.sql(
            """insert into interactions (id, ts, network, direction, kind)
               values (%s, '2026-12-01 10:00', 'email', 'out', 'dm')""",
            (f'em-{datetime.now(timezone.utc):%Y%m%d}-d{draft_id}',),
        )
        self.post(OUTBOX_SENT, {'draft_id': draft_id})
        self.assertEqual(len(self.interactions()), 1)
        self.assertEqual(self.outbox_state(draft_id), 'sent')

    def test_the_door_writes_what_mailflow_send_record_sent_writes(self):
        try:
            from mailflow import send
        except ImportError:
            self.skipTest('scout_mail is not importable here')
        for columns in (
            {'target_person': 'p1', 'campaign_id': True},
            {'target_person': None, 'campaign_id': None, 'target_note': None, 'target_url': None},
            {'kind': 'reply', 'body': 'b' * 300, 'target_note': None},
        ):
            with self.subTest(columns=columns):
                self.clear()
                database.sql("insert into people (id, name, network) values ('p1', 'Pat', 'email')")
                campaign = database.sql("insert into campaigns (name) values ('c') returning id")[0]['id']
                columns = {**columns, 'campaign_id': campaign if columns.get('campaign_id') else None}  # True: use the campaign
                by_hand = self.outbox_row('failed', age_minutes=90, message_id='<same@scout.example>', **columns)
                by_pass = self.outbox_row('failed', age_minutes=90, message_id='<same@scout.example>', **columns)
                with _db.connect(database.url) as conn:
                    names = ('id', 'network', 'kind', 'target_person', 'target_url', 'target_note', 'body', 'campaign_id')
                    row = conn.execute(f'select {", ".join(names)} from drafts where id = %s', (by_pass,)).fetchone()
                    send.record_sent(conn, row, '<same@scout.example>', datetime.fromisoformat(NOW))
                result = run_probe(
                    PROBE_CONFIRM_AT, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET,
                    PROBE_DRAFT=str(by_hand), PROBE_NOW=NOW,
                )
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertEqual(json.loads(result.stdout), None)
                self.assertEqual(self.written(by_hand), self.written(by_pass))
                self.assertEqual(self.written(by_hand)['draft']['status'], 'sent')
                ledger = [{k: v for k, v in r.items() if k != 'id'} for r in database.sql('select * from ledger')]
                self.assertEqual(len(ledger), 2)
                self.assertEqual(ledger[0], ledger[1])

    def test_the_sent_url_helper_is_the_one_mailflow_send_uses(self):
        script = (
            "import json\n"
            "import django\n"
            "django.setup()\n"
            "from mailflow.send import mail_sent_url\n"
            "from social.mail_queue import _sent_url\n"
            "texts = ['<a@b.c>', ' <a@b.c> ', 'a@b.c', '<a@b.c']\n"
            "print(json.dumps([_sent_url(t) == mail_sent_url(t) for t in texts]))\n"
        )
        result = run_probe(script, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
        if result.returncode != 0 and 'scout_mail' in result.stderr:
            self.skipTest('scout_mail is not importable here')
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(result.stdout), [True] * 4)


class OutboxReleaseTest(MailPageTestCase):
    def test_a_failed_row_and_an_aged_sending_row_are_deleted_and_the_draft_stays_approved(self):
        for state, age in (('failed', 0), ('sending', 31), ('sending', 600)):
            with self.subTest(state=state, age=age):
                self.clear()
                draft_id = self.outbox_row(state, age_minutes=age)
                html = self.post(OUTBOX_RELEASE, {'draft_id': draft_id})
                self.assertNotIn('nothing was written', html)
                self.assertIsNone(self.outbox_state(draft_id))
                self.assertEqual(self.draft_status(draft_id), 'approved')
                self.assertEqual(self.interactions(), [])

    def test_a_young_sending_row_a_sent_row_and_an_unknown_draft_are_refused_and_untouched(self):
        young = self.outbox_row('sending', age_minutes=29)
        sent = self.outbox_row('sent', age_minutes=600)
        for draft_id in (young, sent, 99999999, 'nope', ''):
            with self.subTest(draft_id=draft_id):
                self.assertIn('nothing was written', self.post(OUTBOX_RELEASE, {'draft_id': draft_id}))
        self.assertEqual(self.outbox_state(young), 'sending')
        self.assertEqual(self.outbox_state(sent), 'sent')
        self.assertIn('may still be in flight', self.post(OUTBOX_RELEASE, {'draft_id': young}))

    def test_after_a_release_the_send_pass_hand_out_offers_the_draft_again(self):
        try:
            from mailflow import send
        except ImportError:
            self.skipTest('scout_mail is not importable here')
        draft_id = self.outbox_row('failed', age_minutes=60)
        with _db.connect(database.url) as conn:
            self.assertEqual([r['id'] for r in send.handout(conn)], [])
            self.post(OUTBOX_RELEASE, {'draft_id': draft_id})
            self.assertEqual([r['id'] for r in send.handout(conn)], [draft_id])


class OutboxPageTest(MailPageTestCase):
    def test_a_settleable_row_has_both_forms_and_the_release_button_asks_first(self):
        failed = self.outbox_row('failed')
        aged = self.outbox_row('sending', age_minutes=45)
        html = self.page()['html']
        self.assertEqual(html.count(f'action="{OUTBOX_SENT}"'), 2)
        self.assertEqual(html.count(f'action="{OUTBOX_RELEASE}"'), 2)
        self.assertIn(f'name="draft_id" value="{failed}"', html)
        self.assertIn(f'name="draft_id" value="{aged}"', html)
        self.assertEqual(html.count('onclick="return confirm('), 2)
        self.assertIn('Check the Sent folder first', html)

    def test_a_young_sending_row_has_no_form_and_says_why(self):
        self.outbox_row('sending', age_minutes=3)
        html = self.page()['html']
        self.assertNotIn(f'action="{OUTBOX_SENT}"', html)
        self.assertNotIn(f'action="{OUTBOX_RELEASE}"', html)
        self.assertIn('may still have this message in flight', html)
        self.assertIn('under 30 minutes', html)


class SendPauseTest(MailPageTestCase):
    def row(self):
        rows = database.sql('select paused, reason, paused_at from mail_send_pause')
        return rows[0] if rows else None

    def test_no_row_is_not_paused_and_the_card_offers_pause_with_a_reason_box_and_a_csrf_form(self):
        self.assertIsNone(self.row())
        html = self.page()['html']
        self.assertIn('data-send-state="active"', html)
        self.assertEqual(html.count(f'action="{SEND_PAUSE}"'), 1)
        self.assertEqual(html.count(f'action="{SEND_RESUME}"'), 0)
        self.assertIn('name="reason"', html)
        form = html[html.index(f'action="{SEND_PAUSE}"'):]
        self.assertIn('name="csrfmiddlewaretoken"', form[:form.index('</form>')])
        self.assertNotIn('Sending is paused since', html)

    def test_the_card_says_the_pass_also_needs_the_worker_switch_and_that_inbox_and_sent_keep_running(self):
        html = self.page()['html']
        self.assertIn('SCOUT_MAIL_SEND_ENABLED=true', html)
        self.assertIn('cannot read', html)
        self.assertIn('inbox and Sent passes keep running', html)

    def test_pause_stores_the_stripped_reason_and_the_stamp_and_the_card_shows_them_with_resume(self):
        html = self.post(SEND_PAUSE, {'reason': '  relay maintenance  '})
        row = self.row()
        self.assertEqual((row['paused'], row['reason']), (True, 'relay maintenance'))
        self.assertIsNotNone(row['paused_at'])
        self.assertIn('data-send-state="paused"', html)
        self.assertIn('Sending is paused since', html)
        self.assertIn('relay maintenance', html)
        self.assertEqual(html.count(f'action="{SEND_RESUME}"'), 1)
        self.assertEqual(html.count(f'action="{SEND_PAUSE}"'), 0)

    def test_a_blank_or_missing_reason_is_stored_as_null_not_an_empty_string(self):
        self.post(SEND_PAUSE, {'reason': '   '})
        self.assertIsNone(self.row()['reason'])
        self.post(SEND_RESUME, {})
        self.post(SEND_PAUSE, {})
        self.assertEqual((self.row()['paused'], self.row()['reason']), (True, None))

    def test_pausing_when_already_paused_is_refused_and_keeps_the_first_reason_and_stamp(self):
        self.post(SEND_PAUSE, {'reason': 'first'})
        first = self.row()
        html = self.post(SEND_PAUSE, {'reason': 'second'})
        self.assertIn('sending is already paused', html)
        self.assertEqual(self.row(), first)

    def test_resume_clears_the_reason_and_the_stamp_and_the_switch_can_be_paused_again(self):
        self.post(SEND_PAUSE, {'reason': 'first'})
        html = self.post(SEND_RESUME, {})
        self.assertEqual(self.row(), {'paused': False, 'reason': None, 'paused_at': None})
        self.assertIn('data-send-state="active"', html)
        self.assertNotIn('sending is not paused', html)
        self.post(SEND_PAUSE, {'reason': 'again'})
        self.assertEqual((self.row()['paused'], self.row()['reason']), (True, 'again'))

    def test_resuming_when_not_paused_is_refused_with_no_row_and_with_a_resumed_row(self):
        self.assertIn('sending is not paused', self.post(SEND_RESUME, {}))
        self.assertIsNone(self.row())
        self.post(SEND_PAUSE, {})
        self.post(SEND_RESUME, {})
        self.assertIn('sending is not paused', self.post(SEND_RESUME, {}))
        self.assertEqual(self.row()['paused'], False)

    def test_the_reason_is_escaped_and_cut_to_one_line(self):
        self.post(SEND_PAUSE, {'reason': '<script>alert(1)</script>\nsecond line'})
        html = self.page()['html']
        self.assertNotIn('<script>alert(1)</script>', html)
        self.assertIn('&lt;script&gt;alert(1)&lt;/script&gt; second line', html)

    def test_a_paused_page_keeps_every_anchor_a_path_and_the_worker_side_reads_the_same_row(self):
        try:
            from mailflow import send
        except ImportError:
            self.skipTest('scout_mail is not importable here')
        html = self.post(SEND_PAUSE, {'reason': 'x'})
        for href in re.findall(r'<a\b[^>]*\bhref="([^"]*)"', html):
            self.assertTrue(href.startswith('/'), href)
        with _db.connect(database.url) as conn:
            self.assertTrue(send.is_paused(conn))
            self.post(SEND_RESUME, {})
            self.assertFalse(send.is_paused(conn))
