"""The scheduled inbox pass (`mailflow` + the `scout.mail.inbox` task) against a scratch database.

Pinned here:

  1. `schema.sql` applied twice leaves one `mail_cursors` and one `mail_held`;
  2. a sent email draft and a fake-IMAP reply that names it in In-Reply-To become one inbound
     interaction (in_reply_to the out-interaction, campaign copied, person set, the id
     `replies.reply_id` computes); a second pass, or a rerun with the cursor wound back, adds
     nothing;
  3. what cannot be filed (unmatched, ambiguous, bounce, auto-reply) is held, not filed, and
     unrelated mail is neither; a permanent bounce also moves the matching `active` email contact
     point to `bounced` in the same transaction (a delayed one, `opted_out`, `bounced` and an
     unknown address change nothing);
  4. no cursor and no start date means no fetch at all (`needs_start`); with the date the first pass
     proceeds and never leaves the cursor at 0; a changed UIDVALIDITY records an error and touches
     nothing; a failed write leaves the cursor where it was;
  5. the Message-ID form that is compared (`<id>`) against the stored `drafts.sent_url`
     (`mid:id`);
  6. the task is periodic and locked, and `jobs_worker --once` runs it to `succeeded`.

The database examples use a scratch database from `tests/_db.py` and skip honestly when no
Postgres is reachable. The IMAP server is `mail/tests/fake_imap.py`, loaded by path because
`mail/tests` is itself a package named `tests`.
"""

import datetime
import importlib.util
import os
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, probe_env, run_probe

from mailflow import inbox  # noqa: E402  (also puts mail/ on sys.path)
from scout_mail.replies import reply_id  # noqa: E402

SCRATCH_DB = f'scout_django_mailflow_test_{os.getpid()}'


