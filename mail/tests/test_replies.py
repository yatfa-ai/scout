import hashlib
import io
import json
import os
import tempfile
import unittest
from unittest import mock

from scout_mail import SentRecord, SmtpConfig, parse_sent, run_send_pass, run_sync_pass
from scout_mail import __main__ as _main_module
from scout_mail.__main__ import main
from scout_mail.syncpass import _date_of, _text_of

from .fake_imap import FakeImapServer
from .fake_smtp import FakeSmtpServer
from .test_inbound import crlf, dsn
from .test_sendpass import item
from .test_syncpass import config_for

KEYS = ['network', 'text', 'ts', 'kind', 'person', 'draft', 'url', 'id']

SENT = [
    {'thread': 't1', 'message_id': '<s1a@scout.example>', 'to': ['alice@example.net'],
     'ledger': {'network': 'linkedin', 'person': 'p-old'}},
    {'thread': 't1', 'message_id': '<s1b@scout.example>', 'to': ['alice@example.net'],
     'ledger': {'network': 'x', 'person': 'p-ann', 'draft': '12', 'url': 'https://x.example/1'}},
    {'thread': 't-bare', 'message_id': '<s2@scout.example>', 'to': ['bob@y.example']},
    {'thread': 'tb', 'message_id': '<orig@scout.example>', 'to': ['carl@y.example'], 'ledger': {'network': 'linkedin'}},
    {'thread': 't3', 'message_id': '<s3@scout.example>', 'to': ['erin@z.example'], 'ledger': {'network': 'reddit'}},
    {'thread': 't4', 'message_id': '<s4@scout.example>', 'to': ['erin@z.example'], 'ledger': {'network': 'reddit'}},
]

REPLY = crlf(
    'From: Alice <alice@example.net>\nSubject: Re: Hello\nDate: Sun, 13 Dec 2026 12:30:00 +0200\n'
    'Message-ID: <r1@example.net>\nIn-Reply-To: <s1a@scout.example>\n\nThanks, sounds good.\n\n> quoted original\n'
)
AUTO = crlf(
    'From: alice@example.net\nSubject: Away\nMessage-ID: <a1@example.net>\nAuto-Submitted: auto-replied\n'
    'In-Reply-To: <s1a@scout.example>\n\nOut of office.\n'
)
BOUNCE = dsn()  # carl's thread is found through the embedded original <orig@scout.example>
UNRELATED = crlf('From: spam@elsewhere.example\nSubject: Buy\nMessage-ID: <u1@elsewhere.example>\n\nhi\n')
AMBIGUOUS = crlf(
    'From: erin@z.example\nSubject: ?\nMessage-ID: <e1@z.example>\nIn-Reply-To: <unknown@z.example>\n\nwho?\n'
)
NO_LEDGER = crlf(
    'From: bob@y.example\nSubject: Re\nMessage-ID: <b1@y.example>\nIn-Reply-To: <s2@scout.example>\n\nhello\n'
)
EMPTY_TEXT = crlf(
    'From: alice@example.net\nSubject: Re\nMessage-ID: <r2@example.net>\nIn-Reply-To: <s1a@scout.example>\n\n\n'
)

MAILBOX = {1: REPLY, 2: AUTO, 3: BOUNCE, 4: UNRELATED, 5: AMBIGUOUS, 6: NO_LEDGER, 7: EMPTY_TEXT}


def row_id(message_id):
    return 'mail-' + hashlib.sha256(message_id.encode('utf-8')).hexdigest()[:16]


