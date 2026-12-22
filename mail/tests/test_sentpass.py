import contextlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from scout_mail import (
    FetchResult,
    ImapConfig,
    SentMailboxRefused,
    SentRecord,
    UidValidityMismatch,
    hand_lines,
    parse_sent,
    run_sent_pass,
    unrecorded_lines,
)
from scout_mail.__main__ import main
from scout_mail.sentpass import SKIP_REASONS, hand_id, skipped_summary

from .fake_imap import FakeImapServer
from .test_inbound import crlf

DATE = 'Date: Tue, 01 Dec 2026 10:15:42 +0200\n'  # 2026-12-01 08:15 UTC

SENT = [
    SentRecord(thread='t-a', message_id='<sent-a@scout.example>', to=['alice@example.net'],
               ledger={'network': 'email', 'person': 'alice'}),
    SentRecord(thread='t-b', message_id='<sent-b@scout.example>', to=['bob@example.net'],
               ledger={'network': 'email'}),
    SentRecord(thread='t-c', message_id='<sent-c@scout.example>', to=['carl@example.net']),
    SentRecord(thread='t-d1', message_id='<sent-shared@scout.example>', to=['dora@example.net'],
               ledger={'network': 'email', 'person': 'dora'}),
    SentRecord(thread='t-d2', message_id='<sent-shared@scout.example>', to=['dora@example.net'],
               ledger={'network': 'email', 'person': 'dora'}),
    SentRecord(thread='t-e', message_id='<sent-e@scout.example>', to=['erin@example.net'],
               ledger={'network': 'email', 'person': 'erin'}),
]


def hand(headers, body='Thanks, talk Thursday.\n', date=DATE, to='alice@example.net'):
    return crlf('From: Owner <owner@scout.example>\nTo: %s\nSubject: Re: Hello\n%s%s\n%s'
                % (to, date, headers, body))


IN_REPLY_TO = hand('Message-ID: <h1@mail.example>\nIn-Reply-To: <sent-a@scout.example>\n')
REFERENCES = hand('Message-ID: <h2@mail.example>\nIn-Reply-To: <unknown@x>\n'
                  'References: <old@x> <sent-a@scout.example> <mid@x>\n')
OWN_SEND = crlf('From: scout@scout.example\nTo: alice@example.net\nSubject: Hello\n' + DATE
                + 'Message-ID: <sent-a@scout.example>\n\nHi Alice.\n')
AMBIGUOUS = hand('Message-ID: <h3@mail.example>\nIn-Reply-To: <sent-shared@scout.example>\n', to='dora@example.net')
NO_PERSON = hand('Message-ID: <h4@mail.example>\nIn-Reply-To: <sent-b@scout.example>\n', to='Bob <Bob@Example.net>')
NO_LEDGER = hand('Message-ID: <h5@mail.example>\nIn-Reply-To: <sent-c@scout.example>\n', to='carl@example.net')
NEW_THREAD = hand('Message-ID: <h6@mail.example>\n', to='alice@example.net')  # no threading headers
ADDRESS_ONLY = hand('Message-ID: <h7@mail.example>\nIn-Reply-To: <elsewhere@x>\n', to='alice@example.net')
NO_DATE = hand('Message-ID: <h8@mail.example>\nIn-Reply-To: <sent-e@scout.example>\n', date='', to='erin@example.net')
BAD_DATE = hand('Message-ID: <h9@mail.example>\nIn-Reply-To: <sent-e@scout.example>\n', date='Date: soon\n',
                to='erin@example.net')
NO_TEXT = hand('Message-ID: <h10@mail.example>\nIn-Reply-To: <sent-e@scout.example>\n', body='', to='erin@example.net')
NO_ID = hand('In-Reply-To: <sent-e@scout.example>\n', to='erin@example.net')

MAILBOX = {1: IN_REPLY_TO, 2: REFERENCES, 3: OWN_SEND, 4: AMBIGUOUS, 5: NO_PERSON, 6: NO_LEDGER,
           7: NEW_THREAD, 8: ADDRESS_ONLY, 9: NO_DATE, 10: BAD_DATE, 11: NO_TEXT, 12: NO_ID}