def _load_fake_imap():
    path = _db.REPO_ROOT / 'mail' / 'tests' / 'fake_imap.py'
    spec = importlib.util.spec_from_file_location('scout_mail_fake_imap', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FakeImapServer = _load_fake_imap().FakeImapServer

SENT_URL = 'mid:sent-1@scout.example'
SENT_ID = '<sent-1@scout.example>'


def mail(headers, body='Thanks!'):
    """A raw message with CRLF line endings."""
    text = '\n'.join('%s: %s' % pair for pair in headers) + '\n\n' + body + '\n'
    return text.replace('\n', '\r\n').encode('utf-8')


def reply(message_id='<r1@example.net>', in_reply_to=SENT_ID, body='Thanks, yes please.'):
    headers = [
        ('From', 'Alice <alice@example.net>'),
        ('To', 'scout@example.org'),
        ('Subject', 'Re: Hello'),
        ('Date', 'Tue, 01 Dec 2026 10:15:00 +0000'),
        ('Message-ID', message_id),
    ]
    if in_reply_to:
        headers.append(('In-Reply-To', in_reply_to))
    return mail(headers, body)


def auto_reply():
    return mail(
        [
            ('From', 'carol@example.net'),
            ('Subject', 'Out of office'),
            ('Message-ID', '<a1@example.net>'),
            ('Auto-Submitted', 'auto-replied'),
            ('In-Reply-To', SENT_ID),
        ],
        'Away.',
    )


def unrelated():
    return mail([('From', 'spam@elsewhere.example'), ('Subject', 'Buy'), ('Message-ID', '<u1@elsewhere.example>')], 'hi')


def bounce(action='failed', status='5.1.1'):
    return (
        'From: MAILER-DAEMON@y.example\r\nSubject: Undelivered Mail Returned to Sender\r\n'
        'Message-ID: <b1@y.example>\r\nMIME-Version: 1.0\r\n'
        'Content-Type: multipart/report; report-type=delivery-status; boundary="BB"\r\n\r\n'
        '--BB\r\nContent-Type: text/plain\r\n\r\nCould not deliver.\r\n'
        '--BB\r\nContent-Type: message/delivery-status\r\n\r\n'
        'Reporting-MTA: dns; y.example\r\n\r\n'
        'Final-Recipient: rfc822; bob@y.example\r\nAction: %s\r\nStatus: %s\r\n'
        '--BB\r\nContent-Type: message/rfc822\r\n\r\n'
        'Message-ID: %s\r\nFrom: scout@example.org\r\nTo: bob@y.example\r\nSubject: Hello\r\n\r\nbody\r\n'
        '--BB--\r\n' % (action, status, SENT_ID)
    ).encode('utf-8')


class DatabaseTestCase(unittest.TestCase):
    """A fresh scratch database per example, with one sent email draft in it."""

    def setUp(self):
        self.database = _db.scratch_database(SCRATCH_DB)
        if self.database is None:
            self.skipTest(_db.NO_DATABASE)
        self.addCleanup(self.database.drop)
        env_file = tempfile.NamedTemporaryFile('w', suffix='.env', delete=False)
        env_file.close()
        self.addCleanup(os.unlink, env_file.name)
        self.env_file = env_file.name
        self.conn = _db.connect(self.database.url)
        self.addCleanup(self.conn.close)

    def seed_sent_draft(self, sent_url=SENT_URL, person='p-alice', network='email'):
        """A campaign, a person and an email draft sent as `sent_url`, with its out-interaction."""
        self.conn.execute("insert into people (id, name, network) values (%s, 'Alice', 'email') on conflict do nothing", (person,))
        campaign = self.conn.execute(
            "insert into campaigns (name) values ('c1') on conflict (name) do update set name = excluded.name returning id"
        ).fetchone()['id']
        draft = self.conn.execute(
            "insert into drafts (network, kind, status, target_person, body, campaign_id, sent_at, sent_url) "
            "values (%s, 'dm', 'sent', %s, 'Hello there', %s, now(), %s) returning id",
            (network, person, campaign, sent_url),
        ).fetchone()['id']
        out_id = 'em-20261201-d%d' % draft
        self.conn.execute(
            "insert into interactions (id, ts, network, direction, kind, person, post_url, text, draft_id, campaign_id) "
            "values (%s, '2026-12-01 09:00', %s, 'out', 'dm', %s, %s, 'Hello there', %s, %s)",
            (out_id, network, person, sent_url, draft, campaign),
        )
        return {'draft': draft, 'out_id': out_id, 'campaign': campaign, 'person': person}

    def environ(self, server, since='2026-12-01', **extra):
        values = {
            'SCOUT_ENV_FILE': self.env_file,
            'SCOUT_IMAP_HOST': '127.0.0.1',
            'SCOUT_IMAP_PORT': str(server.port),
            'SCOUT_IMAP_SECURITY': 'none',
            'SCOUT_IMAP_USER': 'scout',
            'SCOUT_IMAP_PASSWORD': 'secret',
        }
        if since:
            values['SCOUT_MAIL_START_SINCE'] = since
        values.update(extra)
        return values

    def server(self, messages, dates=None, **kwargs):
        # Every message arrived on 2026-12-02 unless the example says otherwise.
        dates = dates or {uid: datetime.date(2026, 12, 2) for uid in messages}
        server = FakeImapServer(messages=messages, dates=dates, **kwargs)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def run_pass(self, server, **kwargs):
        return inbox.run_inbox_pass(self.conn, self.environ(server, **kwargs.pop('env', {})), **kwargs)

    def rows(self, text, params=()):
        return self.conn.execute(text, params).fetchall()

    def cursor_row(self):
        rows = self.rows('select * from mail_cursors')
        return rows[0] if rows else None

    def inbound(self):
        return self.rows("select * from interactions where direction = 'in' order by id")

    def held(self):
        return self.rows('select * from mail_held order by id')


class SchemaTest(DatabaseTestCase):
    def test_applying_schema_sql_twice_leaves_one_mail_cursors_and_one_mail_held(self):
        self.conn.execute(_db.SCHEMA_SQL.read_text(encoding='utf-8'))
        tables = self.database.tables()
        self.assertEqual(tables.count('mail_cursors'), 1)
        self.assertEqual(tables.count('mail_held'), 1)

    def test_mail_held_status_is_limited_to_the_three_values(self):
        import psycopg

        self.conn.execute("insert into mail_held (id, kind) values ('h1', 'reply')")
        self.assertEqual(self.held()[0]['status'], 'held')
        for status in ('dismissed', 'filed'):
            self.conn.execute('update mail_held set status = %s', (status,))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("update mail_held set status = 'lost'")


class SentRecordsTest(DatabaseTestCase):
    def test_a_stored_mid_url_becomes_the_bracketed_message_id_match_thread_compares(self):
        self.assertEqual(inbox.message_id_of('mid:abc@x.example'), '<abc@x.example>')
        self.assertEqual(inbox.message_id_of('mid:<abc@x.example>'), '<abc@x.example>')
        self.assertIsNone(inbox.message_id_of('mid:'))
        self.assertIsNone(inbox.message_id_of('https://example.com/post'))
        self.assertIsNone(inbox.message_id_of(None))

    def test_only_sent_email_drafts_with_a_mid_url_are_records_and_to_is_empty(self):
        seeded = self.seed_sent_draft()
        self.conn.execute(
            "insert into drafts (network, kind, status, body, sent_url) values ('email', 'dm', 'approved', 'x', 'mid:nope@x')"
        )
        self.conn.execute(
            "insert into drafts (network, kind, status, body, sent_url) values ('linkedin', 'dm', 'sent', 'x', 'mid:li@x')"
        )
        self.conn.execute(
            "insert into drafts (network, kind, status, body, sent_url) values ('email', 'dm', 'sent', 'x', 'https://e.example/1')"
        )
        with self.conn.cursor() as cursor:
            records = inbox.sent_records(cursor)
        self.assertEqual(len(records), 1)
        record = records[0]
        self.assertEqual(record.thread, seeded['draft'])
        self.assertEqual(record.message_id, SENT_ID)
        self.assertEqual(record.to, [])
        self.assertEqual(
            record.ledger,
            {'network': 'email', 'draft': str(seeded['draft']), 'person': 'p-alice'},
        )


class FilingTest(DatabaseTestCase):
    def test_a_reply_to_a_sent_draft_is_filed_as_one_inbound_interaction(self):
        seeded = self.seed_sent_draft()
        server = self.server({1: reply()})
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['filed'], result['held']), ('ok', 1, 0))
        rows = self.inbound()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['direction'], 'in')
        self.assertEqual(row['kind'], 'reply')
        self.assertEqual(row['network'], 'email')
        self.assertEqual(row['in_reply_to'], seeded['out_id'])
        self.assertEqual(row['campaign_id'], seeded['campaign'])
        self.assertEqual(row['person'], 'p-alice')
        self.assertIsNone(row['draft_id'])
        self.assertIsNone(row['addon'])
        self.assertEqual(row['text'], 'Thanks, yes please.')
        self.assertEqual(row['ts'], '2026-12-01 10:15')
        self.assertEqual(self.held(), [])
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_the_stored_id_is_the_one_scout_mail_computes_for_the_message_id(self):
        self.seed_sent_draft()
        self.run_pass(self.server({1: reply()}))
        self.assertEqual(self.inbound()[0]['id'], reply_id('<r1@example.net>'))

    def test_a_reply_that_only_lists_the_message_id_in_references_is_filed(self):
        seeded = self.seed_sent_draft()
        raw = mail(
            [
                ('From', 'alice@example.net'),
                ('Subject', 'Re: Hello'),
                ('Message-ID', '<r2@example.net>'),
                ('References', '<root@x.example> %s' % SENT_ID),
            ],
            'Via references.',
        )
        self.run_pass(self.server({1: raw}))
        self.assertEqual([r['in_reply_to'] for r in self.inbound()], [seeded['out_id']])

    def test_a_second_pass_changes_nothing_and_the_cursor_stays(self):
        self.seed_sent_draft()
        server = self.server({1: reply()})
        self.run_pass(server)
        before = self.cursor_row()
        again = self.run_pass(server)
        after = self.cursor_row()
        self.assertEqual((again['status'], again['filed'], again['held']), ('ok', 0, 0))
        self.assertEqual(len(self.inbound()), 1)
        self.assertEqual((after['uidvalidity'], after['after_uid']), (before['uidvalidity'], before['after_uid']))

    def test_a_rerun_with_the_cursor_wound_back_stores_nothing_twice(self):
        self.seed_sent_draft()
        server = self.server({1: reply(), 2: auto_reply()})
        self.run_pass(server)
        self.conn.execute('update mail_cursors set after_uid = 0')
        result = self.run_pass(server)
        self.assertEqual(result['status'], 'ok')
        self.assertEqual(len(self.inbound()), 1)
        self.assertEqual(len(self.held()), 1)
        self.assertEqual(self.cursor_row()['after_uid'], 2)

    def test_the_earliest_out_interaction_of_the_draft_is_the_one_replied_to(self):
        seeded = self.seed_sent_draft()
        self.conn.execute(
            "insert into interactions (id, ts, network, direction, kind, person, text, draft_id) "
            "values ('em-zz-later', '2026-12-05 09:00', 'email', 'out', 'dm', 'p-alice', 'again', %s)",
            (seeded['draft'],),
        )
        self.run_pass(self.server({1: reply()}))
        self.assertEqual(self.inbound()[0]['in_reply_to'], seeded['out_id'])

    def test_a_reply_whose_draft_has_no_out_interaction_is_held_not_dropped(self):
        seeded = self.seed_sent_draft()
        self.conn.execute('delete from interactions where id = %s', (seeded['out_id'],))
        result = self.run_pass(self.server({1: reply()}))
        self.assertEqual((result['filed'], result['held']), (0, 1))
        self.assertEqual(self.inbound(), [])
        self.assertEqual(self.held()[0]['reason'], 'no out-interaction')
        self.assertEqual(self.cursor_row()['after_uid'], 1)


