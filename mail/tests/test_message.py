import os
import re
import tempfile
import unittest
from email import policy
from email.parser import BytesParser

from scout_mail import MessageError, build_message

BASE = {
    'from': 'Scout <scout@example.org>',
    'to': 'alice@example.net',
    'subject': 'Hello',
    'body_text': 'Hi Alice.',
}


def parse(message):
    return BytesParser(policy=policy.default).parsebytes(message.as_bytes())


def body(part):
    return part.get_content().replace('\r\n', '\n')


def spec(**extra):
    out = dict(BASE)
    out.update(extra)
    return out


class StructureTest(unittest.TestCase):
    def test_text_only_is_one_plain_part(self):
        message = parse(build_message(spec()))
        self.assertEqual(message.get_content_type(), 'text/plain')
        self.assertFalse(message.is_multipart())
        self.assertEqual(body(message), 'Hi Alice.\n')

    def test_html_adds_an_alternative_after_the_text(self):
        message = parse(build_message(spec(body_html='<p>Hi Alice.</p>')))
        self.assertEqual(message.get_content_type(), 'multipart/alternative')
        kinds = [part.get_content_type() for part in message.iter_parts()]
        self.assertEqual(kinds, ['text/plain', 'text/html'])

    def test_no_html_part_without_body_html(self):
        message = build_message(spec(signature_text='Scout'))
        self.assertNotIn('text/html', [p.get_content_type() for p in message.walk()])

    def test_signature_is_on_the_text_part_after_the_dash_separator(self):
        message = parse(build_message(spec(signature_text='Scout\nexample.org')))
        self.assertEqual(body(message), 'Hi Alice.\n\n-- \nScout\nexample.org\n')

    def test_signature_is_on_both_parts(self):
        message = parse(
            build_message(
                spec(
                    body_html='<p>Hi Alice.</p>',
                    signature_text='Scout',
                    signature_html='<p>Scout (html)</p>',
                )
            )
        )
        text, html_part = list(message.iter_parts())
        self.assertTrue(body(text).endswith('\n-- \nScout\n'))
        self.assertTrue(body(html_part).rstrip().endswith('<p>Scout (html)</p>'))

    def test_text_signature_is_carried_into_html_when_no_html_signature_is_given(self):
        message = parse(build_message(spec(body_html='<p>Hi</p>', signature_text='A & B')))
        html_part = body(list(message.iter_parts())[1])
        self.assertIn('A &amp; B', html_part)

    def test_html_signature_without_text_signature_is_refused(self):
        with self.assertRaises(MessageError):
            build_message(spec(body_html='<p>x</p>', signature_html='<p>s</p>'))

    def test_html_signature_without_html_body_is_refused(self):
        with self.assertRaises(MessageError):
            build_message(spec(signature_text='s', signature_html='<p>s</p>'))

    def test_non_ascii_text_survives_a_round_trip(self):
        message = parse(build_message(spec(body_text='caf\u00e9', subject='caf\u00e9')))
        self.assertEqual(body(message), 'caf\u00e9\n')
        self.assertEqual(message['Subject'], 'caf\u00e9')

    def test_a_non_ascii_message_is_7_bit_on_the_wire(self):
        raw = build_message(spec(body_text='Ren\u00e9 \u2014 caf\u00e9', body_html='<p>caf\u00e9</p>')).as_bytes()
        self.assertTrue(all(octet < 128 for octet in raw))
        self.assertNotIn(b'8bit', raw.lower())


class AttachmentTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def write(self, name, data):
        path = os.path.join(self.dir.name, name)
        with open(path, 'wb') as handle:
            handle.write(data)
        return path

    def attachments(self, message):
        return [p for p in parse(message).walk() if p.get_content_disposition() == 'attachment']

    def test_type_comes_from_mimetypes_and_size_is_kept(self):
        data = b'%PDF-1.4 ' + bytes(range(256)) * 3
        message = build_message(spec(attachments=[self.write('report.pdf', data)]))
        (part,) = self.attachments(message)
        self.assertEqual(part.get_content_type(), 'application/pdf')
        self.assertEqual(part.get_filename(), 'report.pdf')
        self.assertEqual(part.get_content(), data)
        self.assertEqual(len(part.get_content()), len(data))

    def test_unknown_extension_falls_back_to_octet_stream(self):
        message = build_message(spec(attachments=[self.write('blob.zzunknown', b'\x00\x01')]))
        (part,) = self.attachments(message)
        self.assertEqual(part.get_content_type(), 'application/octet-stream')

    def test_compressed_file_is_octet_stream_not_its_inner_type(self):
        message = build_message(spec(attachments=[self.write('notes.txt.gz', b'\x1f\x8b')]))
        (part,) = self.attachments(message)
        self.assertEqual(part.get_content_type(), 'application/octet-stream')

    def test_attachments_wrap_the_body_in_multipart_mixed(self):
        message = build_message(
            spec(body_html='<p>x</p>', attachments=[self.write('a.txt', b'one'), self.write('b.png', b'two')])
        )
        top = parse(message)
        self.assertEqual(top.get_content_type(), 'multipart/mixed')
        self.assertEqual(
            [p.get_content_type() for p in top.iter_parts()],
            ['multipart/alternative', 'text/plain', 'image/png'],
        )

    def test_missing_attachment_is_refused_before_building(self):
        with self.assertRaisesRegex(MessageError, 'attachment not found'):
            build_message(spec(attachments=[os.path.join(self.dir.name, 'nope.pdf')]))

    def test_a_directory_is_not_an_attachment(self):
        with self.assertRaisesRegex(MessageError, 'attachment not found'):
            build_message(spec(attachments=[self.dir.name]))