READ_ONLY = {'CAPABILITY', 'LOGIN', 'EXAMINE', 'UID SEARCH', 'UID FETCH', 'LOGOUT', 'STARTTLS'}


def config_for(server, **extra):
    values = dict(host='127.0.0.1', port=server.port, security='none', user='scout', password='secret')
    values.update(extra)
    return ImapConfig(**values)


def by_uid(report):
    return {m['uid']: m for m in report['messages']}


def sent_server(messages=MAILBOX, **extra):
    return FakeImapServer(messages=messages, mailbox='Sent', **extra)


class SentPassTest(unittest.TestCase):
    def run_pass(self, **kwargs):
        with sent_server() as server:
            report = run_sent_pass(config_for(server), SENT, **kwargs)
            return report, server

    def test_the_pass_reads_the_sent_folder_read_only_and_never_the_inbound_mailbox(self):
        report, server = self.run_pass()
        self.assertEqual(server.sessions[0]['selected'], ('EXAMINE', 'Sent'))
        self.assertTrue(set(server.commands) <= READ_ONLY, server.commands)
        self.assertEqual(server.appended, {})
        self.assertEqual(len(report['messages']), 12)

    def test_an_in_reply_to_match_is_reported_with_its_thread_recipient_and_utc_date(self):
        message = by_uid(self.run_pass()[0])[1]
        self.assertEqual((message['thread'], message['how'], message['own_send']), ('t-a', 'in_reply_to', False))
        self.assertEqual((message['to_addr'], message['date']), ('alice@example.net', '2026-12-01 08:15'))
        self.assertEqual((message['message_id'], message['text']), ('<h1@mail.example>', 'Thanks, talk Thursday.'))

    def test_a_references_match_is_reported(self):
        message = by_uid(self.run_pass()[0])[2]
        self.assertEqual((message['thread'], message['how']), ('t-a', 'references'))

    def test_a_copy_of_a_journal_message_id_is_an_own_send(self):
        report, _ = self.run_pass()
        self.assertTrue(by_uid(report)[3]['own_send'])
        self.assertEqual([m['own_send'] for m in report['messages'] if m['uid'] != 3], [False] * 11)

    def test_the_first_to_address_is_bare_and_lowercase(self):
        self.assertEqual(by_uid(self.run_pass()[0])[5]['to_addr'], 'bob@example.net')

    def test_the_report_is_json_safe_and_in_uid_order(self):
        report, _ = self.run_pass()
        self.assertEqual([m['uid'] for m in report['messages']], list(range(1, 13)))
        self.assertEqual(json.loads(json.dumps(report)), report)
        self.assertEqual(set(report), {'uidvalidity', 'after_uid', 'messages'})
        self.assertEqual((report['uidvalidity'], report['after_uid']), (7, 12))

    def test_the_sent_folder_equal_to_the_mailbox_is_refused_before_any_connection(self):
        with sent_server() as server:
            for sent_mailbox in ('INBOX', 'inbox'):
                with self.assertRaises(SentMailboxRefused):
                    run_sent_pass(config_for(server, sent_mailbox=sent_mailbox), SENT)
            with self.assertRaises(ValueError):
                run_sent_pass(config_for(server, mailbox='Archive', sent_mailbox='Archive'), SENT)
            self.assertEqual(server.sessions, [])

    def test_a_uidvalidity_mismatch_fetches_nothing_and_carries_the_new_value(self):
        with sent_server(uidvalidity=99) as server:
            with self.assertRaises(UidValidityMismatch) as caught:
                run_sent_pass(config_for(server), SENT, after_uid=3, uidvalidity=7)
            commands = server.commands
        self.assertEqual((caught.exception.uidvalidity, caught.exception.expected), (99, 7))
        self.assertNotIn('UID FETCH', commands)

    def test_a_fetch_function_that_ignores_the_check_is_still_refused_on_a_mismatch(self):
        def fetch_fn(config, after_uid, limit, **kwargs):
            return FetchResult(uidvalidity=8, messages=[(1, IN_REPLY_TO)])

        with self.assertRaises(UidValidityMismatch):
            run_sent_pass(ImapConfig('h', 1, 'none', 'u', 'p'), SENT, uidvalidity=7, fetch_fn=fetch_fn)

    def test_the_cursor_follows_the_returned_uids_and_a_second_pass_finds_nothing(self):
        with sent_server() as server:
            first = run_sent_pass(config_for(server), SENT, limit=5)
            second = run_sent_pass(config_for(server), SENT, after_uid=first['after_uid'], limit=100)
            third = run_sent_pass(config_for(server), SENT, after_uid=second['after_uid'])
        self.assertEqual((first['after_uid'], len(first['messages'])), (5, 5))
        self.assertEqual((second['after_uid'], len(second['messages'])), (12, 7))
        self.assertEqual((third['after_uid'], third['messages']), (12, []))

    def test_the_fetch_is_made_with_the_sent_folder_as_the_mailbox(self):
        seen = []

        def fetch_fn(config, after_uid, limit, **kwargs):
            seen.append((config.mailbox, config.sent_mailbox, kwargs))
            return FetchResult(uidvalidity=7, messages=[])

        run_sent_pass(ImapConfig('h', 1, 'none', 'u', 'p', mailbox='INBOX', sent_mailbox='Sent Items'), SENT,
                      uidvalidity=7, fetch_fn=fetch_fn)
        self.assertEqual(seen, [('Sent Items', 'Sent Items', {'expect_uidvalidity': 7})])

    def test_bad_arguments_raise_value_error_before_any_connection(self):
        with sent_server() as server:
            for kwargs in ({'after_uid': -1}, {'limit': 0}, {'uidvalidity': -2}, {'uidvalidity': True}):
                with self.assertRaises(ValueError):
                    run_sent_pass(config_for(server), SENT, **kwargs)
            self.assertEqual(server.sessions, [])


