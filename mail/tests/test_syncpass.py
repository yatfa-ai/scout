import contextlib
import datetime
import io
import json
import os
import socket
import tempfile
import unittest
from unittest import mock

from scout_mail import (
    FetchError,
    FetchResult,
    ImapConfig,
    SentRecord,
    UidValidityMismatch,
    fetch_new,
    parse_sent,
    run_sync_pass,
)
from scout_mail import __main__ as _main_module
from scout_mail.__main__ import main

from .fake_imap import FakeImapServer
from .fake_smtp import FakeSmtpServer
from .test_inbound import crlf, dsn

PASSWORD = 'sync-pass-secret-77'

SENT = [
    SentRecord(thread='t-reply', message_id='<sent-reply@scout.example>', to=['alice@example.net']),
    SentRecord(thread='t-bounce', message_id='<orig@scout.example>', to=['bob@y.example']),
    SentRecord(thread='t-delay', message_id='<sent-delay@scout.example>', to=['dora@y.example']),
    SentRecord(thread='t-one', message_id='<sent-one@scout.example>', to=['erin@z.example']),
    SentRecord(thread='t-two', message_id='<sent-two@scout.example>', to=['erin@z.example']),
]

REPLY = crlf(
    'From: Alice <alice@example.net>\nTo: scout@example.org\nSubject: Re: Hello\n'
    'Message-ID: <r1@example.net>\nIn-Reply-To: <sent-reply@scout.example>\n\nThanks!\n'
)
AUTO = crlf(
    'From: carol@example.net\nTo: scout@example.org\nSubject: Out of office\n'
    'Message-ID: <a1@example.net>\nAuto-Submitted: auto-replied\n'
    'In-Reply-To: <sent-reply@scout.example>\n\nAway.\n'
)
PERMANENT = dsn()  # bob@y.example failed 5.1.1, original Message-ID <orig@scout.example>
DELAYED = dsn(
    recipients=(('dora@y.example', 'delayed', '4.4.1'),),
    embedded='none',
    headers='References: <sent-delay@scout.example>\n',
)
UNRELATED = crlf('From: spam@elsewhere.example\nSubject: Buy\nMessage-ID: <u1@elsewhere.example>\n\nhi\n')
AMBIGUOUS = crlf('From: erin@z.example\nSubject: hello?\nMessage-ID: <e1@z.example>\n\nwho?\n')

MAILBOX = {1: REPLY, 2: AUTO, 3: PERMANENT, 4: DELAYED, 5: UNRELATED, 6: AMBIGUOUS}
READ_ONLY = {'CAPABILITY', 'LOGIN', 'EXAMINE', 'UID SEARCH', 'UID FETCH', 'LOGOUT', 'STARTTLS'}


def config_for(server, **extra):
    values = dict(host='127.0.0.1', port=server.port, security='none', user='scout', password='secret')
    values.update(extra)
    return ImapConfig(**values)


def by_uid(report):
    return {m['uid']: m for m in report['messages']}


