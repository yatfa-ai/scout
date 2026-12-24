"""The scheduled send pass (`mailflow.send` + the `scout.mail.send` task) against a scratch database.

Pinned here:

  1. `schema.sql` applied twice leaves one `mail_outbox`, whose `state` is limited to three values;
  2. OFF BY DEFAULT: without `SCOUT_MAIL_SEND_ENABLED=true` the pass reports `disabled` and reads no
     SMTP configuration (it does not even touch the database); enabled, a missing sender, subject or
     SMTP host is a `config_error` and nothing is sent;
  3. ORACLE: the hand-out of the pass is the one of `soc approved` (email drafts) and of `soc
     mail-batch`, over a fixture of campaigns (capped, ramped, gap-bound, shut window, paused, a
     draft of another network that still takes a cap slot) on the same database clock;
  4. RECORDING is `recordSent` of `bin/soc.mjs`: a draft sent here and the same draft recorded by
     `soc mail-sent` leave the same ledger row, out-interaction and sent_url;
  5. ONE PASS, ONE LETTER: with a fake SMTP server one approved draft is sent exactly once, a
     second pass sends nothing, a crash after the SMTP call leaves the draft approved and a
     `sending` row that is never offered again and is reported as `stuck`; a delivery the server
     refused outright releases the draft, any other failure holds it as `failed`;
  6. THE RECIPIENT is never guessed: no person, a post, no address and several addresses are
     skipped with their reason; a suppressed address is refused without an outbox row;
  7. PAUSE: with the owner's `mail_send_pause` row paused the pass returns `paused` and sends
     nothing (no outbox row, the draft stays `approved`) and, once resumed, sends that draft; a pause
     pressed between two sends of one pass stops the second; `disabled` is still returned before any
     database read; no row means not paused;
  8. the task is periodic (`*/5 * * * *`, `SCOUT_MAIL_SEND_CRON`), locked, and `jobs_worker --once`
     runs it to `succeeded`.

The database examples use a scratch database from `tests/_db.py` and skip honestly when no
Postgres is reachable. The SMTP server is `mail/tests/fake_smtp.py`, loaded by path because
`mail/tests` is itself a package named `tests`.
"""

import email
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from unittest import mock

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, REPO_ROOT, probe_env, run_probe

from mailflow import send  # noqa: E402  (also puts mail/ on sys.path)
from scout_mail import DeliveryError  # noqa: E402

SCRATCH_DB = f'scout_django_mailsend_test_{os.getpid()}'
SOC_CLI = str(REPO_ROOT / 'bin' / 'soc.mjs')