class HoldingTest(DatabaseTestCase):
    def test_an_unmatched_reply_is_held_with_its_fields_and_not_filed(self):
        self.seed_sent_draft()
        stranger = reply(message_id='<str@example.net>', in_reply_to='<nobody@scout.example>')
        result = self.run_pass(self.server({1: stranger}))
        self.assertEqual((result['filed'], result['held']), (0, 1))
        self.assertEqual(self.inbound(), [])
        held = self.held()[0]
        self.assertEqual(held['id'], reply_id('<str@example.net>'))
        self.assertEqual((held['kind'], held['status'], held['reason']), ('reply', 'held', 'no thread'))
        self.assertEqual((held['message_id'], held['from_addr'], held['subject']), ('<str@example.net>', 'alice@example.net', 'Re: Hello'))
        self.assertEqual((held['text'], held['ts']), ('Thanks, yes please.', '2026-12-01 10:15'))
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_an_ambiguous_reply_is_held_and_no_interaction_is_written(self):
        self.seed_sent_draft()
        self.seed_sent_draft()  # a second draft recorded under the same Message-ID
        result = self.run_pass(self.server({1: reply()}))
        self.assertEqual((result['filed'], result['held']), (0, 1))
        self.assertEqual(self.inbound(), [])
        self.assertEqual(self.held()[0]['reason'], 'ambiguous thread')

    def contact(self, address='bob@y.example', status='active', reason=None):
        self.conn.execute(
            "insert into contact_points (person, channel, address, status, status_reason) values ('p-alice', 'email', %s, %s, %s)",
            (address, status, reason),
        )

    def contact_points(self):
        return self.rows('select address, status, status_reason from contact_points order by id')

    def test_a_permanent_bounce_is_held_and_suppresses_the_matching_contact_point(self):
        self.seed_sent_draft()
        self.contact()
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual((result['filed'], result['held'], result['suppressed']), (0, 1, 1))
        held = self.held()[0]
        self.assertEqual(held['kind'], 'bounce')
        self.assertEqual(held['status'], 'held')
        self.assertEqual(held['bounced'], ['bob@y.example'])
        self.assertIs(held['permanent'], True)
        self.assertEqual(self.inbound(), [])
        self.assertEqual(
            self.contact_points(),
            [{'address': 'bob@y.example', 'status': 'bounced', 'status_reason': 'permanent bounce recorded by scout_mail sync'}],
        )

    def test_a_contact_point_stored_in_mixed_case_is_matched_case_insensitively(self):
        self.seed_sent_draft()
        self.contact(address='Bob@Y.Example')
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual(result['suppressed'], 1)
        self.assertEqual([c['status'] for c in self.contact_points()], ['bounced'])

    def test_an_opted_out_contact_point_stays_opted_out(self):
        self.seed_sent_draft()
        self.contact(status='opted_out', reason='asked to stop')
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual((result['held'], result['suppressed']), (1, 0))
        self.assertEqual(self.contact_points(), [{'address': 'bob@y.example', 'status': 'opted_out', 'status_reason': 'asked to stop'}])

    def test_an_already_bounced_contact_point_keeps_its_reason(self):
        self.seed_sent_draft()
        self.contact(status='bounced', reason='hand-marked')
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual((result['held'], result['suppressed']), (1, 0))
        self.assertEqual(self.contact_points(), [{'address': 'bob@y.example', 'status': 'bounced', 'status_reason': 'hand-marked'}])

    def test_a_bounce_for_an_address_with_no_contact_point_creates_none_and_is_still_held(self):
        self.seed_sent_draft()
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual((result['held'], result['suppressed']), (1, 0))
        self.assertEqual(self.contact_points(), [])
        self.assertEqual(self.held()[0]['kind'], 'bounce')

    def test_only_the_email_channel_is_suppressed(self):
        self.seed_sent_draft()
        self.conn.execute("insert into channels (name, label) values ('phone', 'Phone') on conflict do nothing")
        self.conn.execute("insert into contact_points (person, channel, address) values ('p-alice', 'phone', 'bob@y.example')")
        result = self.run_pass(self.server({1: bounce()}))
        self.assertEqual(result['suppressed'], 0)
        self.assertEqual([c['status'] for c in self.contact_points()], ['active'])

    def test_a_delayed_bounce_is_held_and_leaves_the_contact_point_active(self):
        self.seed_sent_draft()
        self.contact()
        result = self.run_pass(self.server({1: bounce(action='delayed', status='4.4.1')}))
        self.assertEqual((result['held'], result['suppressed']), (1, 0))
        held = self.held()[0]
        self.assertEqual(held['kind'], 'bounce')
        self.assertIsNot(held['permanent'], True)
        self.assertEqual([c['status'] for c in self.contact_points()], ['active'])

    def test_a_second_pass_and_a_rerun_from_a_wound_back_cursor_change_nothing(self):
        self.seed_sent_draft()
        self.contact()
        server = self.server({1: bounce()})
        self.run_pass(server)
        after_first = (self.contact_points(), self.held())
        second = self.run_pass(server)
        self.assertEqual((second['held'], second['suppressed']), (0, 0))
        self.conn.execute('update mail_cursors set after_uid = 0')
        rerun = self.run_pass(server)
        self.assertEqual((rerun['held'], rerun['suppressed']), (0, 0))
        self.assertEqual((self.contact_points(), self.held()), after_first)

    def test_an_auto_reply_is_held_and_is_not_an_inbound_row(self):
        self.seed_sent_draft()
        result = self.run_pass(self.server({1: auto_reply()}))
        self.assertEqual((result['filed'], result['held']), (0, 1))
        self.assertEqual(self.inbound(), [])
        held = self.held()[0]
        self.assertEqual(held['kind'], 'auto_reply')
        self.assertTrue(held['reason'].startswith('auto-reply'))

    def test_unrelated_mail_is_neither_filed_nor_held_but_the_cursor_passes_it(self):
        self.seed_sent_draft()
        result = self.run_pass(self.server({1: unrelated()}))
        self.assertEqual((result['filed'], result['held']), (0, 0))
        self.assertEqual((self.inbound(), self.held()), ([], []))
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_a_message_without_a_message_id_is_held_under_a_stable_id(self):
        self.seed_sent_draft()
        raw = mail([('From', 'x@example.net'), ('Subject', 'Re'), ('In-Reply-To', '<nobody@scout.example>')], 'hi')
        server = self.server({1: raw})
        self.run_pass(server)
        self.conn.execute('update mail_cursors set after_uid = 0')
        self.run_pass(server)
        held = self.held()
        self.assertEqual(len(held), 1)
        self.assertTrue(held[0]['id'].startswith('mail-nomid-'))