class SyncPassTest(unittest.TestCase):
    def run_pass(self, **kwargs):
        with FakeImapServer(messages=MAILBOX) as server:
            report = run_sync_pass(config_for(server), SENT, **kwargs)
            return report, server

    def test_a_reply_is_threaded_by_in_reply_to(self):
        report, _ = self.run_pass()
        message = by_uid(report)[1]
        self.assertEqual((message['kind'], message['thread'], message['how']), ('reply', 't-reply', 'in_reply_to'))
        self.assertEqual(message['from_addr'], 'alice@example.net')
        self.assertEqual(message['subject'], 'Re: Hello')
        self.assertEqual(message['message_id'], '<r1@example.net>')

    def test_an_auto_reply_is_reported_as_such(self):
        report, _ = self.run_pass()
        message = by_uid(report)[2]
        self.assertEqual((message['kind'], message['thread']), ('auto_reply', 't-reply'))
        self.assertIn('Auto-Submitted', message['reason'])

    def test_a_permanent_bounce_is_threaded_by_the_original_message_id_and_suppresses_the_address(self):
        report, _ = self.run_pass()
        message = by_uid(report)[3]
        self.assertEqual((message['kind'], message['thread'], message['how']), ('bounce', 't-bounce', 'bounce_original'))
        self.assertEqual((message['bounced'], message['permanent']), (['bob@y.example'], True))
        self.assertEqual(report['suppress'], ['bob@y.example'])

    def test_a_delayed_bounce_is_reported_but_not_suppressed(self):
        report, _ = self.run_pass()
        message = by_uid(report)[4]
        self.assertEqual((message['kind'], message['permanent'], message['thread']), ('bounce', False, 't-delay'))
        self.assertEqual(message['bounced'], ['dora@y.example'])
        self.assertNotIn('dora@y.example', report['suppress'])

    def test_an_unrelated_message_has_no_thread_and_empty_bounce_fields(self):
        report, _ = self.run_pass()
        message = by_uid(report)[5]
        self.assertEqual((message['kind'], message['thread'], message['how']), ('unrelated', None, 'none'))
        self.assertEqual((message['candidates'], message['bounced'], message['permanent']), ([], [], None))

    def test_an_ambiguous_address_has_no_thread_and_lists_the_candidates(self):
        report, _ = self.run_pass()
        message = by_uid(report)[6]
        self.assertEqual((message['thread'], message['how']), (None, 'ambiguous'))
        self.assertEqual(message['candidates'], ['t-one', 't-two'])

    def test_the_report_is_json_safe_and_in_uid_order(self):
        report, _ = self.run_pass()
        self.assertEqual([m['uid'] for m in report['messages']], [1, 2, 3, 4, 5, 6])
        self.assertEqual(json.loads(json.dumps(report)), report)
        self.assertEqual(set(report), {'uidvalidity', 'after_uid', 'messages', 'suppress'})
        self.assertEqual(report['uidvalidity'], 7)

    def test_suppress_lists_only_newly_suppressed_addresses_sorted(self):
        permanent = dsn(
            recipients=(('zed@y.example', 'failed', '5.1.1'), ('Bob@Y.example', 'failed', '5.1.1'))
        )
        with FakeImapServer(messages={1: permanent}) as server:
            report = run_sync_pass(config_for(server), SENT, already_suppressed=['BOB@y.example '])
        self.assertEqual(report['suppress'], ['zed@y.example'])
        with FakeImapServer(messages={1: permanent}) as server:
            report = run_sync_pass(config_for(server), SENT)
        self.assertEqual(report['suppress'], ['bob@y.example', 'zed@y.example'])

    def test_the_cursor_is_the_highest_uid_returned_and_a_second_pass_finds_nothing(self):
        with FakeImapServer(messages=MAILBOX) as server:
            first = run_sync_pass(config_for(server), SENT)
            second = run_sync_pass(config_for(server), SENT, after_uid=first['after_uid'])
        self.assertEqual(first['after_uid'], 6)
        self.assertEqual(second['messages'], [])
        self.assertEqual((second['after_uid'], second['suppress']), (6, []))

    def test_the_cursor_follows_the_returned_uids_not_the_range_asked_for(self):
        # Sparse UIDs: 10 and 30 exist, 20 was expunged. Nothing is inferred from the gap.
        with FakeImapServer(messages={10: REPLY, 30: UNRELATED}) as server:
            report = run_sync_pass(config_for(server), SENT, after_uid=5)
        self.assertEqual([m['uid'] for m in report['messages']], [10, 30])
        self.assertEqual(report['after_uid'], 30)

    def test_an_expunged_message_does_not_move_the_cursor_past_what_was_returned(self):
        def fetch_fn(config, after_uid, limit, **kwargs):
            return FetchResult(uidvalidity=7, messages=[(3, REPLY)])  # the search saw UID 4 too

        report = run_sync_pass(None, SENT, after_uid=2, fetch_fn=fetch_fn)
        self.assertEqual(report['after_uid'], 3)

    def test_limit_pages_through_the_mailbox(self):
        with FakeImapServer(messages=MAILBOX) as server:
            first = run_sync_pass(config_for(server), SENT, limit=4)
            second = run_sync_pass(config_for(server), SENT, after_uid=first['after_uid'], limit=4)
        self.assertEqual([m['uid'] for m in first['messages']], [1, 2, 3, 4])
        self.assertEqual(first['after_uid'], 4)
        self.assertEqual([m['uid'] for m in second['messages']], [5, 6])
        self.assertEqual(second['after_uid'], 6)

    def test_an_empty_mailbox_keeps_the_cursor(self):
        with FakeImapServer(messages={}) as server:
            report = run_sync_pass(config_for(server), SENT, after_uid=9)
        self.assertEqual((report['messages'], report['after_uid']), ([], 9))

    def test_a_matching_uidvalidity_is_processed_normally(self):
        report, _ = self.run_pass(uidvalidity=7)
        self.assertEqual(len(report['messages']), 6)

    def test_a_uidvalidity_mismatch_fetches_nothing_and_carries_the_new_value(self):
        with FakeImapServer(messages=MAILBOX, uidvalidity=99) as server:
            with self.assertRaises(UidValidityMismatch) as caught:
                run_sync_pass(config_for(server), SENT, after_uid=3, uidvalidity=7)
            commands = server.commands
        self.assertEqual((caught.exception.uidvalidity, caught.exception.expected), (99, 7))
        self.assertIn('99', str(caught.exception))
        self.assertNotIn('UID FETCH', commands)
        self.assertNotIn('UID SEARCH', commands)

    def test_a_fetch_function_that_ignores_the_check_is_still_refused_on_a_mismatch(self):
        def fetch_fn(config, after_uid, limit, **kwargs):
            return FetchResult(uidvalidity=8, messages=[(1, REPLY)])

        with self.assertRaises(UidValidityMismatch) as caught:
            run_sync_pass(None, SENT, uidvalidity=7, fetch_fn=fetch_fn)
        self.assertEqual(caught.exception.uidvalidity, 8)

    def test_only_read_only_commands_reach_the_server_and_the_mailbox_is_examined(self):
        report, server = self.run_pass()
        self.assertTrue(set(server.commands) <= READ_ONLY, server.commands)
        for forbidden in ('STORE', 'UID STORE', 'EXPUNGE', 'APPEND', 'DELETE', 'SELECT'):
            self.assertNotIn(forbidden, server.commands)
        self.assertEqual(server.sessions[0]['selected'][0], 'EXAMINE')
        self.assertEqual(set(server.sessions[0]['fetch_items']), {'(BODY.PEEK[])'})
        self.assertEqual(server.appended, {})

    def test_since_resolves_the_start_on_the_open_connection_and_moves_the_cursor_to_it(self):
        dates = {uid: datetime.date(2025, 6, 1) for uid in MAILBOX}
        with FakeImapServer(messages=MAILBOX, dates=dates) as server:
            report = run_sync_pass(config_for(server), SENT, since=datetime.date(2026, 1, 1))
        self.assertEqual((report['messages'], report['after_uid']), ([], 6))
        self.assertEqual(len(server.sessions), 1)
        self.assertTrue(set(server.commands) <= READ_ONLY, server.commands)

    def test_since_and_a_nonzero_after_uid_are_refused_before_any_connection(self):
        fetch_fn = mock.Mock()
        with self.assertRaises(ValueError):
            run_sync_pass(None, SENT, after_uid=2, since=datetime.date(2026, 1, 1), fetch_fn=fetch_fn)
        fetch_fn.assert_not_called()
        for bad in ('2026-01-01', datetime.datetime(2026, 1, 1)):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                fetch_new(ImapConfig(host='127.0.0.1', port=1, security='none', user='u', password='p'), since=bad)

    def test_a_wrong_password_raises_a_scrubbed_fetch_error(self):
        with FakeImapServer(messages=MAILBOX, echo_password=True) as server:
            with self.assertRaises(FetchError) as caught:
                run_sync_pass(config_for(server, password=PASSWORD), SENT)
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertIn('AUTHENTICATIONFAILED', str(caught.exception))

    def test_bad_arguments_raise_value_error_before_any_connection(self):
        fetch_fn = mock.Mock()
        for kwargs in ({'uidvalidity': -1}, {'uidvalidity': True}, {'uidvalidity': '7'}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                run_sync_pass(None, SENT, fetch_fn=fetch_fn, **kwargs)
        fetch_fn.assert_not_called()

    def test_the_pass_does_not_modify_the_sent_list(self):
        sent = list(SENT)
        self.run_pass()
        run_sync_pass(None, sent, fetch_fn=lambda *a, **k: FetchResult(7, []))
        self.assertEqual(sent, SENT)


class ParseSentTest(unittest.TestCase):
    def test_records_are_built_from_json_shapes(self):
        records = parse_sent([{'thread': 1, 'message_id': '<a@b>', 'to': ['x@y.z']}, {'thread': 'k', 'message_id': '<c@d>'}])
        self.assertEqual(records, [SentRecord(1, '<a@b>', ['x@y.z']), SentRecord('k', '<c@d>', [])])

    def test_bad_shapes_are_refused_by_index(self):
        bad = [
            {'thread': 'a'},
            {'message_id': '<a@b>'},
            {'thread': 'a', 'message_id': ' '},
            {'thread': 'a', 'message_id': '<a@b>', 'to': 'x@y.z'},
            {'thread': 'a', 'message_id': '<a@b>', 'to': [1]},
            'text',
        ]
        for entry in bad:
            with self.subTest(entry=entry), self.assertRaisesRegex(ValueError, 'sent record 0'):
                parse_sent([entry])
        with self.assertRaises(ValueError):
            parse_sent({'thread': 'a'})


class SyncCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.empty_env = self.path('empty.env', '')
        self.sent = self.path(
            'sent.json',
            json.dumps([{'thread': r.thread, 'message_id': r.message_id, 'to': r.to} for r in SENT]),
        )

    def path(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def env(self, server, **extra):
        values = {
            'SCOUT_ENV_FILE': self.empty_env,
            'SCOUT_IMAP_HOST': '127.0.0.1',
            'SCOUT_IMAP_PORT': str(server.port),
            'SCOUT_IMAP_SECURITY': 'none',
            'SCOUT_IMAP_USER': 'scout',
            'SCOUT_IMAP_PASSWORD': 'secret',
        }
        values.update(extra)
        return values

    def run_cli(self, argv, stdin='', environ=None, start=True):
        # A first `sync` must name where to start. Most tests read the whole fake mailbox on purpose, so
        # they get `--after-uid 0`; `start=False` passes argv as given (the refusal tests).
        if start and argv[:1] == ['sync'] and not {'--after-uid', '--since', '--cursor-file'} & set(argv):
            argv = [*argv, '--after-uid', '0']
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ or {}, clear=environ is not None):
            code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def read(self, name):
        with open(os.path.join(self.dir.name, name), encoding='utf-8', newline='') as handle:
            return handle.read()

    def sync_out(self, *extra, name='new.txt', messages=MAILBOX, **env_extra):
        with FakeImapServer(messages=messages) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-out', os.path.join(self.dir.name, name), *extra],
                environ=self.env(server, **env_extra),
            )
            sessions = len(server.sessions)
        return code, out, err, sessions

    def test_suppress_out_creates_a_missing_file_with_the_bounced_address(self):
        code, out, err, _ = self.sync_out()
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        self.assertEqual(self.read('new.txt'), 'bob@y.example\n')
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['empty.env', 'new.txt', 'sent.json'])

    def test_suppress_out_on_the_suppress_file_keeps_existing_lines_and_a_second_run_changes_nothing(self):
        original = '# bounced before\nCAROL@y.example\n'
        path = self.path('s.txt', original)
        argv = ['sync', '--sent', self.sent, '--suppress-file', path, '--suppress-out', path]
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, _ = self.run_cli(argv, environ=self.env(server))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        self.assertEqual(self.read('s.txt'), original + 'bob@y.example\n')
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, _ = self.run_cli(argv, environ=self.env(server))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], [])
        self.assertEqual(self.read('s.txt'), original + 'bob@y.example\n')

    def test_suppress_out_separates_from_a_last_line_without_a_newline_and_keeps_crlf(self):
        self.path('s.txt', '# c\r\ncarol@y.example')
        code, _, _, _ = self.sync_out(name='s.txt')
        self.assertEqual(code, 0)
        self.assertEqual(self.read('s.txt'), '# c\r\ncarol@y.example\nbob@y.example\n')

    def test_suppress_out_does_not_duplicate_an_address_present_in_another_case(self):
        for existing in ('BOB@y.example\n', '  Bob@Y.Example  \n'):
            with self.subTest(existing=existing):
                self.path('s.txt', existing)
                code, out, _, _ = self.sync_out(name='s.txt')
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
                self.assertEqual(self.read('s.txt'), existing)

    def test_suppress_out_writes_nothing_and_creates_nothing_when_no_address_is_new(self):
        before = sorted(os.listdir(self.dir.name))
        code, out, _, _ = self.sync_out(messages={1: REPLY, 4: DELAYED})
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], [])
        self.assertEqual(sorted(os.listdir(self.dir.name)), before)
        self.path('s.txt', '# only a comment')
        self.sync_out(name='s.txt', messages={1: REPLY})
        self.assertEqual(self.read('s.txt'), '# only a comment')

    def test_a_delayed_bounce_adds_no_line(self):
        self.path('s.txt', 'carol@y.example\n')
        code, _, _, _ = self.sync_out(name='s.txt', messages={4: DELAYED})
        self.assertEqual(code, 0)
        self.assertEqual(self.read('s.txt'), 'carol@y.example\n')

    def test_suppress_out_lists_several_addresses_sorted_and_lowercase(self):
        with mock.patch('scout_mail.__main__.run_sync_pass') as run:
            run.return_value = {'suppress': ['zed@y.example', 'amy@y.example', 'Bob@Y.example']}
            with FakeImapServer(messages={}) as server:
                code, _, _ = self.run_cli(
                    ['sync', '--sent', self.sent, '--suppress-out', os.path.join(self.dir.name, 'n.txt')],
                    environ=self.env(server),
                )
        self.assertEqual(code, 0)
        self.assertEqual(self.read('n.txt'), 'amy@y.example\nbob@y.example\nzed@y.example\n')

    def test_a_suppress_out_that_cannot_be_used_exits_three_before_any_connection(self):
        non_utf8 = os.path.join(self.dir.name, 'bin.txt')
        with open(non_utf8, 'wb') as handle:
            handle.write(b'\xff\xfe bob@y.example\n')
        for target in (self.dir.name, os.path.join(self.dir.name, 'missing-dir', 's.txt'), non_utf8):
            with self.subTest(target=target):
                with FakeImapServer(messages=MAILBOX) as server:
                    code, out, err = self.run_cli(
                        ['sync', '--sent', self.sent, '--suppress-out', target], environ=self.env(server)
                    )
                    sessions = len(server.sessions)
                self.assertEqual((code, out, sessions), (3, '', 0))
                self.assertIn('sync refused', err)
        with open(non_utf8, 'rb') as handle:
            self.assertEqual(handle.read(), b'\xff\xfe bob@y.example\n')

    @unittest.skipIf(os.geteuid() == 0, 'root can write anywhere')
    def test_a_read_only_directory_exits_three_before_any_connection(self):
        locked = os.path.join(self.dir.name, 'locked')
        os.mkdir(locked)
        os.chmod(locked, 0o500)
        self.addCleanup(os.chmod, locked, 0o700)
        with FakeImapServer(messages=MAILBOX) as server:
            code, _, _ = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-out', os.path.join(locked, 's.txt')],
                environ=self.env(server),
            )
            sessions = len(server.sessions)
        self.assertEqual((code, sessions), (3, 0))

    def test_a_write_failure_after_the_fetch_exits_four_with_the_full_report_and_the_missed_address(self):
        with mock.patch('scout_mail.__main__._write_text_atomically', side_effect=OSError('disk full')):
            code, out, err, _ = self.sync_out()
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        self.assertEqual(len(json.loads(out)['messages']), 6)
        self.assertIn('bob@y.example', err)
        self.assertNotIn('secret', out + err)
        self.assertNotIn('new.txt', os.listdir(self.dir.name))

    def test_a_failed_fetch_exits_one_and_writes_nothing(self):
        before = sorted(os.listdir(self.dir.name))
        with FakeImapServer(messages=MAILBOX, echo_password=True) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-out', os.path.join(self.dir.name, 'n.txt')],
                environ=self.env(server, SCOUT_IMAP_PASSWORD=PASSWORD),
            )
        self.assertEqual((code, out), (1, ''))
        self.assertNotIn(PASSWORD, err)
        self.assertEqual(sorted(os.listdir(self.dir.name)), before)

    def test_a_bounce_found_by_sync_is_refused_by_the_next_send(self):
        code, _, _, _ = self.sync_out(name='s.txt')
        self.assertEqual(code, 0)
        batch = self.path(
            'batch.json',
            json.dumps([{
                'id': 1, 'approved': True,
                'spec': {'from': 'Scout <scout@example.org>', 'to': 'Bob@Y.example', 'subject': 'Hi', 'body_text': 'x'},
            }]),
        )
        with FakeSmtpServer() as smtp:
            env = {
                'SCOUT_ENV_FILE': self.empty_env,
                'SCOUT_SMTP_HOST': '127.0.0.1',
                'SCOUT_SMTP_PORT': str(smtp.port),
                'SCOUT_SMTP_SECURITY': 'none',
            }
            code, out, _ = self.run_cli(
                ['send', batch, '--suppress-file', os.path.join(self.dir.name, 's.txt'), '--send'], environ=env
            )
            delivered = sum(len(s['messages']) for s in smtp.sessions)
        self.assertEqual(code, 0)
        (result,) = json.loads(out)
        self.assertEqual(result['status'], 'refused')
        self.assertIn('bob@y.example', result['detail'])
        self.assertEqual(delivered, 0)

    def test_sync_prints_the_json_report_and_exits_zero_without_smtp_settings(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(['sync', '--sent', self.sent], environ=self.env(server))
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(report['after_uid'], 6)
        self.assertEqual(report['suppress'], ['bob@y.example'])
        self.assertEqual(by_uid(report)[1]['thread'], 't-reply')

    def test_sent_may_come_from_stdin(self):
        with open(self.sent, encoding='utf-8') as handle:
            sent_text = handle.read()
        with FakeImapServer(messages={1: REPLY}) as server:
            code, out, _ = self.run_cli(['sync', '--sent', '-'], stdin=sent_text, environ=self.env(server))
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['messages'][0]['thread'], 't-reply')

    def test_after_uid_and_limit_are_honoured_and_the_cli_writes_no_files(self):
        before = sorted(os.listdir(self.dir.name))
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, _ = self.run_cli(
                ['sync', '--sent', self.sent, '--after-uid', '2', '--limit', '2'], environ=self.env(server)
            )
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual([m['uid'] for m in report['messages']], [3, 4])
        self.assertEqual(report['after_uid'], 4)
        self.assertEqual(sorted(os.listdir(self.dir.name)), before)

    def test_suppress_file_addresses_are_already_suppressed(self):
        suppress = self.path('suppress.txt', '# bounced before\nBOB@y.example\n\n')
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, _ = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-file', suppress], environ=self.env(server)
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], [])

    def test_two_suppress_files_are_both_already_suppressed_and_suppress_out_appends_nothing(self):
        # The bounced address is in the first file, then in the second: neither position may be dropped.
        for position in (0, 1):
            with self.subTest(bounced_address_in_file=position + 1):
                contents = ['bob@y.example\n', 'carol@y.example\n']
                paths = [
                    self.path('first.txt', contents[position]),
                    self.path('second.txt', contents[1 - position]),
                ]
                out_path = os.path.join(self.dir.name, 'out.txt')
                with FakeImapServer(messages=MAILBOX) as server:
                    code, out, _ = self.run_cli(
                        ['sync', '--sent', self.sent, '--suppress-file', paths[0], '--suppress-file', paths[1],
                         '--suppress-out', out_path],
                        environ=self.env(server),
                    )
                self.assertEqual(code, 0)
                self.assertEqual(json.loads(out)['suppress'], [])
                self.assertFalse(os.path.exists(out_path))

    def test_a_bounce_in_neither_of_two_suppress_files_is_reported_and_appended(self):
        first = self.path('first.txt', 'carol@y.example\n')
        second = self.path('second.txt', 'dave@y.example\n')
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, _ = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-file', first, '--suppress-file', second,
                 '--suppress-out', second],
                environ=self.env(server),
            )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        self.assertEqual(self.read('second.txt'), 'dave@y.example\nbob@y.example\n')
        self.assertEqual(self.read('first.txt'), 'carol@y.example\n')

    def test_a_missing_second_suppress_file_exits_three_naming_it_with_no_imap_session(self):
        first = self.path('first.txt', 'bob@y.example\n')
        missing = os.path.join(self.dir.name, 'absent-second.txt')
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-file', first, '--suppress-file', missing],
                environ=self.env(server),
            )
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (3, '', 0))
        self.assertIn(missing, err)

    def test_a_uidvalidity_mismatch_exits_three_with_the_new_value_and_fetches_nothing(self):
        with FakeImapServer(messages=MAILBOX, uidvalidity=42) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--uidvalidity', '7'], environ=self.env(server)
            )
            commands = server.commands
        self.assertEqual((code, out), (3, ''))
        self.assertIn('42', err)
        self.assertNotIn('UID FETCH', commands)

    def test_a_matching_uidvalidity_exits_zero(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, _, _ = self.run_cli(['sync', '--sent', self.sent, '--uidvalidity', '7'], environ=self.env(server))
        self.assertEqual(code, 0)

    def test_a_wrong_password_exits_one_and_never_prints_it(self):
        with FakeImapServer(messages=MAILBOX, echo_password=True) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent], environ=self.env(server, SCOUT_IMAP_PASSWORD=PASSWORD)
            )
        self.assertEqual((code, out), (1, ''))
        self.assertIn('failed', err)
        self.assertNotIn(PASSWORD, out + err)

    def test_missing_imap_settings_and_bad_files_exit_three_without_a_connection(self):
        def no_network(*args, **kwargs):
            raise AssertionError('opened a socket')

        base = {'SCOUT_ENV_FILE': self.empty_env}
        with mock.patch.object(socket, 'socket', side_effect=no_network), mock.patch.object(
            socket, 'create_connection', side_effect=no_network
        ):
            for argv, stdin in (
                (['sync', '--sent', self.sent], ''),  # no SCOUT_IMAP_* settings
                (['sync', '--sent', os.path.join(self.dir.name, 'absent.json')], ''),
                (['sync', '--sent', '-'], '{nope'),
                (['sync', '--sent', '-'], json.dumps([{'thread': 'a'}])),
                (['sync', '--sent', '-'], json.dumps({'thread': 'a'})),
            ):
                with self.subTest(argv=argv, stdin=stdin):
                    code, out, err = self.run_cli(argv, stdin=stdin, environ=dict(base))
                    self.assertEqual((code, out), (3, ''))
                    self.assertIn('refused', err)

    def test_a_missing_suppress_file_exits_three(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--suppress-file', os.path.join(self.dir.name, 'x')],
                environ=self.env(server),
            )
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (3, '', 0))
        self.assertIn('refused', err)

    def test_a_sync_with_no_start_is_refused_naming_both_options_and_touches_nothing(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(['sync', '--sent', self.sent], environ=self.env(server), start=False)
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (2, '', 0))
        self.assertIn('scout_mail sync: no start', err)
        self.assertIn('--since', err)
        self.assertIn('--after-uid', err)
        # No IMAP settings are needed to be refused, and nothing is created.
        code, out, err = self.run_cli(['sync', '--sent', self.sent], environ={}, start=False)
        self.assertEqual((code, out), (2, ''))
        self.assertIn('no start', err)
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['empty.env', 'sent.json'])

    def test_after_uid_zero_is_a_deliberate_full_read(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--after-uid', '0'], environ=self.env(server), start=False
            )
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([m['uid'] for m in json.loads(out)['messages']], [1, 2, 3, 4, 5, 6])

    def test_since_with_after_uid_is_refused_before_any_connection(self):
        with FakeImapServer(messages=MAILBOX) as server:
            for argv in (['--since', '2026-01-01', '--after-uid', '0'], ['--after-uid', '3', '--since', '2026-01-01']):
                with self.subTest(argv=argv):
                    code, out, err = self.run_cli(['sync', '--sent', self.sent, *argv], environ=self.env(server), start=False)
                    self.assertEqual((code, out, len(server.sessions)), (2, '', 0))
                    self.assertIn('--since cannot be combined with --after-uid', err)

    def test_since_must_be_a_strict_utc_date(self):
        for value in ('2026-1-5', '2026-13-01', '2026-02-30', '26-01-05', '2026/01/05', '2026-01-05T00:00', '', ' 2026-01-05',
                      '２０２６-01-05', '0999-01-05'):
            with self.subTest(value=value):
                code, out, err = self.run_cli(['sync', '--sent', 'a', '--since', value], environ={}, start=False)
                self.assertEqual((code, out), (2, ''))
                self.assertIn('--since needs a date written YYYY-MM-DD', err)

    def test_since_with_matches_starts_at_the_oldest_match_and_writes_no_file(self):
        dates = {1: datetime.date(2026, 1, 10), 2: datetime.date(2026, 2, 10), 3: datetime.date(2026, 3, 1),
                 4: datetime.date(2026, 3, 2), 5: datetime.date(2026, 2, 28), 6: datetime.date(2026, 3, 9)}
        with FakeImapServer(messages=MAILBOX, dates=dates) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--since', '2026-03-01'], environ=self.env(server), start=False
            )
            commands, lines = server.commands, server.lines
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        # SINCE matches UIDs 3, 4 and 6; the start is the lowest match minus one, so 5 (an older date at a
        # higher UID) is read too.
        self.assertEqual([m['uid'] for m in report['messages']], [3, 4, 5, 6])
        self.assertEqual(report['after_uid'], 6)
        untagged = [line.partition(' ')[2] for line in lines]
        self.assertIn('UID SEARCH SINCE 1-Mar-2026', untagged)
        self.assertIn('UID SEARCH UID 3:*', untagged)
        self.assertTrue(set(commands) <= READ_ONLY, commands)
        self.assertEqual(os.listdir(self.dir.name).count('cursor.json'), 0)

    def test_since_matching_nothing_reports_the_highest_uid_and_fetches_nothing(self):
        dates = {uid: datetime.date(2025, 6, 1) for uid in MAILBOX}
        with FakeImapServer(messages=MAILBOX, dates=dates) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--since', '2026-01-01'], environ=self.env(server), start=False
            )
            commands = server.commands
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual((report['messages'], report['after_uid']), ([], 6))
        self.assertNotIn('UID FETCH', commands)

    def test_since_on_an_empty_mailbox_reports_zero(self):
        with FakeImapServer(messages={}) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--since', '2026-01-01'], environ=self.env(server), start=False
            )
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(json.loads(out)['after_uid'], 0)

    def test_since_is_checked_against_a_given_uidvalidity_before_anything_is_searched(self):
        with FakeImapServer(messages=MAILBOX, uidvalidity=9) as server:
            code, out, err = self.run_cli(
                ['sync', '--sent', self.sent, '--since', '2026-01-01', '--uidvalidity', '7'],
                environ=self.env(server), start=False,
            )
            commands = server.commands
        self.assertEqual((code, out), (3, ''))
        self.assertNotIn('UID SEARCH', commands)

    def test_bad_options_exit_two_with_usage(self):
        for argv in (
            ['sync'],
            ['sync', '--sent'],
            ['sync', '--sent', 'a', '--after-uid', 'x'],
            ['sync', '--sent', 'a', '--after-uid', '-1'],
            ['sync', '--sent', 'a', '--limit', '0'],
            ['sync', '--sent', 'a', '--uidvalidity', '1.5'],
            ['sync', '--sent', 'a', '--bogus', '1'],
            ['sync', '--sent', 'a', 'extra'],
            ['sync', '--sent', 'a', '--suppress-out'],
            ['sync', '--sent', 'a', '--since'],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv, environ={})
                self.assertEqual((code, out), (2, ''))
                self.assertIn('usage:', err)

    def test_usage_mentions_sync(self):
        code, _, err = self.run_cli([], environ={})
        self.assertEqual(code, 2)
        self.assertIn('scout_mail sync', err)
        self.assertIn('--suppress-out', err)