def _load_fake_smtp():
    path = _db.REPO_ROOT / 'mail' / 'tests' / 'fake_smtp.py'
    spec = importlib.util.spec_from_file_location('scout_mail_fake_smtp', path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


FakeSmtpServer = _load_fake_smtp().FakeSmtpServer

FROM = 'scout@example.org'
SUBJECT = 'A note from Scout'
ADDRESS = 'alice@example.net'


class DatabaseTestCase(unittest.TestCase):
    """A fresh scratch database per example."""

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

    def rows(self, text, params=()):
        return self.conn.execute(text, params).fetchall()

    def server(self, **kwargs):
        server = FakeSmtpServer(**kwargs)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def environ(self, server, **extra):
        values = {
            'SCOUT_ENV_FILE': self.env_file,
            'SCOUT_MAIL_SEND_ENABLED': 'true',
            'SCOUT_MAIL_FROM': FROM,
            'SCOUT_MAIL_SUBJECT': SUBJECT,
            'SCOUT_SMTP_HOST': '127.0.0.1',
            'SCOUT_SMTP_PORT': str(server.port),
            'SCOUT_SMTP_SECURITY': 'none',
        }
        values.update(extra)
        return values

    def person(self, key='p-alice', address=ADDRESS, name='Alice'):
        self.conn.execute(
            "insert into people (id, name, network) values (%s, %s, 'email') on conflict do nothing", (key, name)
        )
        if address:
            self.conn.execute(
                "insert into contact_points (person, channel, address) values (%s, 'email', %s) "
                "on conflict do nothing",
                (key, address),
            )
        return key

    def campaign(self, name='c1', **columns):
        names = ', '.join(['name', *columns])
        marks = ', '.join(['%s'] * (1 + len(columns)))
        return self.conn.execute(
            f'insert into campaigns ({names}) values ({marks}) returning id', (name, *columns.values())
        ).fetchone()['id']

    def approved_draft(self, person='p-alice', campaign=None, kind='dm', body='Hello there', network='email',
                       minutes_ago=10, note=None):
        return self.conn.execute(
            "insert into drafts (network, kind, status, target_person, target_note, body, campaign_id, approved_at) "
            "values (%s, %s, 'approved', %s, %s, %s, %s, now() - %s::interval) returning id",
            (network, kind, person, note, body, campaign, '%d minutes' % minutes_ago),
        ).fetchone()['id']

    def draft(self, draft_id):
        return self.conn.execute('select * from drafts where id = %s', (draft_id,)).fetchone()

    def outbox(self):
        return self.rows('select * from mail_outbox order by draft_id')

    def run_pass(self, server, env=None, **kwargs):
        return send.run_mail_send_pass(self.conn, self.environ(server, **(env or {})), **kwargs)

    def messages(self, server):
        return [email.message_from_bytes(raw) for session in server.sessions for raw in session['messages']]


class SchemaTest(DatabaseTestCase):
    def test_applying_schema_sql_twice_leaves_one_mail_send_pause_and_no_row(self):
        self.assertEqual(self.database.tables().count('mail_send_pause'), 1)
        self.assertEqual(self.rows('select * from mail_send_pause'), [])
        self.conn.execute(_db.SCHEMA_SQL.read_text(encoding='utf-8'))
        self.assertEqual(self.database.tables().count('mail_send_pause'), 1)
        self.assertEqual(self.rows('select * from mail_send_pause'), [])

    def test_mail_send_pause_holds_one_row_at_most_and_starts_unpaused(self):
        import psycopg

        self.conn.execute('insert into mail_send_pause (id) values (true)')
        row = self.rows('select * from mail_send_pause')[0]
        self.assertEqual((row['id'], row['paused'], row['reason'], row['paused_at']), (True, False, None, None))
        with self.assertRaises(psycopg.errors.UniqueViolation):
            self.conn.execute('insert into mail_send_pause (id) values (true)')
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute('insert into mail_send_pause (id) values (false)')

    def test_applying_schema_sql_twice_leaves_one_mail_outbox(self):
        self.conn.execute(_db.SCHEMA_SQL.read_text(encoding='utf-8'))
        self.assertEqual(self.database.tables().count('mail_outbox'), 1)

    def test_state_is_limited_to_the_three_values_and_the_draft_must_exist(self):
        import psycopg

        draft = self.approved_draft(person=None)
        self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (%s, '<a@b>', 'sending')", (draft,))
        for state in ('sent', 'failed'):
            self.conn.execute('update mail_outbox set state = %s', (state,))
        with self.assertRaises(psycopg.errors.CheckViolation):
            self.conn.execute("update mail_outbox set state = 'lost'")
        with self.assertRaises(psycopg.errors.ForeignKeyViolation):
            self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (999999, '<a@b>', 'sending')")


class SwitchTest(DatabaseTestCase):
    def test_off_by_default_reads_no_smtp_config_and_no_database(self):
        for value in (None, '', 'false', 'yes', '1'):
            with self.subTest(value=value):
                env = {'SCOUT_ENV_FILE': self.env_file}
                if value is not None:
                    env['SCOUT_MAIL_SEND_ENABLED'] = value
                with mock.patch.object(send, 'load_config') as load_config, mock.patch.object(
                    send, 'handout'
                ) as handout:
                    # `None` for the connection: a disabled pass never touches it.
                    result = send.run_mail_send_pass(None, env)
                self.assertEqual(result, {'status': 'disabled'})
                load_config.assert_not_called()
                handout.assert_not_called()

    def test_off_means_off_with_an_approved_draft_waiting_and_a_server_listening(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        result = self.run_pass(server, env={'SCOUT_MAIL_SEND_ENABLED': 'false'})
        self.assertEqual(result, {'status': 'disabled'})
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.draft(draft)['status'], 'approved')
        self.assertEqual(self.outbox(), [])

    def test_the_switch_is_read_from_the_env_file_too(self):
        server = self.server()
        with open(self.env_file, 'w') as handle:
            handle.write('SCOUT_MAIL_SEND_ENABLED=true\n')
        environ = self.environ(server)
        del environ['SCOUT_MAIL_SEND_ENABLED']
        self.assertEqual(send.run_mail_send_pass(self.conn, environ)['status'], 'ok')

    def test_enabled_without_a_sender_a_subject_or_an_smtp_host_is_a_config_error(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        cases = (
            ({'SCOUT_MAIL_FROM': ''}, 'SCOUT_MAIL_FROM'),
            ({'SCOUT_MAIL_SUBJECT': ''}, 'SCOUT_MAIL_SUBJECT'),
            ({'SCOUT_SMTP_HOST': ''}, 'SCOUT_SMTP_HOST'),
        )
        for env, name in cases:
            with self.subTest(missing=name):
                result = self.run_pass(server, env=env)
                self.assertEqual(result['status'], 'config_error')
                self.assertIn(name, result['error'])
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.draft(draft)['status'], 'approved')
        self.assertEqual(self.outbox(), [])


class PauseTest(DatabaseTestCase):
    def pause(self, paused=True, reason='holiday'):
        self.conn.execute(
            'insert into mail_send_pause (id, paused, reason, paused_at) values (true, %s, %s, now()) '
            'on conflict (id) do update set paused = excluded.paused, reason = excluded.reason',
            (paused, reason),
        )

    def test_no_row_and_an_unpaused_row_are_not_paused(self):
        self.assertFalse(send.is_paused(self.conn))
        self.pause(paused=False, reason=None)
        self.assertFalse(send.is_paused(self.conn))
        self.pause()
        self.assertTrue(send.is_paused(self.conn))

    def test_a_paused_pass_returns_paused_and_sends_nothing_then_the_same_draft_goes_after_resume(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        self.pause()
        with mock.patch.object(send, 'load_config') as load_config:
            result = self.run_pass(server)
        self.assertEqual(result, {'status': 'paused'})
        load_config.assert_not_called()
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.draft(draft)['status'], 'approved')

        self.conn.execute('update mail_send_pause set paused = false, reason = NULL, paused_at = NULL')
        result = self.run_pass(server)
        self.assertEqual(result, {'status': 'ok', 'sent': 1, 'skipped': {}, 'failed': 0, 'stuck': 0})
        self.assertEqual(self.draft(draft)['status'], 'sent')
        self.assertEqual(len(self.messages(server)), 1)

    def test_a_paused_pass_never_calls_the_deliver_seam(self):
        server = self.server()
        self.person()
        self.approved_draft()
        self.pause()
        calls = []
        result = self.run_pass(server, deliver_fn=lambda *args, **kwargs: calls.append(args))
        self.assertEqual(result['status'], 'paused')
        self.assertEqual(calls, [])

    def test_disabled_is_returned_before_the_pause_row_or_any_database_read(self):
        # `None` for the connection: with the switch off the pass touches neither the pause row nor anything else.
        self.assertEqual(send.run_mail_send_pass(None, {'SCOUT_ENV_FILE': self.env_file}), {'status': 'disabled'})
        self.pause()
        server = self.server()
        result = self.run_pass(server, env={'SCOUT_MAIL_SEND_ENABLED': 'false'})
        self.assertEqual(result, {'status': 'disabled'})

    def test_a_pause_pressed_between_two_sends_of_one_pass_stops_the_second(self):
        server = self.server()
        for key, address in (('p-a', 'a@example.net'), ('p-b', 'b@example.net')):
            self.person(key, address)
        first = self.approved_draft(person='p-a', minutes_ago=30)
        second = self.approved_draft(person='p-b', minutes_ago=20)

        def deliver_then_pause(message, config, suppressed=()):
            outcome = send.deliver(message, config, suppressed=suppressed)
            self.pause()  # the owner presses Pause while the first message is being sent
            return outcome

        result = self.run_pass(server, deliver_fn=deliver_then_pause)
        self.assertEqual(result, {'status': 'paused', 'sent': 1, 'skipped': {}, 'failed': 0, 'stuck': 0})
        self.assertEqual([m['To'] for m in self.messages(server)], ['a@example.net'])
        self.assertEqual(self.draft(first)['status'], 'sent')
        self.assertEqual(self.draft(second)['status'], 'approved')
        self.assertEqual([(r['draft_id'], r['state']) for r in self.outbox()], [(first, 'sent')])

    def test_a_message_already_claimed_in_the_outbox_is_untouched_by_a_pause(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        self.conn.execute(
            "insert into mail_outbox (draft_id, message_id, state) values (%s, '<held@x.example>', 'sending')", (draft,)
        )
        self.pause()
        self.assertEqual(self.run_pass(server), {'status': 'paused'})
        self.assertEqual([(r['state'], r['message_id']) for r in self.outbox()], [('sending', '<held@x.example>')])
        self.assertEqual(self.draft(draft)['status'], 'approved')


class SendTest(DatabaseTestCase):
    def test_one_pass_sends_one_message_and_records_it_like_soc_sent(self):
        server = self.server()
        self.person()
        campaign = self.campaign()
        draft = self.approved_draft(campaign=campaign, note='Alice, who asked about pricing')
        result = self.run_pass(server)
        self.assertEqual(result, {'status': 'ok', 'sent': 1, 'skipped': {}, 'failed': 0, 'stuck': 0})

        messages = self.messages(server)
        self.assertEqual(len(messages), 1)
        message = messages[0]
        self.assertEqual((message['From'], message['To'], message['Subject']), (FROM, ADDRESS, SUBJECT))
        self.assertEqual(message.get_payload(decode=True).decode('utf-8').strip(), 'Hello there')
        message_id = message['Message-ID']
        self.assertTrue(message_id.startswith('<') and message_id.endswith('>'))

        row = self.draft(draft)
        self.assertEqual(row['status'], 'sent')
        self.assertEqual(row['sent_url'], 'mid:' + message_id[1:-1])
        self.assertIsNotNone(row['sent_at'])
        ledger = self.rows('select * from ledger')
        self.assertEqual(len(ledger), 1)
        self.assertEqual(
            (ledger[0]['network'], ledger[0]['topic'], ledger[0]['url'], ledger[0]['outcome'], ledger[0]['addon']),
            ('email', 'Alice, who asked about pricing', row['sent_url'], None, None),
        )
        interactions = self.rows('select * from interactions')
        self.assertEqual(len(interactions), 1)
        out = interactions[0]
        self.assertEqual(
            (out['direction'], out['kind'], out['person'], out['post_url'], out['text'], out['draft_id'],
             out['campaign_id'], out['addon'], out['network']),
            ('out', 'dm', 'p-alice', row['sent_url'], 'Hello there', draft, campaign, None, 'email'),
        )
        self.assertEqual(out['id'], 'em-%s-d%d' % (ledger[0]['at'][:10].replace('-', ''), draft))
        self.assertEqual(out['ts'], ledger[0]['at'])
        box = self.outbox()
        self.assertEqual([(r['draft_id'], r['state'], r['message_id'], r['error']) for r in box],
                         [(draft, 'sent', message_id, None)])

    def test_the_sent_url_is_the_form_the_inbox_pass_turns_back_into_the_message_id(self):
        from mailflow import inbox

        server = self.server()
        self.person()
        draft = self.approved_draft()
        self.run_pass(server)
        self.assertEqual(inbox.message_id_of(self.draft(draft)['sent_url']), self.messages(server)[0]['Message-ID'])

    def test_a_second_pass_sends_nothing(self):
        server = self.server()
        self.person()
        self.approved_draft()
        self.run_pass(server)
        again = self.run_pass(server)
        self.assertEqual(again, {'status': 'ok', 'sent': 0, 'skipped': {}, 'failed': 0, 'stuck': 0})
        self.assertEqual(len(self.messages(server)), 1)
        self.assertEqual(len(self.rows('select * from ledger')), 1)

    def test_a_long_body_is_cut_in_the_ledger_topic_at_140_characters(self):
        server = self.server()
        self.person()
        self.approved_draft(body='x' * 300)
        self.run_pass(server)
        self.assertEqual(self.rows('select topic from ledger')[0]['topic'], 'x' * 140)

    def test_a_draft_of_another_network_is_not_mailed(self):
        server = self.server()
        self.person()
        self.approved_draft(network='linkedin', kind='comment')
        self.assertEqual(self.run_pass(server)['sent'], 0)
        self.assertEqual(server.sessions, [])

    def test_the_cap_holds_inside_one_pass_and_the_gap_too(self):
        server = self.server()
        for key, address in (('p-a', 'a@example.net'), ('p-b', 'b@example.net'), ('p-c', 'c@example.net')):
            self.person(key, address)
        capped = self.campaign('capped', daily_cap=2)
        for key, minutes in (('p-a', 30), ('p-b', 20), ('p-c', 10)):
            self.approved_draft(person=key, campaign=capped, minutes_ago=minutes)
        result = self.run_pass(server)
        self.assertEqual(result['sent'], 2)
        self.assertEqual(sorted(m['To'] for m in self.messages(server)), ['a@example.net', 'b@example.net'])

        gapped = self.campaign('gapped', min_gap_min=60)
        self.person('p-d', 'd@example.net')
        self.person('p-e', 'e@example.net')
        self.approved_draft(person='p-d', campaign=gapped, minutes_ago=5)
        self.approved_draft(person='p-e', campaign=gapped, minutes_ago=4)
        result = self.run_pass(server)
        self.assertEqual(result['sent'], 1)
        self.assertEqual([m['To'] for m in self.messages(server)][-1], 'd@example.net')

    def test_one_pass_is_bounded_by_max_sends(self):
        server = self.server()
        for index in range(3):
            self.person('p-%d' % index, 'p%d@example.net' % index)
            self.approved_draft(person='p-%d' % index, minutes_ago=30 - index)
        self.assertEqual(self.run_pass(server, max_sends=2)['sent'], 2)
        self.assertEqual(self.run_pass(server, max_sends=2)['sent'], 1)


class RecordingParityTest(DatabaseTestCase):
    @unittest.skipUnless(shutil.which('node'), 'node is not installed')
    def test_record_sent_writes_what_soc_mail_sent_writes(self):
        self.person()
        campaign = self.campaign()
        via_python = self.approved_draft(campaign=campaign, body='Same body', note='same note')
        via_soc = self.approved_draft(campaign=campaign, body='Same body', note='same note')
        now = datetime(2026, 12, 1, 9, 30, 15, tzinfo=timezone.utc)
        self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (%s, '<m1@x.example>', 'sending')", (via_python,))
        handed = self.conn.execute(
            'select %s from drafts where id = %%s' % ', '.join(send.HANDOUT_KEYS), (via_python,)
        ).fetchone()
        send.record_sent(self.conn, handed, '<m1@x.example>', now)

        journal = tempfile.NamedTemporaryFile('w', suffix='.json', delete=False)
        self.addCleanup(os.unlink, journal.name)
        json.dump([{'thread': str(via_soc), 'message_id': '<m2@x.example>', 'to': [ADDRESS],
                    'sent_at': '2026-12-01T09:30:15Z', 'ledger': {'network': 'email', 'draft': str(via_soc)}}], journal)
        journal.close()
        done = subprocess.run(['node', SOC_CLI, 'mail-sent', '--file', journal.name],
                              env={**os.environ, 'DATABASE_URL': self.database.url},
                              capture_output=True, text=True, cwd=REPO_ROOT)
        self.assertEqual(done.returncode, 0, done.stderr)

        def shape(draft, message):
            row = self.draft(draft)
            ledger = self.rows(
                'select at, network, topic, url, outcome, addon from ledger where url = %s', (row['sent_url'],))
            out = self.rows(
                'select id, ts, network, direction, kind, person, post_url, parent_url, text, addon, campaign_id '
                'from interactions where draft_id = %s', (draft,))
            for item in out:
                item['id'] = item['id'].replace('d%d' % draft, 'dN')
                item['post_url'] = item['post_url'].replace(message, 'mN')
            for item in ledger:
                item['url'] = item['url'].replace(message, 'mN')
            return row['status'], row['sent_url'].replace(message, 'mN'), ledger, out

        mine, theirs = shape(via_python, 'm1'), shape(via_soc, 'm2')
        self.assertEqual(mine[:2], ('sent', 'mid:mN@x.example'))
        self.assertEqual(len(mine[2]), 1)
        self.assertEqual(len(mine[3]), 1)
        self.assertEqual(mine, theirs)
        self.assertEqual(mine[3][0]['ts'], '2026-12-01 09:30')
        self.assertEqual(mine[3][0]['id'], 'em-20261201-dN')


class RecipientTest(DatabaseTestCase):
    def test_a_draft_that_cannot_name_exactly_one_address_is_skipped_with_its_reason_and_never_guessed(self):
        server = self.server()
        self.approved_draft(person=None, minutes_ago=50)  # no target person
        self.person('p-post', 'post@example.net')
        self.approved_draft(person='p-post', kind='post', minutes_ago=40)  # own content
        self.person('p-none', None)
        self.approved_draft(person='p-none', minutes_ago=30)  # no contact point
        self.person('p-bounced', 'bounced@example.net')
        self.conn.execute("update contact_points set status = 'bounced' where person = 'p-bounced'")
        self.approved_draft(person='p-bounced', minutes_ago=20)  # the only address bounced
        self.person('p-two', 'one@example.net')
        self.person('p-two', 'two@example.net')
        self.approved_draft(person='p-two', minutes_ago=10)  # several
        result = self.run_pass(server)
        self.assertEqual(result['sent'], 0)
        self.assertEqual(
            result['skipped'],
            {'no_target_person': 1, 'not_a_message': 1, 'no_email_contact': 2, 'several_email_contacts': 1},
        )
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual({r['status'] for r in self.rows('select status from drafts')}, {'approved'})

    def test_a_suppressed_address_is_refused_without_an_outbox_row(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        with mock.patch.object(send, '_suppressed', return_value=frozenset({ADDRESS})):
            result = self.run_pass(server)
        self.assertEqual(result['skipped'], {'suppressed': 1})
        self.assertEqual((result['sent'], result['failed']), (0, 0))
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.draft(draft)['status'], 'approved')

    def test_an_address_the_message_builder_refuses_is_skipped(self):
        server = self.server()
        self.person(address='not an address')
        self.approved_draft()
        result = self.run_pass(server)
        self.assertEqual(result['skipped'], {'refused': 1})
        self.assertEqual(self.outbox(), [])


class OnceOnlyTest(DatabaseTestCase):
    def test_the_outbox_row_exists_before_the_smtp_call_is_made(self):
        self.person()
        draft = self.approved_draft()
        seen = []

        def spy(message, config, suppressed=()):
            seen.append([(r['draft_id'], r['state'], r['message_id']) for r in self.outbox()])
            seen.append(self.draft(draft)['status'])
            return {}

        result = send.run_mail_send_pass(self.conn, self.environ(self.server()), deliver_fn=spy)
        self.assertEqual(result['sent'], 1)
        self.assertEqual(seen[1], 'approved')
        self.assertEqual([(d, s) for d, s, _ in seen[0]], [(draft, 'sending')])
        self.assertEqual(self.outbox()[0]['state'], 'sent')

    def test_a_crash_after_the_smtp_call_leaves_the_draft_approved_and_is_never_sent_twice(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        with mock.patch.object(send, 'record_sent', side_effect=RuntimeError('database went away')):
            crashed = self.run_pass(server)
        self.assertEqual(crashed['status'], 'error')
        self.assertEqual(crashed['error'], 'RuntimeError')
        self.assertEqual((crashed['sent'], crashed['stuck']), (0, 1))
        self.assertEqual(len(self.messages(server)), 1)
        self.assertEqual(self.draft(draft)['status'], 'approved')
        self.assertEqual([r['state'] for r in self.outbox()], ['sending'])

        again = self.run_pass(server)
        self.assertEqual(again, {'status': 'ok', 'sent': 0, 'skipped': {}, 'failed': 0, 'stuck': 1})
        self.assertEqual(len(self.messages(server)), 1)
        self.assertEqual(self.draft(draft)['status'], 'approved')

    def test_a_recording_that_rolls_back_leaves_no_half_written_send(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        # The interaction insert fails: the draft update and the ledger row of the same transaction go too.
        self.conn.execute(
            "create function refuse_out() returns trigger language plpgsql as $$ begin raise exception 'no'; end $$"
        )
        self.conn.execute('create trigger refuse_out before insert on interactions for each row execute function refuse_out()')
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['stuck']), ('error', 1))
        self.assertEqual(self.draft(draft)['status'], 'approved')
        self.assertEqual(self.rows('select * from ledger'), [])
        self.assertEqual([r['state'] for r in self.outbox()], ['sending'])

    def test_a_draft_that_was_taken_back_between_the_hand_out_and_the_claim_is_not_sent(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        stale = send.handout(self.conn)
        self.conn.execute("update drafts set status = 'waiting', approved_at = null where id = %s", (draft,))
        with mock.patch.object(send, 'handout', side_effect=[stale, []]):
            result = self.run_pass(server)
        self.assertEqual((result['sent'], result['skipped']), (0, {'changed': 1}))
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.outbox(), [])

    def test_a_draft_whose_body_changed_between_the_hand_out_and_the_claim_is_not_sent(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        stale = send.handout(self.conn)
        self.conn.execute("update drafts set body = 'edited' where id = %s", (draft,))
        with mock.patch.object(send, 'handout', side_effect=[stale, []]):
            result = self.run_pass(server)
        self.assertEqual(result['skipped'], {'changed': 1})
        self.assertEqual(server.sessions, [])

    def test_an_outbox_row_written_meanwhile_stops_the_send(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        stale = send.handout(self.conn)
        self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (%s, '<other@x>', 'sending')", (draft,))
        with mock.patch.object(send, 'handout', side_effect=[stale, []]):
            result = self.run_pass(server)
        self.assertEqual((result['sent'], result['skipped']), (0, {'already_taken': 1}))
        self.assertEqual(server.sessions, [])
        self.assertEqual([r['message_id'] for r in self.outbox()], ['<other@x>'])

    def test_an_outbox_row_of_any_state_takes_the_draft_out_of_the_hand_out(self):
        self.person()
        draft = self.approved_draft()
        self.assertEqual([r['id'] for r in send.handout(self.conn)], [draft])
        for state in ('sending', 'failed', 'sent'):
            self.conn.execute('delete from mail_outbox')
            self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (%s, '<a@b>', %s)", (draft, state))
            self.assertEqual(send.handout(self.conn), [], state)

    def test_a_held_draft_still_takes_its_place_in_the_campaigns_cap(self):
        # The exclusion is on the outer select, like the network filter: it never frees a cap slot.
        self.person('p-a', 'a@example.net')
        self.person('p-b', 'b@example.net')
        campaign = self.campaign(daily_cap=1)
        first = self.approved_draft(person='p-a', campaign=campaign, minutes_ago=20)
        second = self.approved_draft(person='p-b', campaign=campaign, minutes_ago=10)
        self.assertEqual([r['id'] for r in send.handout(self.conn)], [first])
        self.conn.execute("insert into mail_outbox (draft_id, message_id, state) values (%s, '<a@b>', 'sending')", (first,))
        self.assertEqual(send.handout(self.conn), [])
        self.assertEqual(self.draft(second)['status'], 'approved')

    def test_every_recipient_refused_releases_the_draft_so_it_is_tried_again(self):
        server = self.server(reject=[ADDRESS])
        self.person()
        draft = self.approved_draft()
        result = self.run_pass(server)
        self.assertEqual(result, {'status': 'ok', 'sent': 0, 'skipped': {'refused_by_server': 1}, 'failed': 0, 'stuck': 0})
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.draft(draft)['status'], 'approved')
        self.assertEqual(self.rows('select * from ledger'), [])
        # Offered again: the next pass talks to the server again.
        before = len(server.sessions)
        self.run_pass(server)
        self.assertEqual(len(server.sessions), before + 1)

    def test_an_ambiguous_delivery_error_is_held_as_failed_and_stops_the_pass(self):
        server = self.server()
        self.person('p-a', 'a@example.net')
        self.person('p-b', 'b@example.net')
        first = self.approved_draft(person='p-a', minutes_ago=20)
        second = self.approved_draft(person='p-b', minutes_ago=10)
        calls = []

        def broken(message, config, suppressed=()):
            calls.append(message['To'])
            raise DeliveryError('SMTPServerDisconnected: connection lost   mid-conversation')

        result = self.run_pass(server, deliver_fn=broken)
        self.assertEqual(result, {'status': 'ok', 'sent': 0, 'skipped': {}, 'failed': 1, 'stuck': 0})
        self.assertEqual(calls, ['a@example.net'])
        box = self.outbox()
        self.assertEqual([(r['draft_id'], r['state']) for r in box], [(first, 'failed')])
        self.assertEqual(box[0]['error'], 'SMTPServerDisconnected: connection lost mid-conversation')
        self.assertEqual({self.draft(first)['status'], self.draft(second)['status']}, {'approved'})

        # Held for the owner: never retried, and the second draft is simply next.
        again = self.run_pass(server)
        self.assertEqual((again['sent'], again['failed'], again['stuck']), (1, 0, 0))
        self.assertEqual([m['To'] for m in self.messages(server)], ['b@example.net'])
        self.assertEqual(self.draft(first)['status'], 'approved')
        self.assertEqual([r['state'] for r in self.outbox()], ['failed', 'sent'])

    def test_logs_carry_counts_and_never_the_body_or_the_address(self):
        server = self.server()
        self.person()
        self.approved_draft(body='a very private sentence')
        with self.assertLogs('mailflow', level='INFO') as logged:
            self.run_pass(server)
        text = '\n'.join(logged.output)
        self.assertIn('sent=1', text)
        self.assertNotIn('private', text)
        self.assertNotIn(ADDRESS, text)


class TokenCommandTest(DatabaseTestCase):
    def command(self, token_lines):
        directory = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, directory)
        counter = os.path.join(directory, 'count')
        script = os.path.join(directory, 'token.py')
        with open(script, 'w') as handle:
            handle.write(
                'import sys\n'
                'path = %r\n'
                'count = len(open(path).read().splitlines()) if __import__("os").path.exists(path) else 0\n'
                'open(path, "a").write("x\\n")\n'
                'tokens = %r\n'
                'sys.stdout.write(tokens[count %% len(tokens)] + "\\n")\n' % (counter, token_lines)
            )
        return '%s %s' % (sys.executable, script), counter

    def test_a_fresh_token_is_fetched_for_each_message(self):
        server = self.server(credentials=('scout', ''), token=['tok-1', 'tok-2'])
        for key in ('p-a', 'p-b'):
            self.person(key, '%s@example.net' % key)
            self.approved_draft(person=key, minutes_ago=10 if key == 'p-a' else 5)
        command, counter = self.command(['tok-1', 'tok-2'])
        result = self.run_pass(server, env={'SCOUT_SMTP_USER': 'scout', 'SCOUT_SMTP_TOKEN_COMMAND': command})
        self.assertEqual((result['status'], result['sent']), ('ok', 2))
        with open(counter) as handle:
            self.assertEqual(len(handle.read().splitlines()), 2)
        answers = [a for session in server.sessions for a in session['auth_answers']]
        self.assertEqual(len(answers), 2)
        self.assertEqual(len(set(answers)), 2)

    def test_a_failing_token_command_sends_nothing_and_leaves_no_outbox_row(self):
        server = self.server(credentials=('scout', ''), token='tok')
        self.person()
        draft = self.approved_draft()
        command = '%s -c "import sys; sys.exit(3)"' % sys.executable
        result = self.run_pass(server, env={'SCOUT_SMTP_USER': 'scout', 'SCOUT_SMTP_TOKEN_COMMAND': command})
        self.assertEqual(result['status'], 'token_error')
        self.assertIn('exit status 3', result['error'])
        self.assertEqual((result['sent'], result['failed']), (0, 0))
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.outbox(), [])
        self.assertEqual(self.draft(draft)['status'], 'approved')


# ---- the hand-out oracle -------------------------------------------------------------------

ORACLE_DB = f'scout_django_mailsend_oracle_{os.getpid()}'
oracle = None
campaigns = {}
email_drafts = {}  # (campaign key, index) -> draft id
_people = iter(range(1, 10000))
expected_open = {}  # (campaign key, index) -> bool


def _campaign(key, status='active', daily_cap=None, min_gap_min=None, ramp_days=None, window=None):
    zone, lo, hi = window or (None, None, None)
    campaigns[key] = oracle.sql(
        """insert into campaigns (name, status, daily_cap, min_gap_min, ramp_days,
                                  send_tz, send_from_hour, send_until_hour)
           values (%s, %s, %s, %s, %s, %s, %s, %s) returning id""",
        (f'Send-oracle {key}', status, daily_cap, min_gap_min, ramp_days, zone, lo, hi),
    )[0]['id']


def _sent(key, ago):
    oracle.sql(
        """insert into drafts (network, kind, status, body, campaign_id, approved_at, sent_at)
           values ('email', 'dm', 'sent', 'sent for the oracle', %s, now() - interval '3 days', now() - %s::interval)""",
        (campaigns[key], ago),
    )


def _approve(key, offsets, expected, network='email'):
    for index, minutes in enumerate(offsets):
        person = f'o-{next(_people)}'
        oracle.sql("insert into people (id, name, network) values (%s, %s, 'email')", (person, person))
        oracle.sql(
            "insert into contact_points (person, channel, address) values (%s, 'email', %s)",
            (person, f'{person}@example.net'),
        )
        draft_id = oracle.sql(
            """insert into drafts (network, kind, status, target_person, body, campaign_id, approved_at)
               values (%s, 'dm', 'approved', %s, %s, %s, now() - %s::interval) returning id""",
            (network, person, f'oracle {key} {index}', campaigns.get(key), f'{minutes} minutes'),
        )[0]['id']
        if network == 'email':
            email_drafts[(key, index)] = draft_id
            expected_open[(key, index)] = expected[index]


def _shut_window():
    hour = oracle.sql("select extract(hour from now() at time zone 'Asia/Tokyo')::int as h")[0]['h']
    return (hour + 2, hour + 4) if hour < 12 else (hour - 4, hour - 2)


def _seed_oracle():
    _campaign('capped', daily_cap=5)
    for ago in ('1 hour', '2 hours', '3 hours'):
        _sent('capped', ago)
    _approve('capped', [10, 20, 30, 40], [False, False, True, True])
    # A LinkedIn draft of the same campaign takes a cap slot: soc approved counts every network.
    _campaign('shared', daily_cap=2)
    _approve('shared', [30], [True])
    _approve('shared', [20], [None], network='linkedin')
    _approve('shared', [10], [False])
    _campaign('single', daily_cap=1)
    _approve('single', [35, 15], [True, False])
    _campaign('stale_send', daily_cap=1)
    _sent('stale_send', '25 hours')
    _approve('stale_send', [5], [True])
    _campaign('fresh_send', daily_cap=1)
    _sent('fresh_send', '23 hours')
    _approve('fresh_send', [5], [False])
    _campaign('ramp_day1', daily_cap=10, ramp_days=5)
    _approve('ramp_day1', [30, 20, 10], [True, True, False])
    _campaign('ramp_day3', daily_cap=10, ramp_days=5)
    _sent('ramp_day3', '60 hours')
    for ago in ('1 hour', '2 hours', '3 hours', '4 hours'):
        _sent('ramp_day3', ago)
    _approve('ramp_day3', [30, 20, 10], [True, True, False])
    _campaign('cap_zero', daily_cap=0)
    _approve('cap_zero', [5], [False])
    _campaign('no_limits')
    for ago in ('1 hour', '2 hours', '3 hours'):
        _sent('no_limits', ago)
    _approve('no_limits', [5, 4], [True, True])
    _campaign('gap_short', min_gap_min=30)
    _sent('gap_short', '10 minutes')
    _approve('gap_short', [5, 4], [False, False])
    _campaign('gap_passed', min_gap_min=30)
    _sent('gap_passed', '45 minutes')
    _approve('gap_passed', [5], [True])
    _campaign('gap_met', min_gap_min=29)
    _sent('gap_met', '29 minutes 5 seconds')
    _approve('gap_met', [5], [True])
    _campaign('gap_never_sent', min_gap_min=60)
    _approve('gap_never_sent', [5], [True])
    _campaign('both', daily_cap=1, min_gap_min=30)
    _sent('both', '5 minutes')
    _approve('both', [5], [False])
    _campaign('paused_capped', status='paused', daily_cap=0)
    _approve('paused_capped', [5], [False])
    _campaign('done', status='done')
    _approve('done', [5], [False])
    _campaign('window_capped', daily_cap=5, window=('Asia/Tokyo', *_shut_window()))
    _approve('window_capped', [5], [False])
    # No campaign: never held.
    _approve(None, [5], [True])
    # A draft that is not approved is never handed out.
    oracle.sql("insert into drafts (network, kind, status, body) values ('email', 'dm', 'waiting', 'waiting')")


def setUpModule():
    global oracle
    oracle = _db.scratch_database(ORACLE_DB)
    if oracle is None:
        return
    try:
        _seed_oracle()
    except Exception:
        oracle.drop()
        oracle = None
        raise


def tearDownModule():
    if oracle is not None:
        oracle.drop()


def _soc(*args):
    done = subprocess.run(['node', SOC_CLI, *args], env={**os.environ, 'DATABASE_URL': oracle.url},
                          capture_output=True, text=True, cwd=REPO_ROOT)
    return done


@unittest.skipUnless(shutil.which('node'), 'node is not installed')
class HandoutOracleTest(unittest.TestCase):
    """3. The pass is offered exactly the email drafts `soc approved` and `soc mail-batch` hand out."""

    def setUp(self):
        if oracle is None:
            self.skipTest(_db.NO_DATABASE)
        self.conn = _db.connect(oracle.url)
        self.addCleanup(self.conn.close)

    def test_the_fixture_exercises_both_outcomes_and_a_cap_slot_taken_by_another_network(self):
        self.assertEqual(set(expected_open.values()), {True, False})
        self.assertGreater(len([1 for v in expected_open.values() if v]), 8)

    def test_it_is_the_email_part_of_soc_approved(self):
        done = _soc('approved')
        self.assertEqual(done.returncode, 0, done.stderr)
        handed_out = [int(item['id']) for item in json.loads(done.stdout) if item['network'] == 'email']
        mine = [row['id'] for row in send.handout(self.conn)]
        self.assertEqual(sorted(mine), sorted(handed_out))
        # Same order too: by approval time.
        self.assertEqual(mine, handed_out)

    def test_it_is_the_set_soc_mail_batch_builds_its_items_from(self):
        done = _soc('mail-batch', '--from', FROM, '--subject', SUBJECT)
        self.assertEqual(done.returncode, 0, done.stderr)
        batch = {int(item['id']) for item in json.loads(done.stdout)}
        mine = {row['id'] for row in send.handout(self.conn)}
        self.assertEqual(mine, batch)

    def test_it_matches_what_the_fixture_expects_draft_by_draft(self):
        mine = {row['id'] for row in send.handout(self.conn)}
        for key, draft_id in email_drafts.items():
            with self.subTest(campaign=key[0], index=key[1]):
                self.assertEqual(draft_id in mine, expected_open[key])

    def test_the_drafts_it_skips_are_the_ones_mail_batch_refuses(self):
        # No contact point for one handed-out draft: both refuse it, and both name the same reasons' class.
        victim = email_drafts[(None, 0)]
        self.conn.execute("update contact_points set status = 'bounced' where person = (select target_person from drafts where id = %s)", (victim,))
        try:
            done = _soc('mail-batch', '--from', FROM, '--subject', SUBJECT)
            self.assertEqual(done.returncode, 3)
            self.assertIn('refused draft %d' % victim, done.stderr)
            self.assertNotIn(victim, {int(item['id']) for item in json.loads(done.stdout)})
            self.assertIn(victim, {row['id'] for row in send.handout(self.conn)})
        finally:
            self.conn.execute("update contact_points set status = 'active' where person = (select target_person from drafts where id = %s)", (victim,))


class TaskTest(unittest.TestCase):
    def test_the_send_task_is_periodic_every_five_minutes_with_a_lock_and_a_queueing_lock(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'task = app.tasks["scout.mail.send"]\n'
            'registered = {key: periodic.cron for key, periodic in app.periodic_registry.periodic_tasks.items()}\n'
            'print(task.lock, task.queueing_lock, task.queue, registered[("scout.mail.send", "")])',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'scout.mail.send scout.mail.send default */5 * * * *')

    def test_the_two_mail_tasks_do_not_share_a_lock(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'print(app.tasks["scout.mail.send"].lock != app.tasks["scout.mail.inbox"].lock)',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.stdout.strip(), 'True', result.stderr)

    def test_one_env_var_moves_the_schedule(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'print(app.periodic_registry.periodic_tasks[("scout.mail.send", "")].cron)',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
            SCOUT_MAIL_SEND_CRON='7 * * * *',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '7 * * * *')

    def test_two_deferrals_cannot_wait_in_the_queue_together(self):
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
            '    jobs.tasks.send_pass.defer(timestamp=1)\n'
            '    try:\n'
            '        jobs.tasks.send_pass.defer(timestamp=2)\n'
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


class WorkerTest(DatabaseTestCase):
    def run_worker(self, server, **extra):
        env = probe_env(DATABASE_URL=self.database.url, SECRET_KEY=DUMMY_SECRET)
        env.update(self.environ(server, **extra))
        defer = (
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'with app.open():\n'
            '    jobs.tasks.send_pass.defer(timestamp=1)\n'
        )
        deferred = subprocess.run([sys.executable, '-c', defer], cwd=str(PROJECT_DIR), env=env,
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(deferred.returncode, 0, deferred.stderr)
        return subprocess.run([sys.executable, 'manage.py', 'jobs_worker', '--once'], cwd=str(PROJECT_DIR),
                              env=env, capture_output=True, text=True, timeout=180)

    def job_states(self):
        return [(r['task_name'], r['status']) for r in
                self.rows("select task_name, status::text as status from procrastinate_jobs order by id")]

    def test_jobs_worker_once_runs_the_send_pass_to_succeeded_and_sends_one_message(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        worked = self.run_worker(server)
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.send', 'succeeded'), self.job_states())
        self.assertEqual(len(self.messages(server)), 1)
        self.assertEqual(self.draft(draft)['status'], 'sent')
        self.assertEqual([r['state'] for r in self.outbox()], ['sent'])

    def test_with_the_switch_off_the_job_succeeds_and_sends_nothing(self):
        server = self.server()
        self.person()
        draft = self.approved_draft()
        worked = self.run_worker(server, SCOUT_MAIL_SEND_ENABLED='')
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.send', 'succeeded'), self.job_states())
        self.assertEqual(server.sessions, [])
        self.assertEqual(self.draft(draft)['status'], 'approved')


if __name__ == '__main__':
    unittest.main()