class CursorTest(DatabaseTestCase):
    def test_no_cursor_and_no_start_date_fetches_nothing(self):
        self.seed_sent_draft()
        server = self.server({1: reply()})
        result = self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': ''})
        self.assertEqual(result['status'], 'needs_start')
        self.assertEqual(server.sessions, [], 'the server must not have seen a connection')
        row = self.cursor_row()
        self.assertEqual((row['last_status'], row['uidvalidity'], row['after_uid']), ('needs_start', None, None))
        self.assertIn('SCOUT_MAIL_START_SINCE', row['last_error'])
        self.assertEqual((self.inbound(), self.held()), ([], []))

    def test_a_status_only_row_is_not_a_cursor_so_the_start_date_is_still_needed(self):
        server = self.server({1: reply()})
        self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': ''})
        again = self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': ''})
        self.assertEqual(again['status'], 'needs_start')
        self.assertEqual(server.sessions, [])

    def test_with_the_start_date_the_first_pass_proceeds_from_that_day(self):
        self.seed_sent_draft()
        old = datetime.date(2026, 11, 1)
        server = self.server({1: reply(message_id='<old@example.net>'), 2: reply()}, dates={1: old, 2: datetime.date(2026, 12, 2)})
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['filed']), ('ok', 1))
        self.assertEqual([r['id'] for r in self.inbound()], [reply_id('<r1@example.net>')])
        row = self.cursor_row()
        self.assertEqual((row['uidvalidity'], row['after_uid'], row['last_status']), (7, 2, 'ok'))

    def test_a_start_date_that_matches_nothing_never_leaves_the_cursor_at_zero(self):
        self.seed_sent_draft()
        server = self.server({1: reply(), 2: auto_reply()}, dates={1: datetime.date(2026, 1, 1), 2: datetime.date(2026, 1, 2)})
        result = self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': '2026-12-20'})
        self.assertEqual((result['status'], result['filed'], result['held']), ('ok', 0, 0))
        row = self.cursor_row()
        self.assertEqual(row['after_uid'], 2)
        self.assertEqual((self.inbound(), self.held()), ([], []))

    def test_the_start_date_is_used_on_the_first_pass_only(self):
        self.seed_sent_draft()
        server = self.server({1: reply()})
        self.run_pass(server)
        server.messages[2] = reply(message_id='<r3@example.net>')
        server.dates[2] = datetime.date(2026, 1, 1)  # older than the start date: still read, the cursor rules
        self.run_pass(server)
        self.assertEqual(self.cursor_row()['after_uid'], 2)

    def test_a_bad_start_date_is_a_config_error_and_nothing_is_fetched(self):
        server = self.server({1: reply()})
        result = self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': 'yesterday'})
        self.assertEqual(result['status'], 'config_error')
        self.assertEqual(server.sessions, [])

    def test_a_changed_uidvalidity_records_an_error_and_touches_nothing(self):
        self.seed_sent_draft()
        server = self.server({1: reply()})
        self.run_pass(server)
        before = self.cursor_row()
        interactions = self.rows('select id from interactions order by id')
        server.uidvalidity = 99
        server.messages[2] = auto_reply()
        result = self.run_pass(server)
        after = self.cursor_row()
        self.assertEqual(result['status'], 'uidvalidity_changed')
        self.assertEqual((after['uidvalidity'], after['after_uid']), (before['uidvalidity'], before['after_uid']))
        self.assertEqual(after['last_status'], 'uidvalidity_changed')
        self.assertIn('UIDVALIDITY changed', after['last_error'])
        self.assertEqual(self.rows('select id from interactions order by id'), interactions)
        self.assertEqual(self.held(), [])

    def test_a_failed_login_is_recorded_with_the_password_scrubbed_and_the_cursor_stays(self):
        self.seed_sent_draft()
        server = self.server({1: reply()}, echo_password=True)
        result = self.run_pass(server, env={'SCOUT_IMAP_PASSWORD': 'wrong-secret-9'})
        self.assertEqual(result['status'], 'fetch_error')
        row = self.cursor_row()
        self.assertEqual((row['last_status'], row['after_uid']), ('fetch_error', None))
        self.assertNotIn('wrong-secret-9', row['last_error'])

    def test_a_failing_token_command_records_a_fetch_error_and_the_cursor_stays(self):
        self.seed_sent_draft()
        server = self.server({1: reply()}, token='tok')
        self.run_pass(server, env={'SCOUT_IMAP_PASSWORD': '', 'SCOUT_IMAP_TOKEN_COMMAND': '%s -c "print(\'tok\')"' % sys.executable})
        before = self.cursor_row()
        self.assertEqual(before['last_status'], 'ok')
        sessions = len(server.sessions)
        secret = 'ya29.leak-sentinel'
        failing = '%s -c "import sys; print(\'%s\'); sys.exit(7)"' % (sys.executable, secret)
        result = self.run_pass(server, env={'SCOUT_IMAP_PASSWORD': '', 'SCOUT_IMAP_TOKEN_COMMAND': failing})
        after = self.cursor_row()
        self.assertEqual(result['status'], 'fetch_error')
        self.assertEqual(after['last_status'], 'fetch_error')
        self.assertEqual((after['uidvalidity'], after['after_uid']), (before['uidvalidity'], before['after_uid']))
        self.assertIn('SCOUT_IMAP_TOKEN_COMMAND failed with exit status 7', after['last_error'])
        self.assertNotIn(secret, after['last_error'])
        self.assertEqual(len(server.sessions), sessions)  # no connection was opened

    def test_a_failure_inside_the_write_transaction_does_not_advance_the_cursor(self):
        self.seed_sent_draft()
        server = self.server({1: reply(), 2: auto_reply()})
        self.run_pass(server)
        self.conn.execute('delete from interactions where direction = \'in\'')
        self.conn.execute('delete from mail_held')
        self.conn.execute('update mail_cursors set after_uid = 0')
        server.messages[3] = unrelated()
        with mock.patch.object(inbox, 'file_replies', side_effect=RuntimeError('disk on fire')):
            with self.assertRaises(RuntimeError):
                self.run_pass(server)
        row = self.cursor_row()
        self.assertEqual(row['after_uid'], 0)
        self.assertEqual(row['last_status'], 'error')
        self.assertIn('disk on fire', row['last_error'])
        self.assertEqual((self.inbound(), self.held()), ([], []))
        # the next pass, with the fault gone, stores everything once
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['filed'], result['held']), ('ok', 1, 1))
        self.assertEqual(self.cursor_row()['after_uid'], 3)

    def test_a_failure_after_some_rows_were_written_rolls_the_whole_batch_back(self):
        self.seed_sent_draft()
        server = self.server({1: reply(), 2: auto_reply()})
        real = inbox.reply_id
        calls = []

        def explode(message_id):
            calls.append(message_id)
            if len(calls) > 1:
                raise RuntimeError('mid-batch')
            return real(message_id)

        with mock.patch.object(inbox, 'reply_id', side_effect=explode):
            with self.assertRaises(RuntimeError):
                self.run_pass(server)
        self.assertEqual((self.inbound(), self.held()), ([], []))
        self.assertIsNone(self.cursor_row()['after_uid'])

    def test_a_failure_after_the_suppression_leaves_the_contact_point_active_and_the_cursor_unmoved(self):
        self.seed_sent_draft()
        self.conn.execute("insert into contact_points (person, channel, address) values ('p-alice', 'email', 'bob@y.example')")
        server = self.server({1: bounce()})
        real = inbox.suppress_bounced

        def suppress_then_fail(cursor, addresses, *args, **kwargs):
            moved = real(cursor, addresses, *args, **kwargs)
            self.assertEqual(moved, 1)  # the update really happened inside the transaction
            raise RuntimeError('after suppression')

        with mock.patch.object(inbox, 'suppress_bounced', side_effect=suppress_then_fail):
            with self.assertRaises(RuntimeError):
                self.run_pass(server)
        self.assertEqual([c['status'] for c in self.rows('select status from contact_points')], ['active'])
        self.assertEqual(self.held(), [])
        self.assertIsNone(self.cursor_row()['after_uid'])
        result = self.run_pass(server)
        self.assertEqual((result['held'], result['suppressed']), (1, 1))
        self.assertEqual([c['status'] for c in self.rows('select status from contact_points')], ['bounced'])

    def test_a_backlog_larger_than_one_batch_is_read_in_one_pass(self):
        self.seed_sent_draft()
        server = self.server({n: unrelated() for n in range(1, 6)})
        result = self.run_pass(server, limit=2)
        self.assertEqual((result['status'], result['batches']), ('ok', 3))
        self.assertEqual(self.cursor_row()['after_uid'], 5)

    def test_without_an_imap_host_the_pass_is_quiet(self):
        server = self.server({1: reply()})
        result = inbox.run_inbox_pass(self.conn, {'SCOUT_ENV_FILE': self.env_file})
        self.assertEqual(result['status'], 'not_configured')
        row = self.cursor_row()
        self.assertEqual((row['mailbox'], row['folder'], row['last_status']), ('', '', 'not_configured'))
        self.assertEqual(server.sessions, [])

    def test_a_half_configured_mailbox_is_a_config_error(self):
        result = inbox.run_inbox_pass(self.conn, {'SCOUT_ENV_FILE': self.env_file, 'SCOUT_IMAP_HOST': 'imap.example.org'})
        self.assertEqual(result['status'], 'config_error')
        self.assertIn('SCOUT_IMAP_USER', result['error'])


