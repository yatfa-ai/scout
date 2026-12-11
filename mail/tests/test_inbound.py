import unittest

from scout_mail import Inbound, build_message, classify

BASE = {
    'from': 'Scout <scout@example.org>',
    'to': 'alice@example.net',
    'subject': 'Hello',
    'body_text': 'Hi Alice.',
}


def crlf(text):
    return text.replace('\n', '\r\n').encode('ascii')


def dsn(headers='', recipients=(('bob@y.example', 'failed', '5.1.1'),), embedded='headers'):
    """A multipart/report delivery-status notification, Postfix style."""
    blocks = ''.join(
        'Final-Recipient: rfc822; %s\nAction: %s\nStatus: %s\n\n' % entry for entry in recipients
    )
    tail = {
        'headers': 'Content-Type: text/rfc822-headers\n\nMessage-ID: <orig@scout.example>\nSubject: Hello\n\n',
        'rfc822': 'Content-Type: message/rfc822\n\nMessage-ID: <orig@scout.example>\nSubject: Hello\n\nbody\n',
        'none': '',
    }[embedded]
    return crlf(
        'From: MAILER-DAEMON@mx.y.example\n'
        'To: scout@example.org\n'
        'Subject: Undelivered Mail Returned to Sender\n'
        + headers
        + 'MIME-Version: 1.0\n'
        'Content-Type: multipart/report; report-type=delivery-status; boundary="B"\n\n'
        '--B\nContent-Type: text/plain\n\nCould not deliver.\n\n'
        '--B\nContent-Type: message/delivery-status\n\n'
        'Reporting-MTA: dns; mx.y.example\n\n'
        + blocks
        + ('--B\n' + tail if tail else '')
        + '--B--\n'
    )


class ReplyTest(unittest.TestCase):
    def test_message_built_with_threading_headers_is_a_reply_with_those_ids(self):
        raw = build_message(dict(BASE, in_reply_to='<a@x>', references='<a@x>')).as_bytes()
        result = classify(raw)
        self.assertEqual(result.kind, 'reply')
        self.assertEqual(result.in_reply_to, '<a@x>')
        self.assertEqual(result.references, ['<a@x>'])
        self.assertTrue(result.message_id.startswith('<') and result.message_id.endswith('@example.org>'))

    def test_references_keep_header_order_and_brackets(self):
        result = classify(crlf('From: a@b.c\nReferences: <1@x> <2@x>\n <3@x>\n\nhi\n'))
        self.assertEqual(result.kind, 'reply')
        self.assertEqual(result.references, ['<1@x>', '<2@x>', '<3@x>'])
        self.assertIsNone(result.in_reply_to)

    def test_auto_submitted_no_is_still_a_reply(self):
        result = classify(crlf('From: a@b.c\nAuto-Submitted: no\nIn-Reply-To: <a@x>\n\nhi\n'))
        self.assertEqual(result.kind, 'reply')

    def test_plain_message_without_threading_headers_is_unrelated(self):
        result = classify(crlf('From: a@b.c\nSubject: hi\nMessage-ID: <m@x>\n\nhello\n'))
        self.assertEqual(result.kind, 'unrelated')
        self.assertEqual(result.message_id, '<m@x>')

    def test_x_auto_response_suppress_is_not_an_auto_reply_signal(self):
        result = classify(crlf('From: a@b.c\nX-Auto-Response-Suppress: All\nIn-Reply-To: <a@x>\n\nhi\n'))
        self.assertEqual(result.kind, 'reply')


class BounceTest(unittest.TestCase):
    def test_postfix_permanent_dsn_names_the_failed_address_and_original_message_id(self):
        result = classify(dsn())
        self.assertEqual(result.kind, 'bounce')
        self.assertTrue(result.permanent)
        self.assertEqual(result.bounced, ['bob@y.example'])
        self.assertEqual(result.original_message_id, '<orig@scout.example>')

    def test_original_message_id_is_read_from_an_embedded_rfc822_part(self):
        result = classify(dsn(embedded='rfc822'))
        self.assertEqual(result.original_message_id, '<orig@scout.example>')

    def test_no_embedded_part_gives_no_original_message_id(self):
        result = classify(dsn(embedded='none'))
        self.assertEqual(result.kind, 'bounce')
        self.assertIsNone(result.original_message_id)

    def test_several_recipient_blocks_list_every_failed_address(self):
        result = classify(
            dsn(
                recipients=(
                    ('Bob@Y.example', 'failed', '5.1.1'),
                    ('carol@z.example', 'failed', '5.2.2'),
                    ('dave@z.example', 'failed', '5.1.1'),
                )
            )
        )
        self.assertEqual(result.bounced, ['bob@y.example', 'carol@z.example', 'dave@z.example'])
        self.assertTrue(result.permanent)

    def test_delayed_dsn_is_a_bounce_that_is_not_permanent(self):
        result = classify(dsn(recipients=(('bob@y.example', 'delayed', '4.4.1'),)))
        self.assertEqual(result.kind, 'bounce')
        self.assertFalse(result.permanent)
        self.assertEqual(result.bounced, ['bob@y.example'])

    def test_a_dsn_mixing_failed_and_delayed_recipients_is_not_permanent(self):
        result = classify(
            dsn(recipients=(('bob@y.example', 'failed', '5.1.1'), ('carol@z.example', 'delayed', '4.4.1')))
        )
        self.assertFalse(result.permanent)
        self.assertEqual(result.bounced, ['bob@y.example', 'carol@z.example'])

    def test_failed_with_a_4xx_status_is_not_permanent(self):
        result = classify(dsn(recipients=(('bob@y.example', 'failed', '4.2.2'),)))
        self.assertFalse(result.permanent)

    def test_original_recipient_is_the_fallback_when_there_is_no_final_recipient(self):
        raw = dsn().replace(
            b'Final-Recipient: rfc822; bob@y.example', b'Original-Recipient: rfc822; Orig@Y.example'
        )
        self.assertEqual(classify(raw).bounced, ['orig@y.example'])

    def test_dsn_carrying_auto_submitted_is_still_a_bounce(self):
        result = classify(dsn(headers='Auto-Submitted: auto-replied\n'))
        self.assertEqual(result.kind, 'bounce')

    def test_a_bare_delivery_status_part_is_a_bounce_without_multipart_report(self):
        raw = crlf(
            'From: postmaster@y.example\nMIME-Version: 1.0\nContent-Type: multipart/mixed; boundary="B"\n\n'
            '--B\nContent-Type: message/delivery-status\n\n'
            'Reporting-MTA: dns; y.example\n\n'
            'Final-Recipient: rfc822; bob@y.example\nAction: failed\nStatus: 5.0.0\n\n'
            '--B--\n'
        )
        result = classify(raw)
        self.assertEqual(result.kind, 'bounce')
        self.assertEqual(result.bounced, ['bob@y.example'])

    def test_mailer_daemon_sender_without_a_delivery_status_part_is_not_guessed_a_bounce(self):
        result = classify(crlf('From: MAILER-DAEMON@y.example\nSubject: Returned mail\n\nfailed\n'))
        self.assertEqual(result.kind, 'unrelated')