class HandLinesTest(unittest.TestCase):
    def lines(self):
        with sent_server() as server:
            report = run_sent_pass(config_for(server), SENT)
        return report, *hand_lines(report, SENT)

    def test_a_header_matched_reply_with_a_ledger_person_is_one_line_with_a_mailout_id(self):
        _, lines, _ = self.lines()
        first = lines[0]
        self.assertEqual(first, {'network': 'email', 'person': 'alice', 'text': 'Thanks, talk Thursday.',
                                 'ts': '2026-12-01 08:15', 'id': hand_id('<h1@mail.example>')})
        self.assertTrue(first['id'].startswith('mailout-') and len(first['id']) == len('mailout-') + 16)
        self.assertEqual(list(first), ['network', 'person', 'text', 'ts', 'id'])

    def test_a_references_match_is_filed_too(self):
        _, lines, _ = self.lines()
        self.assertEqual(lines[1]['id'], hand_id('<h2@mail.example>'))

    def test_a_ledger_without_a_person_gives_the_first_to_address(self):
        _, lines, _ = self.lines()
        line = lines[2]
        self.assertEqual(line, {'network': 'email', 'address': 'bob@example.net', 'text': 'Thanks, talk Thursday.',
                                'ts': '2026-12-01 08:15', 'id': hand_id('<h4@mail.example>')})
        self.assertNotIn('person', line)

    def test_exactly_the_three_filable_messages_are_written(self):
        _, lines, _ = self.lines()
        self.assertEqual([line['id'] for line in lines],
                         [hand_id('<h1@mail.example>'), hand_id('<h2@mail.example>'), hand_id('<h4@mail.example>')])

    def test_every_other_message_is_counted_under_its_reason(self):
        _, _, skipped = self.lines()
        self.assertEqual(skipped, {
            'own_send': 1,       # uid 3
            'not_a_reply': 1,    # uid 7: no threading headers (a brand-new hand thread)
            'ambiguous': 1,      # uid 4: one Message-ID under two threads
            'no_thread': 1,      # uid 8: In-Reply-To names nothing of ours (the address does not file it either)
            'address_only': 0,
            'no_ledger': 1,      # uid 6
            'no_recipient': 0,
            'empty_text': 1,     # uid 11
            'no_date': 2,        # uids 9 and 10: absent and unparseable Date
            'no_message_id': 1,  # uid 12
        })

    def test_a_message_without_a_date_is_never_given_a_default_stamp(self):
        report, lines, _ = self.lines()
        by_id = {line['id'] for line in lines}
        self.assertNotIn(hand_id('<h8@mail.example>'), by_id)
        self.assertNotIn(hand_id('<h9@mail.example>'), by_id)
        self.assertIsNone(by_uid(report)[9]['date'])

    def test_an_address_only_match_is_counted_and_never_filed(self):
        # The To address of the sent message is a journal recipient, but no header names a journal id.
        report = {'messages': [{
            'uid': 1, 'kind': 'reply', 'message_id': '<x@y>', 'to_addr': 'alice@example.net',
            'text': 'hi', 'date': '2026-12-01 08:15', 'thread': 't-a', 'how': 'address', 'candidates': [],
            'own_send': False}]}
        lines, skipped = hand_lines(report, SENT)
        self.assertEqual(lines, [])
        self.assertEqual(skipped['address_only'], 1)

    def test_a_ledger_without_a_person_and_a_message_without_a_to_address_is_counted(self):
        report = {'messages': [{
            'uid': 1, 'kind': 'reply', 'message_id': '<x@y>', 'to_addr': None,
            'text': 'hi', 'date': '2026-12-01 08:15', 'thread': 't-b', 'how': 'in_reply_to', 'candidates': [],
            'own_send': False}]}
        lines, skipped = hand_lines(report, SENT)
        self.assertEqual((lines, skipped['no_recipient']), ([], 1))

    def test_the_last_ledgered_record_of_a_thread_wins(self):
        sent = [
            SentRecord(thread='t', message_id='<one@x>', to=['a@x'], ledger={'network': 'email', 'person': 'old'}),
            SentRecord(thread='t', message_id='<two@x>', to=['a@x'], ledger={'network': 'linkedin', 'person': 'new'}),
        ]
        report = {'messages': [{
            'uid': 1, 'kind': 'reply', 'message_id': '<x@y>', 'to_addr': 'a@x', 'text': 'hi',
            'date': '2026-12-01 08:15', 'thread': 't', 'how': 'in_reply_to', 'candidates': [], 'own_send': False}]}
        lines, _ = hand_lines(report, sent)
        self.assertEqual((lines[0]['network'], lines[0]['person']), ('linkedin', 'new'))

    def test_the_same_message_twice_in_one_report_is_one_line(self):
        report, _, _ = self.lines()
        doubled = {'messages': report['messages'] + report['messages']}
        lines, _ = hand_lines(doubled, SENT)
        self.assertEqual(len(lines), 3)

    def test_the_summary_names_only_the_reasons_that_happened(self):
        none = {key: 0 for _, key in SKIP_REASONS}
        self.assertEqual(skipped_summary({**none, 'own_send': 2, 'no_date': 1}), 'own send 2, no date 1')
        self.assertEqual(skipped_summary(none), '')