class LedgerPassthroughTest(unittest.TestCase):
    def send(self, items):
        records = []
        with FakeSmtpServer() as server:
            cfg = SmtpConfig(host='127.0.0.1', port=server.port, security='none')
            results = run_send_pass(items, cfg, send=True, on_sent=records.append)
        return results, records

    def test_a_ledger_is_copied_into_the_sent_record(self):
        ledger = {'network': 'linkedin', 'person': 'p-ann', 'draft': '9', 'url': 'https://example.test/p'}
        results, records = self.send([item(1, ledger=ledger)])
        self.assertEqual(results[0]['status'], 'sent')
        self.assertEqual(records[0]['ledger'], ledger)
        self.assertEqual(sorted(records[0]), ['ledger', 'message_id', 'thread', 'to'])

    def test_a_record_without_a_ledger_is_byte_for_byte_what_it_was(self):
        _, records = self.send([item(1)])
        self.assertEqual(sorted(records[0]), ['message_id', 'thread', 'to'])

    def test_a_bad_ledger_refuses_that_item_only_and_names_the_key_never_the_value(self):
        secret = 'SECRET-VALUE-42'
        bad = {
            'unknown key': ({'network': 'x', 'colour': secret}, 'colour'),
            'non-string value': ({'network': 'x', 'person': 5}, 'person'),
            'empty value': ({'network': 'x', 'url': ''}, 'url'),
            'blank value': ({'network': '  '}, 'network'),
            'missing network': ({'person': secret}, 'network'),
            'not an object': ([secret], 'JSON object'),
        }
        for name, (ledger, needle) in bad.items():
            with self.subTest(name):
                results, records = self.send([item(1, ledger=ledger), item(2)])
                self.assertEqual([r['status'] for r in results], ['refused', 'sent'])
                self.assertIn(needle, results[0]['detail'])
                self.assertNotIn(secret, results[0]['detail'])
                self.assertEqual(len(records), 1)

    def test_a_dry_run_refuses_a_bad_ledger_too(self):
        results = run_send_pass([item(1, ledger={'person': 'p'})])
        self.assertEqual(results[0]['status'], 'refused')

    def test_parse_sent_accepts_a_ledger_and_the_record_carries_it(self):
        records = parse_sent([{'thread': 'a', 'message_id': '<a@b>', 'ledger': {'network': 'x', 'person': 'p'}}])
        self.assertEqual(records, [SentRecord('a', '<a@b>', [], {'network': 'x', 'person': 'p'})])
        self.assertIsNone(parse_sent([{'thread': 'a', 'message_id': '<a@b>'}])[0].ledger)

    def test_parse_sent_refuses_a_bad_ledger_by_index(self):
        for ledger in ({'person': 'p'}, {'network': 'x', 'bad': 'v'}, {'network': 1}, {'network': 'x', 'url': ''}, 'x'):
            with self.subTest(ledger=ledger), self.assertRaisesRegex(ValueError, 'sent record 1: ledger'):
                parse_sent([{'thread': 'a', 'message_id': '<a@b>'}, {'thread': 'a', 'message_id': '<c@d>', 'ledger': ledger}])

    def test_send_sent_out_writes_the_ledger_and_sync_sent_reads_it_back(self):
        with tempfile.TemporaryDirectory() as directory, FakeSmtpServer() as server:
            out_path = os.path.join(directory, 'sent.json')
            env = {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}
            batch = json.dumps([item(1, ledger={'network': 'x', 'person': 'p-ann'}), item(2)])
            with mock.patch.dict(os.environ, env, clear=True):
                code = main(['send', '-', '--send', '--sent-out', out_path], stdin=io.StringIO(batch),
                            stdout=io.StringIO(), stderr=io.StringIO())
            with open(out_path, encoding='utf-8') as handle:
                stored = json.load(handle)
        self.assertEqual(code, 0)
        self.assertEqual(stored[0]['ledger'], {'network': 'x', 'person': 'p-ann'})
        self.assertNotIn('ledger', stored[1])
        self.assertEqual(parse_sent(stored)[0].ledger, {'network': 'x', 'person': 'p-ann'})


class ReportTextAndDateTest(unittest.TestCase):
    def test_text_is_the_first_plain_part_decoded_and_stripped(self):
        raw = crlf(
            'From: a@b\nMIME-Version: 1.0\nContent-Type: multipart/alternative; boundary=XX\n\n'
            '--XX\nContent-Type: text/plain; charset=utf-8\nContent-Transfer-Encoding: quoted-printable\n\n'
            ' h=C3=A9llo \n--XX\nContent-Type: text/plain; charset=utf-8\n\nsecond\n--XX\n'
            'Content-Type: text/html\n\n<p>html</p>\n--XX--\n'
        )
        self.assertEqual(_text_of(raw), 'héllo')

    def test_text_is_none_without_a_plain_part_and_empty_for_an_empty_one(self):
        self.assertIsNone(_text_of(crlf('From: a@b\nContent-Type: text/html\n\n<p>x</p>\n')))
        self.assertEqual(_text_of(crlf('From: a@b\n\n\n')), '')

    def test_date_is_utc_and_none_when_absent_or_unparseable(self):
        self.assertEqual(_date_of(crlf('Date: Sun, 13 Dec 2026 12:30:45 +0200\n\nx\n')), '2026-12-13 10:30')
        self.assertEqual(_date_of(crlf('Date: Sun, 13 Dec 2026 23:59:00 -0100\n\nx\n')), '2026-12-14 00:59')
        self.assertIsNone(_date_of(crlf('From: a@b\n\nx\n')))
        self.assertIsNone(_date_of(crlf('Date: not a date\n\nx\n')))

    def test_every_report_message_carries_text_and_date(self):
        with FakeImapServer(messages=MAILBOX) as server:
            report = run_sync_pass(config_for(server), parse_sent(SENT))
        first = report['messages'][0]
        self.assertEqual(first['text'], 'Thanks, sounds good.\n\n> quoted original')
        self.assertEqual(first['date'], '2026-12-13 10:30')
        self.assertTrue(all('text' in m and 'date' in m for m in report['messages']))


class RepliesOutCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.empty_env = self.path('empty.env', '')
        self.sent = self.path('sent.json', json.dumps(SENT))
        self.out = os.path.join(self.dir.name, 'r.jsonl')
        self.cursor = os.path.join(self.dir.name, 'cursor.json')

    def path(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def read(self, path):
        with open(path, encoding='utf-8', newline='') as handle:
            return handle.read()

    def sync(self, *extra, messages=MAILBOX, sent=None):
        env = {
            'SCOUT_ENV_FILE': self.empty_env, 'SCOUT_IMAP_HOST': '127.0.0.1', 'SCOUT_IMAP_SECURITY': 'none',
            'SCOUT_IMAP_USER': 'scout', 'SCOUT_IMAP_PASSWORD': 'secret',
        }
        out, err = io.StringIO(), io.StringIO()
        if not (os.path.exists(self.cursor) and '--cursor-file' in extra):  # a first run names its start
            extra = (*extra, '--after-uid', '0')
        with FakeImapServer(messages=messages) as server:
            env['SCOUT_IMAP_PORT'] = str(server.port)
            with mock.patch.dict(os.environ, env, clear=True):
                code = main(['sync', '--sent', sent or self.sent, *extra], stdin=io.StringIO(''), stdout=out, stderr=err)
            sessions = len(server.sessions)
        return code, out.getvalue(), err.getvalue(), sessions

    def lines(self):
        return [json.loads(line) for line in self.read(self.out).splitlines()]

    def test_a_matched_reply_writes_one_line_with_the_pinned_keys_and_the_derived_id(self):
        code, _, err, _ = self.sync('--replies-out', self.out)
        self.assertEqual(code, 0)
        (line,) = self.lines()
        self.assertEqual(list(line), KEYS)
        self.assertEqual(line, {
            'network': 'x', 'text': 'Thanks, sounds good.\n\n> quoted original', 'ts': '2026-12-13 10:30',
            'kind': 'reply', 'person': 'p-ann', 'draft': '12', 'url': 'https://x.example/1',
            'id': row_id('<r1@example.net>'),
        })
        self.assertTrue(all(isinstance(value, str) for value in line.values()))

    def test_a_reply_without_a_date_or_optional_ledger_keys_omits_them(self):
        sent = self.path('s2.json', json.dumps([SENT[3]]))
        raw = crlf('From: carl@y.example\nMessage-ID: <c1@y.example>\nIn-Reply-To: <orig@scout.example>\n\nhi\n')
        code, _, _, _ = self.sync('--replies-out', self.out, messages={1: raw}, sent=sent)
        self.assertEqual(code, 0)
        (line,) = self.lines()
        self.assertEqual(list(line), ['network', 'text', 'kind', 'id'])

    def test_running_the_same_mailbox_twice_appends_nothing_the_second_time(self):
        self.sync('--replies-out', self.out)
        first = self.read(self.out)
        code, _, _, _ = self.sync('--replies-out', self.out)
        self.assertEqual(code, 0)
        self.assertEqual(self.read(self.out), first)
        self.assertEqual(len(first.splitlines()), 1)

    def test_the_same_message_at_another_uid_is_the_same_row_and_equal_texts_are_two_rows(self):
        self.sync('--replies-out', self.out, messages={1: REPLY})
        moved = {9: REPLY}
        code, _, _, _ = self.sync('--replies-out', self.out, messages=moved)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.lines()), 1)
        twin = REPLY.replace(b'<r1@example.net>', b'<r1-twin@example.net>')
        self.sync('--replies-out', self.out, messages={1: REPLY, 2: twin})
        lines = self.lines()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]['text'], lines[1]['text'])
        self.assertEqual(lines[1]['id'], row_id('<r1-twin@example.net>'))

    def test_a_new_reply_is_appended_after_the_lines_already_there_and_unknown_lines_are_kept(self):
        self.path('r.jsonl', '# note\n{"id": "mine", "network": "x", "text": "t"}')
        code, _, _, _ = self.sync('--replies-out', self.out)
        self.assertEqual(code, 0)
        text = self.read(self.out)
        self.assertTrue(text.startswith('# note\n{"id": "mine", "network": "x", "text": "t"}\n{"network"'))
        self.assertEqual(len(text.splitlines()), 3)

    def test_other_messages_write_nothing_and_are_counted_on_one_stderr_line(self):
        code, _, err, _ = self.sync('--replies-out', self.out)
        self.assertEqual(code, 0)
        self.assertEqual(len(self.lines()), 1)
        notes = [line for line in err.splitlines() if 'not written' in line]
        self.assertEqual(len(notes), 1)
        for fragment in ('not a reply 3', 'ambiguous thread 1', 'no ledger 1', 'empty text 1'):
            self.assertIn(fragment, notes[0])

    def test_auto_reply_bounce_and_unrelated_alone_write_nothing_and_create_no_file(self):
        code, _, err, _ = self.sync('--replies-out', self.out, messages={2: AUTO, 3: BOUNCE, 4: UNRELATED})
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.out))
        self.assertIn('not a reply 3', err)

    def test_a_thread_shared_by_two_sends_takes_the_newest_ledger_that_has_one(self):
        code, _, _, _ = self.sync('--replies-out', self.out, messages={1: REPLY})
        self.assertEqual(self.lines()[0]['network'], 'x')
        # The newest record of the thread has no ledger: the last one WITH a ledger still wins.
        sent = self.path('s3.json', json.dumps(SENT[:2] + [{'thread': 't1', 'message_id': '<s1c@scout.example>', 'to': []}]))
        os.unlink(self.out)
        self.sync('--replies-out', self.out, messages={1: REPLY}, sent=sent)
        self.assertEqual(self.lines()[0]['person'], 'p-ann')

    def test_the_printed_report_is_the_same_with_or_without_the_flag(self):
        _, with_flag, _, _ = self.sync('--replies-out', self.out)
        _, without, _, _ = self.sync()
        self.assertEqual(with_flag, without)

    def test_a_missing_directory_exits_three_before_any_connection(self):
        code, out, err, sessions = self.sync('--replies-out', os.path.join(self.dir.name, 'nope', 'r.jsonl'))
        self.assertEqual((code, out, sessions), (3, '', 0))
        self.assertIn('--replies-out directory', err)

    def test_a_file_that_is_not_utf8_exits_three_before_any_connection(self):
        with open(self.out, 'wb') as handle:
            handle.write(b'\xff\xfe\x00')
        code, _, _, sessions = self.sync('--replies-out', self.out)
        self.assertEqual((code, sessions), (3, 0))

    def test_a_write_failure_exits_four_with_the_report_and_does_not_advance_the_cursor(self):
        self.path('cursor.json', json.dumps({'uidvalidity': 7, 'after_uid': 0}))
        real = _main_module._write_text_atomically

        def fail_for_replies(path, text, prefix='.suppress-out-'):
            if path == self.out:
                raise OSError('disk full')
            return real(path, text, prefix=prefix)

        with mock.patch('scout_mail.__main__._write_text_atomically', side_effect=fail_for_replies):
            code, out, err, _ = self.sync('--replies-out', self.out, '--cursor-file', self.cursor)
        self.assertEqual(code, 4)
        self.assertEqual(len(json.loads(out)['messages']), 7)
        self.assertIn(row_id('<r1@example.net>'), err)
        self.assertIn('NOT advanced', err)
        self.assertEqual(json.loads(self.read(self.cursor)), {'uidvalidity': 7, 'after_uid': 0})
        self.assertFalse(os.path.exists(self.out))

    def test_a_successful_run_advances_the_cursor_after_the_replies_are_written(self):
        code, _, _, _ = self.sync('--replies-out', self.out, '--cursor-file', self.cursor)
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(self.read(self.cursor))['after_uid'], 7)
        self.assertEqual(len(self.lines()), 1)

    def test_the_path_must_differ_from_the_other_files_it_would_overwrite(self):
        for other in (['--suppress-out', self.sent], ['--cursor-file', self.sent], ['--suppress-file', self.sent]):
            with self.subTest(other=other):
                code, _, err, sessions = self.sync('--replies-out', self.sent, *other)
                self.assertEqual((code, sessions), (2, 0))
        code, _, _, sessions = self.sync('--replies-out', self.sent)
        self.assertEqual((code, sessions), (2, 0))

    def test_usage_mentions_replies_out(self):
        code, _, err, _ = self.sync('--bogus')
        self.assertEqual(code, 2)
        self.assertIn('--replies-out PATH', err)
        self.assertEqual(self.sync('--replies-out')[0], 2)


if __name__ == '__main__':
    unittest.main()