class HeaderTest(unittest.TestCase):
    def test_message_id_uses_the_from_domain_and_date_is_present(self):
        message = build_message(spec())
        self.assertRegex(message['Message-ID'], r'^<[^>]+@example\.org>$')
        self.assertTrue(message['Date'])

    def test_in_reply_to_and_references_are_carried(self):
        message = build_message(spec(in_reply_to='<a@x.test>', references=['<a@x.test>', '<b@x.test>']))
        self.assertEqual(message['In-Reply-To'], '<a@x.test>')
        self.assertEqual(message['References'], '<a@x.test> <b@x.test>')

    def test_reply_to_and_several_recipients(self):
        message = build_message(spec(to=['a@x.test', 'Bob <b@x.test>'], reply_to='r@x.test'))
        self.assertEqual(message['To'], 'a@x.test, Bob <b@x.test>')
        self.assertEqual(message['Reply-To'], 'r@x.test')

    def test_two_builds_differ_only_in_date_and_message_id(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'f.bin')
            with open(path, 'wb') as handle:
                handle.write(b'payload')
            one = spec(body_html='<p>x</p>', signature_text='s', attachments=[path], in_reply_to='<a@x.test>')
            first = build_message(one).as_bytes()
            second = build_message(one).as_bytes()
        strip = re.compile(rb'^(Date|Message-ID):.*\r\n', re.M)
        self.assertEqual(strip.sub(b'', first), strip.sub(b'', second))

    def test_wire_form_uses_crlf_only(self):
        data = build_message(spec(body_text='one\ntwo')).as_bytes()
        self.assertNotRegex(data, rb'(?<!\r)\n')


class RefusalTest(unittest.TestCase):
    def test_cr_or_lf_in_any_header_value_is_refused(self):
        bad = 'x\r\nBcc: evil@x.test'
        for key, value in [
            ('subject', bad),
            ('from', 'a@x.test\nBcc: e@x.test'),
            ('to', ['ok@x.test', 'b@x.test\r\n']),
            ('reply_to', 'r@x.test\n'),
            ('in_reply_to', '<a@x.test>\r\nX: y'),
            ('references', ['<a@x.test>', '<b@x.test>\nX: y']),
        ]:
            with self.subTest(key=key):
                with self.assertRaisesRegex(MessageError, 'CR or LF'):
                    build_message(spec(**{key: value}))

    def test_bad_addresses_are_refused(self):
        for value in ['alice', 'Alice <alice>', '@example.net', 'a@', 'a b@example.net', 'a@x.test, b@x.test', '']:
            with self.subTest(value=value):
                with self.assertRaises(MessageError):
                    build_message(spec(to=[value]))

    def test_bare_local_part_in_from_is_refused(self):
        with self.assertRaises(MessageError):
            build_message(spec(**{'from': 'scout'}))

    def test_empty_recipient_list_is_refused(self):
        for value in ([], '', None):
            with self.subTest(value=value):
                with self.assertRaisesRegex(MessageError, 'at least one recipient'):
                    build_message(spec(to=value))

    def test_missing_required_keys_and_unknown_keys_are_refused(self):
        for key in ('from', 'to', 'subject', 'body_text'):
            incomplete = dict(BASE)
            del incomplete[key]
            with self.subTest(missing=key):
                with self.assertRaises(MessageError):
                    build_message(incomplete)
        with self.assertRaisesRegex(MessageError, 'unknown spec key'):
            build_message(spec(bcc='x@x.test'))

    def test_non_object_spec_is_refused(self):
        with self.assertRaises(MessageError):
            build_message(['not', 'a', 'dict'])


if __name__ == '__main__':
    unittest.main()