class SyncCursorFileTest(unittest.TestCase):
    """`sync --cursor-file PATH`: the UID cursor persisted between unattended runs, through `main`."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.empty_env = self.path('empty.env', '')
        self.sent = self.path(
            'sent.json',
            json.dumps([{'thread': r.thread, 'message_id': r.message_id, 'to': r.to} for r in SENT]),
        )
        self.cursor = os.path.join(self.dir.name, 'cursor.json')

    def path(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def read_bytes(self, path):
        with open(path, 'rb') as handle:
            return handle.read()

    def stored(self):
        return json.loads(self.read_bytes(self.cursor).decode('utf-8'))

    def run_cli(self, server, *extra, environ=None, start=True):
        # The first run (no cursor file yet) must name where to start; these tests read all of the fake
        # mailbox on purpose. `start=False` passes `extra` as given.
        if start and not os.path.exists(self.cursor) and not {'--after-uid', '--since'} & set(extra):
            extra = (*extra, '--after-uid', '0')
        env = {
            'SCOUT_ENV_FILE': self.empty_env,
            'SCOUT_IMAP_HOST': '127.0.0.1',
            'SCOUT_IMAP_PORT': str(server.port),
            'SCOUT_IMAP_SECURITY': 'none',
            'SCOUT_IMAP_USER': 'scout',
            'SCOUT_IMAP_PASSWORD': 'secret',
        }
        env.update(environ or {})
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            code = main(['sync', '--sent', self.sent, *extra], stdin=io.StringIO(''), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def sync(self, messages=MAILBOX, *extra, uidvalidity=7, environ=None):
        with FakeImapServer(messages=messages, uidvalidity=uidvalidity) as server:
            code, out, err = self.run_cli(server, '--cursor-file', self.cursor, *extra, environ=environ)
            return code, out, err, server

    def test_a_first_run_creates_the_file_with_the_reports_pair(self):
        code, out, err, _ = self.sync()
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 6})
        self.assertEqual(self.stored(), {'uidvalidity': report['uidvalidity'], 'after_uid': report['after_uid']})
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['cursor.json', 'empty.env', 'sent.json'])

    def test_a_second_run_fetches_only_newer_messages_and_the_cursor_advances(self):
        self.sync()
        newer = dict(MAILBOX)
        newer[7] = REPLY
        code, out, _, server = self.sync(newer)
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual([m['uid'] for m in report['messages']], [7])
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 7})
        self.assertTrue(any('UID 7:*' in line for line in server.lines))

    def test_a_run_with_nothing_new_leaves_the_file_byte_identical_and_untouched(self):
        self.sync()
        before = self.read_bytes(self.cursor)
        mtime = os.stat(self.cursor).st_mtime_ns
        with mock.patch('scout_mail.__main__._write_text_atomically') as write:
            code, out, _, _ = self.sync()
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['messages'], [])
        write.assert_not_called()
        self.assertEqual(self.read_bytes(self.cursor), before)
        self.assertEqual(os.stat(self.cursor).st_mtime_ns, mtime)

    def test_a_missing_file_and_an_empty_mailbox_still_pin_the_uidvalidity(self):
        code, out, _, _ = self.sync({}, uidvalidity=9)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['messages'], [])
        self.assertEqual(self.stored(), {'uidvalidity': 9, 'after_uid': 0})

    def test_a_changed_uidvalidity_exits_three_fetches_nothing_and_leaves_the_file(self):
        self.path('cursor.json', json.dumps({'uidvalidity': 7, 'after_uid': 3}))
        before = self.read_bytes(self.cursor)
        code, out, err, server = self.sync(uidvalidity=42)
        self.assertEqual((code, out), (3, ''))
        self.assertIn('42', err)
        self.assertIn(self.cursor, err)
        self.assertIn('move it aside', err)
        self.assertNotIn('UID SEARCH', server.commands)
        self.assertNotIn('UID FETCH', server.commands)
        self.assertEqual(self.read_bytes(self.cursor), before)

    def test_a_cursor_file_that_cannot_be_used_exits_three_before_any_connection(self):
        non_utf8 = b'\xff\xfe{"uidvalidity": 7, "after_uid": 1}'
        cases = [
            ('malformed json', b'{nope'),
            ('non-utf8', non_utf8),
            ('not an object', b'[7, 1]'),
            ('string value', b'{"uidvalidity": "7", "after_uid": 1}'),
            ('float value', b'{"uidvalidity": 7, "after_uid": 1.5}'),
            ('negative', b'{"uidvalidity": 7, "after_uid": -1}'),
            ('bool', b'{"uidvalidity": true, "after_uid": 1}'),
            ('null', b'{"uidvalidity": 7, "after_uid": null}'),
            ('missing key', b'{"uidvalidity": 7}'),
            ('extra key', b'{"uidvalidity": 7, "after_uid": 1, "x": 2}'),
            ('empty file', b''),
        ]
        for label, content in cases:
            with self.subTest(case=label):
                with open(self.cursor, 'wb') as handle:
                    handle.write(content)
                code, out, err, server = self.sync()
                self.assertEqual((code, out, len(server.sessions)), (3, '', 0))
                self.assertIn('refused', err)
                self.assertEqual(self.read_bytes(self.cursor), content)

    def test_a_cursor_file_that_is_a_directory_or_in_a_missing_directory_exits_three(self):
        for target in (self.dir.name, os.path.join(self.dir.name, 'missing', 'c.json')):
            with self.subTest(target=target):
                self.cursor = target
                code, out, _, server = self.sync()
                self.assertEqual((code, out, len(server.sessions)), (3, '', 0))

    @unittest.skipIf(os.geteuid() == 0, 'root can write anywhere')
    def test_an_unwritable_directory_exits_three_before_any_connection(self):
        locked = os.path.join(self.dir.name, 'locked')
        os.mkdir(locked)
        os.chmod(locked, 0o500)
        self.addCleanup(os.chmod, locked, 0o700)
        self.cursor = os.path.join(locked, 'c.json')
        code, out, _, server = self.sync()
        self.assertEqual((code, out, len(server.sessions)), (3, '', 0))

    def test_an_existing_file_refuses_a_start_option_and_uidvalidity_never_goes_with_it(self):
        self.path('cursor.json', json.dumps({'uidvalidity': 7, 'after_uid': 3}))
        before = self.read_bytes(self.cursor)
        for extra in (['--after-uid', '2'], ['--after-uid', '0'], ['--since', '2026-01-01'], ['--uidvalidity', '7']):
            with self.subTest(extra=extra):
                code, out, err, server = self.sync(MAILBOX, *extra)
                self.assertEqual((code, out, len(server.sessions)), (2, '', 0))
                self.assertIn('usage:', err)
                self.assertEqual(self.read_bytes(self.cursor), before)

    def test_a_missing_file_takes_a_start_option_but_never_uidvalidity(self):
        for extra in (['--uidvalidity', '7'], ['--uidvalidity', '7', '--after-uid', '0']):
            with self.subTest(extra=extra):
                code, out, err, server = self.sync(MAILBOX, *extra)
                self.assertEqual((code, out, len(server.sessions)), (2, '', 0))
                self.assertIn('--uidvalidity', err)
                self.assertFalse(os.path.exists(self.cursor))
        code, out, err, _ = self.sync(MAILBOX, '--after-uid', '2')
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([m['uid'] for m in json.loads(out)['messages']], [3, 4, 5, 6])
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 6})

    def test_a_missing_file_with_no_start_is_refused_before_any_connection(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, out, err = self.run_cli(server, '--cursor-file', self.cursor, start=False)
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (2, '', 0))
        self.assertIn('--since', err)
        self.assertIn('--after-uid', err)
        self.assertFalse(os.path.exists(self.cursor))

    def test_a_missing_file_with_since_writes_the_resolved_cursor(self):
        dates = {uid: datetime.date(2026, 3, uid) for uid in MAILBOX}  # UID 1 on 1 March ... UID 6 on 6 March
        with FakeImapServer(messages=MAILBOX, dates=dates) as server:
            code, out, err = self.run_cli(server, '--cursor-file', self.cursor, '--since', '2026-03-04')
            commands = server.commands
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([m['uid'] for m in json.loads(out)['messages']], [4, 5, 6])
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 6})
        self.assertTrue(set(commands) <= READ_ONLY, commands)

    def test_since_matching_nothing_writes_the_highest_uid_so_the_next_run_does_not_read_the_history(self):
        dates = {uid: datetime.date(2025, 12, 1) for uid in MAILBOX}  # every message is old
        with FakeImapServer(messages=MAILBOX, dates=dates) as server:
            code, out, err = self.run_cli(server, '--cursor-file', self.cursor, '--since', '2026-03-04')
        self.assertEqual((code, err), (0, ''))
        report = json.loads(out)
        self.assertEqual((report['messages'], report['after_uid']), ([], 6))
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 6})
        newer = dict(MAILBOX)
        newer[7] = REPLY
        code, out, _, server = self.sync(newer)  # the next run, no start option: the file is the start
        self.assertEqual(code, 0)
        self.assertEqual([m['uid'] for m in json.loads(out)['messages']], [7])
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 7})

    def test_an_empty_cursor_file_path_is_a_usage_error(self):
        with FakeImapServer(messages=MAILBOX) as server:
            code, _, err = self.run_cli(server, '--cursor-file', '')
        self.assertEqual(code, 2)
        self.assertIn('usage:', err)

    def test_a_suppress_out_failure_exits_four_prints_the_report_and_leaves_the_cursor(self):
        original = {'uidvalidity': 7, 'after_uid': 2}
        self.path('cursor.json', json.dumps(original))
        before = self.read_bytes(self.cursor)
        suppress = os.path.join(self.dir.name, 'new.txt')
        real = _main_module._write_text_atomically

        def fail_for_suppress(path, text, prefix='.suppress-out-'):
            if path == suppress:
                raise OSError('disk full')
            return real(path, text, prefix=prefix)

        with mock.patch('scout_mail.__main__._write_text_atomically', side_effect=fail_for_suppress):
            code, out, err, _ = self.sync(MAILBOX, '--suppress-out', suppress)
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        self.assertIn('bob@y.example', err)
        self.assertIn('NOT advanced', err)
        self.assertEqual(self.read_bytes(self.cursor), before)
        self.assertEqual(self.stored(), original)

    def test_a_failed_fetch_exits_one_and_writes_nothing(self):
        before = sorted(os.listdir(self.dir.name))
        with FakeImapServer(messages=MAILBOX, echo_password=True) as server:
            code, out, err = self.run_cli(
                server, '--cursor-file', self.cursor, environ={'SCOUT_IMAP_PASSWORD': PASSWORD}
            )
        self.assertEqual((code, out), (1, ''))
        self.assertNotIn(PASSWORD, err)
        self.assertEqual(sorted(os.listdir(self.dir.name)), before)

    def test_a_failed_fetch_leaves_an_existing_cursor_unchanged(self):
        self.path('cursor.json', json.dumps({'uidvalidity': 7, 'after_uid': 2}))
        before = self.read_bytes(self.cursor)
        with FakeImapServer(messages=MAILBOX, echo_password=True) as server:
            code, _, _ = self.run_cli(server, '--cursor-file', self.cursor, environ={'SCOUT_IMAP_PASSWORD': PASSWORD})
        self.assertEqual(code, 1)
        self.assertEqual(self.read_bytes(self.cursor), before)

    def test_a_cursor_write_failure_exits_four_with_the_report_and_the_pair_on_stderr(self):
        with mock.patch('scout_mail.__main__._write_text_atomically', side_effect=OSError('disk full')):
            code, out, err, _ = self.sync()
        self.assertEqual(code, 4)
        self.assertEqual(len(json.loads(out)['messages']), 6)
        self.assertIn(self.cursor, err)
        self.assertIn('{"uidvalidity": 7, "after_uid": 6}', err)
        self.assertNotIn('secret', out + err)
        self.assertFalse(os.path.exists(self.cursor))

    def test_a_round_trip_with_suppress_file_and_suppress_out_does_not_re_report_and_keeps_the_suppress_file(self):
        suppress = self.path('s.txt', '# bounced before\ncarol@y.example\n')
        extra = ('--suppress-file', suppress, '--suppress-out', suppress)
        code, out, _, _ = self.sync(MAILBOX, *extra)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)['suppress'], ['bob@y.example'])
        after_first = self.read_bytes(suppress)
        self.assertEqual(after_first, b'# bounced before\ncarol@y.example\nbob@y.example\n')
        code, out, _, server = self.sync(MAILBOX, *extra)
        self.assertEqual(code, 0)
        report = json.loads(out)
        self.assertEqual((report['messages'], report['suppress']), ([], []))
        self.assertEqual(self.read_bytes(suppress), after_first)
        self.assertEqual(self.stored(), {'uidvalidity': 7, 'after_uid': 6})

    def test_usage_mentions_cursor_file(self):
        out, err = io.StringIO(), io.StringIO()
        main([], stdin=io.StringIO(''), stdout=out, stderr=err)
        self.assertIn('--cursor-file', err.getvalue())


if __name__ == '__main__':
    unittest.main()