MULTI_TO = hand('Message-ID: <h20@mail.example>\n', to='Zed <Zed@Gmail.com>, ann@corp.example, zed@gmail.com')
NO_TO = crlf('From: Owner <owner@scout.example>\nSubject: Hi\n' + DATE + 'Message-ID: <h21@mail.example>\n\nHello.\n')
UNREC_MAILBOX = {**MAILBOX, 13: MULTI_TO, 14: NO_TO}


class UnrecordedLinesTest(unittest.TestCase):
    def lines(self, messages=UNREC_MAILBOX):
        with sent_server(messages=messages) as server:
            report = run_sent_pass(config_for(server), SENT)
        return report, unrecorded_lines(report, SENT)

    def test_to_addrs_lists_every_to_address_lowercase_without_repeats(self):
        report, _ = self.lines()
        self.assertEqual(by_uid(report)[13]['to_addrs'], ['zed@gmail.com', 'ann@corp.example'])
        self.assertEqual(by_uid(report)[13]['to_addr'], 'zed@gmail.com')
        self.assertEqual(by_uid(report)[14]['to_addrs'], [])

    def test_exactly_the_messages_no_header_files_are_written(self):
        _, lines = self.lines()
        self.assertEqual([line['id'] for line in lines], [
            hand_id('<h3@mail.example>'),    # uid 4: ambiguous thread
            hand_id('<h5@mail.example>'),    # uid 6: header match, thread has no ledger
            hand_id('<h6@mail.example>'),    # uid 7: a brand-new hand thread
            hand_id('<h7@mail.example>'),    # uid 8: In-Reply-To names nothing of ours
            hand_id('<h10@mail.example>'),   # uid 11: header matched, empty text (hand_lines leaves it out)
            hand_id('<h20@mail.example>'),   # uid 13
        ])

    def test_a_line_carries_the_full_to_list_subject_text_and_the_utc_minute(self):
        _, lines = self.lines()
        self.assertEqual(lines[-1], {
            'id': hand_id('<h20@mail.example>'), 'message_id': '<h20@mail.example>',
            'to': ['zed@gmail.com', 'ann@corp.example'], 'subject': 'Re: Hello',
            'text': 'Thanks, talk Thursday.', 'ts': '2026-12-01 08:15'})
        self.assertEqual(list(lines[-1]), ['id', 'message_id', 'to', 'subject', 'text', 'ts'])

    def test_a_message_hand_lines_files_or_that_is_an_own_send_is_never_a_line(self):
        report, lines = self.lines()
        ids = {line['id'] for line in lines}
        for filed in hand_lines(report, SENT)[0]:
            self.assertNotIn(filed['id'], ids)
        self.assertNotIn(hand_id('<sent-a@scout.example>'), ids)

    def test_a_message_without_a_message_id_a_to_address_or_a_parseable_date_is_never_a_line(self):
        _, lines = self.lines()
        ids = {line['id'] for line in lines}
        self.assertNotIn(hand_id('<h21@mail.example>'), ids)   # no To
        self.assertNotIn(hand_id('<h8@mail.example>'), ids)    # no Date
        self.assertNotIn(hand_id('<h9@mail.example>'), ids)    # unparseable Date
        self.assertEqual(len(ids), len(lines))                 # uid 12 (no Message-ID) is absent too

    def test_the_same_message_twice_in_one_report_is_one_line(self):
        _, lines = self.lines(messages={1: MULTI_TO, 2: MULTI_TO})
        self.assertEqual([line['id'] for line in lines], [hand_id('<h20@mail.example>')])


class SentSyncCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.empty_env = self.path('empty.env', '')
        self.sent = self.path('sent.json', json.dumps([
            {'thread': r.thread, 'message_id': r.message_id, 'to': r.to, **({'ledger': r.ledger} if r.ledger else {})}
            for r in SENT]))
        self.cursor = os.path.join(self.dir.name, 'sent-cursor.json')
        self.hand = os.path.join(self.dir.name, 'hand.jsonl')
        self.unrec = os.path.join(self.dir.name, 'unrecorded.jsonl')

    def path(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def read(self, path):
        with open(path, encoding='utf-8', newline='') as handle:
            return handle.read()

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

    def run_cli(self, server, *extra, environ=None, argv_head=None):
        argv = ['sent-sync', '--sent', self.sent, *extra] if argv_head is None else argv_head
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ if environ is not None else self.env(server), clear=True):
            code = main(argv, stdin=io.StringIO(''), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def sent_sync(self, *extra, messages=MAILBOX, uidvalidity=7, environ=None):
        with sent_server(messages=messages, uidvalidity=uidvalidity) as server:
            code, out, err = self.run_cli(server, *extra, environ=environ and {**self.env(server), **environ})
            return code, out, err, server

    def test_a_first_run_files_the_matched_messages_and_writes_the_cursor_last(self):
        code, out, err, server = self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand,
                                                '--after-uid', '0')
        self.assertEqual(code, 0, err)
        self.assertEqual(json.loads(out)['after_uid'], 12)
        lines = [json.loads(line) for line in self.read(self.hand).splitlines()]
        self.assertEqual([line['id'] for line in lines],
                         [hand_id('<h1@mail.example>'), hand_id('<h2@mail.example>'), hand_id('<h4@mail.example>')])
        self.assertEqual(json.loads(self.read(self.cursor)), {'uidvalidity': 7, 'after_uid': 12})
        self.assertIn('own send 1', err)
        self.assertTrue(set(server.commands) <= READ_ONLY)
        self.assertEqual(server.sessions[0]['selected'], ('EXAMINE', 'Sent'))

    def test_a_rerun_leaves_the_hand_out_file_and_cursor_byte_identical(self):
        self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand, '--after-uid', '0')
        before = (self.read(self.hand), self.read(self.cursor))
        code, out, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand)
        self.assertEqual((code, json.loads(out)['messages']), (0, []))
        self.assertEqual((self.read(self.hand), self.read(self.cursor)), before)

    def test_a_rerun_from_the_start_adds_no_line_the_file_already_holds(self):
        self.sent_sync('--hand-out', self.hand, '--after-uid', '0')
        before = self.read(self.hand)
        code, _, _, _ = self.sent_sync('--hand-out', self.hand, '--after-uid', '0')
        self.assertEqual((code, self.read(self.hand)), (0, before))

    def test_existing_lines_are_kept_as_they_are(self):
        self.path('hand.jsonl', '{"id": "mailout-keep", "network": "email"}')
        self.sent_sync('--hand-out', self.hand, '--after-uid', '0')
        text = self.read(self.hand)
        self.assertTrue(text.startswith('{"id": "mailout-keep", "network": "email"}\n'))
        self.assertEqual(len(text.splitlines()), 4)

    def test_without_hand_out_nothing_is_written_but_the_cursor(self):
        code, out, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--after-uid', '0')
        self.assertEqual(code, 0)
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['empty.env', 'sent-cursor.json', 'sent.json'])

    def test_a_nothing_to_write_pass_creates_no_hand_out_file(self):
        code, _, _, _ = self.sent_sync('--hand-out', self.hand, '--after-uid', '0', messages={1: OWN_SEND})
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.hand))

    def test_a_first_run_without_a_start_is_refused_naming_both_options_and_reads_nothing(self):
        with sent_server() as server:
            code, out, err = self.run_cli(server, '--sent-cursor-file', self.cursor, '--hand-out', self.hand)
            self.assertEqual(server.sessions, [])
        self.assertEqual((code, out), (2, ''))
        self.assertIn('--since', err)
        self.assertIn('--after-uid', err)
        self.assertFalse(os.path.exists(self.cursor))

    def test_an_existing_cursor_file_refuses_a_start_option_with_exit_two(self):
        self.sent_sync('--sent-cursor-file', self.cursor, '--after-uid', '0')
        before = self.read(self.cursor)
        for option in (('--since', '2026-01-01'), ('--after-uid', '3')):
            with sent_server() as server:
                code, out, err = self.run_cli(server, '--sent-cursor-file', self.cursor, *option)
                self.assertEqual(server.sessions, [])
            self.assertEqual((code, out), (2, ''))
            self.assertIn('is the start', err)
        self.assertEqual(self.read(self.cursor), before)

    def test_uidvalidity_never_goes_with_a_cursor_file_and_since_never_with_after_uid(self):
        with sent_server() as server:
            for extra in (('--sent-cursor-file', self.cursor, '--uidvalidity', '7', '--after-uid', '0'),
                          ('--since', '2026-01-01', '--after-uid', '0')):
                self.assertEqual(self.run_cli(server, *extra)[0], 2)
            self.assertEqual(server.sessions, [])

    def test_a_changed_uidvalidity_exits_three_and_leaves_the_cursor_untouched(self):
        self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand, '--after-uid', '0')
        before = (self.read(self.cursor), self.read(self.hand))
        code, out, err, server = self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand,
                                                uidvalidity=99)
        self.assertEqual((code, out), (3, ''))
        self.assertIn('99', err)
        self.assertIn('move it aside', err)
        self.assertNotIn('UID FETCH', server.commands)
        self.assertEqual((self.read(self.cursor), self.read(self.hand)), before)

    def test_a_sent_folder_equal_to_the_mailbox_exits_three_before_any_connection(self):
        for extra in ({}, {'SCOUT_IMAP_SENT_MAILBOX': 'INBOX'}, {'SCOUT_IMAP_MAILBOX': 'Sent'}):
            with sent_server() as server:
                code, out, err = self.run_cli(server, '--after-uid', '0', '--hand-out', self.hand,
                                              environ={**self.env(server), **({'SCOUT_IMAP_SENT_MAILBOX': 'INBOX'}
                                                                              if not extra else extra)})
                self.assertEqual(server.sessions, [], extra)
            self.assertEqual((code, out), (3, ''), extra)
            self.assertIn('Sent folder', err)
        self.assertFalse(os.path.exists(self.hand))

    def test_hand_out_must_differ_from_sent_and_the_cursor_file(self):
        with sent_server() as server:
            for clash in (self.sent, self.cursor):
                code, _, err = self.run_cli(server, '--sent-cursor-file', self.cursor, '--after-uid', '0',
                                            '--hand-out', clash)
                self.assertEqual(code, 2, clash)
                self.assertIn('--hand-out must differ', err)
            self.assertEqual(server.sessions, [])

    def test_a_hand_out_that_cannot_be_used_exits_three_before_any_connection(self):
        with sent_server() as server:
            missing_dir = os.path.join(self.dir.name, 'nope', 'hand.jsonl')
            code, _, err = self.run_cli(server, '--after-uid', '0', '--hand-out', missing_dir)
            self.assertEqual(server.sessions, [])
        self.assertEqual(code, 3)
        self.assertIn('--hand-out', err)

    def test_a_bad_sent_cursor_file_exits_three_naming_its_flag(self):
        self.path('sent-cursor.json', '{"after_uid": 3}')
        with sent_server() as server:
            code, _, err = self.run_cli(server, '--sent-cursor-file', self.cursor)
            self.assertEqual(server.sessions, [])
        self.assertEqual(code, 3)
        self.assertIn('--sent-cursor-file', err)

    def test_a_hand_out_write_failure_exits_four_and_the_cursor_is_not_advanced(self):
        with mock.patch.object(__import__('scout_mail.__main__', fromlist=['x']), '_record_replies',
                               side_effect=OSError('disk full')):
            code, out, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand,
                                               '--after-uid', '0')
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)['after_uid'], 12)
        self.assertIn('disk full', err)
        self.assertIn(hand_id('<h1@mail.example>'), err)
        self.assertIn('NOT advanced', err)
        self.assertFalse(os.path.exists(self.cursor))

    def unrecorded_ids(self):
        return [json.loads(line)['id'] for line in self.read(self.unrec).splitlines()]

    def test_unrecorded_out_writes_the_unmatched_messages_and_reports_the_count(self):
        code, out, err, server = self.sent_sync('--sent-cursor-file', self.cursor, '--hand-out', self.hand,
                                                '--unrecorded-out', self.unrec, '--after-uid', '0')
        self.assertEqual(code, 0, err)
        self.assertEqual(self.unrecorded_ids(), [hand_id('<h%d@mail.example>' % n) for n in (3, 5, 6, 7, 10)])
        self.assertIn('5 unrecorded messages written to %s' % self.unrec, err)
        self.assertEqual(json.loads(self.read(self.cursor)), {'uidvalidity': 7, 'after_uid': 12})
        self.assertTrue(set(server.commands) <= READ_ONLY)

    def test_unrecorded_out_and_hand_out_never_hold_the_same_id(self):
        self.sent_sync('--hand-out', self.hand, '--unrecorded-out', self.unrec, '--after-uid', '0')
        handed = {json.loads(line)['id'] for line in self.read(self.hand).splitlines()}
        self.assertEqual(handed & set(self.unrecorded_ids()), set())

    def test_a_rerun_leaves_the_unrecorded_file_and_cursor_byte_identical(self):
        self.sent_sync('--sent-cursor-file', self.cursor, '--unrecorded-out', self.unrec, '--after-uid', '0')
        before = (self.read(self.unrec), self.read(self.cursor))
        code, out, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--unrecorded-out', self.unrec)
        self.assertEqual((code, json.loads(out)['messages']), (0, []))
        self.assertEqual((self.read(self.unrec), self.read(self.cursor)), before)
        self.assertIn('0 unrecorded messages written', err)

    def test_a_rerun_from_the_start_adds_no_line_the_file_already_holds(self):
        self.sent_sync('--unrecorded-out', self.unrec, '--after-uid', '0')
        before = self.read(self.unrec)
        code, _, err, _ = self.sent_sync('--unrecorded-out', self.unrec, '--after-uid', '0')
        self.assertEqual((code, self.read(self.unrec)), (0, before))
        self.assertIn('0 unrecorded messages written', err)
        self.assertIn('(5 found this pass)', err)

    def test_a_nothing_to_write_pass_creates_no_unrecorded_file(self):
        code, _, err, _ = self.sent_sync('--unrecorded-out', self.unrec, '--after-uid', '0', messages={1: OWN_SEND})
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.unrec))

    def test_without_unrecorded_out_no_file_is_written(self):
        self.sent_sync('--sent-cursor-file', self.cursor, '--after-uid', '0')
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['empty.env', 'sent-cursor.json', 'sent.json'])

    def test_unrecorded_out_must_differ_from_sent_hand_out_and_the_cursor_file(self):
        with sent_server() as server:
            for clash in (self.sent, self.cursor, self.hand):
                code, _, err = self.run_cli(server, '--sent-cursor-file', self.cursor, '--after-uid', '0',
                                            '--hand-out', self.hand, '--unrecorded-out', clash)
                self.assertEqual(code, 2, clash)
                self.assertIn('--unrecorded-out must differ', err)
            self.assertEqual(server.sessions, [])

    def test_an_unrecorded_out_that_cannot_be_used_exits_three_before_any_connection(self):
        with sent_server() as server:
            code, _, err = self.run_cli(server, '--after-uid', '0',
                                        '--unrecorded-out', os.path.join(self.dir.name, 'nope', 'u.jsonl'))
            self.assertEqual(server.sessions, [])
        self.assertEqual(code, 3)
        self.assertIn('--unrecorded-out', err)

    def test_an_unrecorded_out_write_failure_exits_four_and_the_cursor_is_not_advanced(self):
        real = __import__('scout_mail.__main__', fromlist=['x'])._record_replies

        def fail_for_unrecorded(path, lines, prefix='.replies-out-'):
            if prefix == '.unrecorded-out-':
                raise OSError('disk full')
            return real(path, lines, prefix=prefix)

        with mock.patch.object(__import__('scout_mail.__main__', fromlist=['x']), '_record_replies',
                               side_effect=fail_for_unrecorded):
            code, out, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--unrecorded-out', self.unrec,
                                               '--after-uid', '0')
        self.assertEqual(code, 4)
        self.assertEqual(json.loads(out)['after_uid'], 12)
        self.assertIn('disk full', err)
        self.assertIn(hand_id('<h3@mail.example>'), err)
        self.assertIn('NOT advanced', err)
        self.assertFalse(os.path.exists(self.cursor))
        self.assertFalse(os.path.exists(self.unrec))

    def test_a_cursor_write_failure_exits_four_with_the_pair_on_stderr(self):
        with mock.patch.object(__import__('scout_mail.__main__', fromlist=['x']), '_write_text_atomically',
                               side_effect=OSError('read-only')):
            code, _, err, _ = self.sent_sync('--sent-cursor-file', self.cursor, '--after-uid', '0')
        self.assertEqual(code, 4)
        self.assertIn('"after_uid": 12', err)

    def test_a_wrong_password_exits_one_and_never_prints_it(self):
        code, out, err, _ = self.sent_sync('--after-uid', '0', environ={'SCOUT_IMAP_PASSWORD': 'wrong-pw-123'})
        self.assertEqual((code, out), (1, ''))
        self.assertNotIn('wrong-pw-123', err)

    def test_since_starts_at_the_oldest_message_dated_on_or_after_it(self):
        import datetime
        dates = {uid: datetime.date(2026, 12, 1) if uid > 10 else datetime.date(2026, 11, 1) for uid in MAILBOX}
        with sent_server(messages=MAILBOX, dates=dates) as server:
            code, out, err = self.run_cli(server, '--since', '2026-12-01', '--sent-cursor-file', self.cursor)
        self.assertEqual(code, 0, err)
        self.assertEqual([m['uid'] for m in json.loads(out)['messages']], [11, 12])

    def test_usage_mentions_sent_sync_and_bad_options_exit_two(self):
        with sent_server() as server:
            code, _, err = self.run_cli(server, '--bogus')
            self.assertEqual(code, 2)
            self.assertIn('sent-sync --sent', err)
            self.assertEqual(self.run_cli(server, '--limit', '0', '--after-uid', '0')[0], 2)
            self.assertEqual(self.run_cli(server, argv_head=['sent-sync'])[0], 2)
            self.assertEqual(server.sessions, [])


if __name__ == '__main__':
    unittest.main()