class AutoReplyTest(unittest.TestCase):
    def test_vacation_reply_is_an_auto_reply(self):
        result = classify(
            crlf('From: a@b.c\nAuto-Submitted: auto-replied\nIn-Reply-To: <a@x>\n\nI am away.\n')
        )
        self.assertEqual(result.kind, 'auto_reply')
        self.assertEqual(result.in_reply_to, '<a@x>')

    def test_precedence_bulk_is_an_auto_reply(self):
        self.assertEqual(classify(crlf('From: a@b.c\nPrecedence: bulk\n\nx\n')).kind, 'auto_reply')

    def test_precedence_junk_and_auto_reply_are_auto_replies(self):
        for value in ('junk', 'Auto_Reply'):
            with self.subTest(value=value):
                self.assertEqual(classify(crlf('From: a@b.c\nPrecedence: %s\n\nx\n' % value)).kind, 'auto_reply')

    def test_other_precedence_values_are_no_signal(self):
        self.assertEqual(classify(crlf('From: a@b.c\nPrecedence: list\n\nx\n')).kind, 'unrelated')

    def test_x_autoreply_is_an_auto_reply(self):
        self.assertEqual(classify(crlf('From: a@b.c\nX-Autoreply: yes\n\nx\n')).kind, 'auto_reply')

    def test_x_autorespond_is_an_auto_reply(self):
        self.assertEqual(classify(crlf('From: a@b.c\nX-Autorespond: yes\n\nx\n')).kind, 'auto_reply')


class MalformedInputTest(unittest.TestCase):
    def test_empty_headers_only_and_binary_input_are_unrelated_and_do_not_raise(self):
        cases = {
            'empty': b'',
            'headers_only': b'Subject: hi\r\n\r\n',
            'garbage': bytes(range(256)) * 4,
            'nul_bytes': b'\x00\x00\x00',
            'only_newlines': b'\r\n\r\n\r\n',
        }
        for name, raw in cases.items():
            with self.subTest(name=name):
                result = classify(raw)
                self.assertIsInstance(result, Inbound)
                self.assertEqual(result.kind, 'unrelated')

    def test_non_bytes_input_is_unrelated(self):
        self.assertEqual(classify(None).kind, 'unrelated')
        self.assertEqual(classify(12).kind, 'unrelated')

    def test_a_delivery_status_part_with_no_recipient_block_is_a_non_permanent_bounce(self):
        raw = crlf(
            'From: x@y.z\nContent-Type: multipart/report; report-type=delivery-status; boundary="B"\n\n'
            '--B\nContent-Type: message/delivery-status\n\nReporting-MTA: dns; y.z\n\n--B--\n'
        )
        result = classify(raw)
        self.assertEqual(result.kind, 'bounce')
        self.assertEqual(result.bounced, [])
        self.assertFalse(result.permanent)


class HeaderDecodingTest(unittest.TestCase):
    def test_mixed_case_header_names_and_display_name_from_give_a_bare_lowercase_address(self):
        result = classify(crlf('fRoM: "Ann" <Ann@Example.ORG>\nSUBJECT: Hi\nin-reply-to: <a@x>\n\nx\n'))
        self.assertEqual(result.from_addr, 'ann@example.org')
        self.assertEqual(result.subject, 'Hi')
        self.assertEqual(result.kind, 'reply')

    def test_non_ascii_display_name_and_quoted_printable_subject_are_decoded(self):
        raw = (
            'From: =?utf-8?q?J=C3=BCrgen_M=C3=BCller?= <Juergen@Example.org>\r\n'
            'Subject: =?utf-8?q?Gr=C3=BC=C3=9Fe_aus_K=C3=B6ln?=\r\n'
            'In-Reply-To: <a@x>\r\n\r\nx\r\n'
        ).encode('ascii')
        result = classify(raw)
        self.assertEqual(result.from_addr, 'juergen@example.org')
        self.assertEqual(result.subject, 'Grüße aus Köln')

    def test_missing_from_and_subject_are_none(self):
        result = classify(crlf('In-Reply-To: <a@x>\n\nx\n'))
        self.assertIsNone(result.from_addr)
        self.assertIsNone(result.subject)


if __name__ == '__main__':
    unittest.main()