class TaskTest(unittest.TestCase):
    def test_the_inbox_task_is_periodic_with_a_lock_and_a_queueing_lock(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'task = app.tasks["scout.mail.inbox"]\n'
            'registered = {key: periodic.cron for key, periodic in app.periodic_registry.periodic_tasks.items()}\n'
            'print(task.lock, task.queueing_lock, task.queue, registered)',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            result.stdout.strip(),
            "scout.mail.inbox scout.mail.inbox default {('scout.mail.inbox', ''): '*/15 * * * *', "
            "('scout.mail.send', ''): '*/5 * * * *', ('scout.mail.sent', ''): '*/15 * * * *'}",
        )

    def test_one_env_var_moves_the_schedule(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'print(app.periodic_registry.periodic_tasks[("scout.mail.inbox", "")].cron)',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
            SCOUT_MAIL_INBOX_CRON='5 * * * *',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '5 * * * *')

    def test_two_deferrals_cannot_wait_in_the_queue_together(self):
        # The queueing lock is what keeps a stopped worker from coming back to a backlog of ticks.
        database = _db.scratch_database(SCRATCH_DB + '_q')
        if database is None:
            self.skipTest(_db.NO_DATABASE)
        self.addCleanup(database.drop)
        script = (
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'from procrastinate import exceptions\n'
            'with app.open():\n'
            '    jobs.tasks.inbox_pass.defer(timestamp=1)\n'
            '    try:\n'
            '        jobs.tasks.inbox_pass.defer(timestamp=2)\n'
            '    except exceptions.AlreadyEnqueued:\n'
            '        print("refused")\n'
        )
        result = subprocess.run(
            [sys.executable, '-c', script], cwd=str(PROJECT_DIR),
            env=probe_env(DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET),
            capture_output=True, text=True, timeout=120,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'refused')
        rows = database.sql("select lock, queueing_lock from procrastinate_jobs where task_name = 'scout.mail.inbox'")
        self.assertEqual([(r['lock'], r['queueing_lock']) for r in rows], [('scout.mail.inbox', 'scout.mail.inbox')])


class WorkerTest(DatabaseTestCase):
    def run_worker(self, server, **extra):
        env = probe_env(DATABASE_URL=self.database.url, SECRET_KEY=DUMMY_SECRET)
        env.update(self.environ(server, **extra))
        defer = (
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'with app.open():\n'
            '    jobs.tasks.inbox_pass.defer(timestamp=1)\n'
        )
        deferred = subprocess.run([sys.executable, '-c', defer], cwd=str(PROJECT_DIR), env=env,
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(deferred.returncode, 0, deferred.stderr)
        return subprocess.run([sys.executable, 'manage.py', 'jobs_worker', '--once'], cwd=str(PROJECT_DIR),
                              env=env, capture_output=True, text=True, timeout=180)

    def job_states(self):
        return [(r['task_name'], r['status']) for r in
                self.rows("select task_name, status::text as status from procrastinate_jobs order by id")]

    def test_jobs_worker_once_runs_the_inbox_pass_to_succeeded_against_the_fake_server(self):
        seeded = self.seed_sent_draft()
        server = self.server({1: reply()})
        worked = self.run_worker(server)
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.inbox', 'succeeded'), self.job_states())
        self.assertEqual([r['in_reply_to'] for r in self.inbound()], [seeded['out_id']])
        self.assertEqual(self.cursor_row()['last_status'], 'ok')

    def test_an_unconfigured_mailbox_still_ends_the_job_succeeded(self):
        server = self.server({})
        worked = self.run_worker(server, SCOUT_IMAP_HOST='')
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.inbox', 'succeeded'), self.job_states())
        self.assertEqual(self.cursor_row()['last_status'], 'not_configured')


if __name__ == '__main__':
    unittest.main()
