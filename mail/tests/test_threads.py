import unittest

from scout_mail import Inbound, SentRecord, ThreadMatch, build_message, classify, match_thread
from tests.test_inbound import BASE, crlf, dsn


def sent(thread, to='alice@example.net'):
    """Build a real outbound message and the SentRecord a caller would keep for it."""
    message = build_message(dict(BASE, to=to))
    return SentRecord(thread=thread, message_id=str(message['Message-ID']), to=[to])


def reply_bytes(from_addr, in_reply_to=None, references=None, extra=''):
    headers = 'From: %s\nSubject: Re: Hello\nMessage-ID: <inbound-1@mx.example>\n' % from_addr
    if in_reply_to:
        headers += 'In-Reply-To: %s\n' % in_reply_to
    if references:
        headers += 'References: %s\n' % ' '.join(references)
    return crlf(headers + extra + '\nthanks\n')


class HeaderMatchTest(unittest.TestCase):
    def test_in_reply_to_matches_the_sent_message_id(self):
        a, b = sent('t-a'), sent('t-b', to='carol@example.net')
        inbound = classify(reply_bytes('alice@example.net', in_reply_to=a.message_id))
        result = match_thread(inbound, [b, a])
        self.assertEqual(result, ThreadMatch(thread='t-a', how='in_reply_to', candidates=[]))

    def test_references_only_picks_the_nearest_known_id_when_two_threads_appear(self):
        a, b = sent('t-a'), sent('t-b', to='carol@example.net')
        inbound = classify(reply_bytes('x@example.net', references=[a.message_id, b.message_id]))
        self.assertEqual(inbound.in_reply_to, None)
        result = match_thread(inbound, [a, b])
        self.assertEqual((result.thread, result.how), ('t-b', 'references'))
        flipped = classify(reply_bytes('x@example.net', references=[b.message_id, a.message_id]))
        self.assertEqual(match_thread(flipped, [a, b]).thread, 't-a')

    def test_references_skips_unknown_ids_and_finds_an_older_known_one(self):
        a = sent('t-a')
        inbound = classify(reply_bytes('x@example.net', references=[a.message_id, '<stranger@elsewhere>']))
        result = match_thread(inbound, [a])
        self.assertEqual((result.thread, result.how), ('t-a', 'references'))

    def test_header_match_beats_a_conflicting_address(self):
        a, b = sent('t-a', to='alice@example.net'), sent('t-b', to='carol@example.net')
        inbound = classify(reply_bytes('carol@example.net', in_reply_to=a.message_id))
        result = match_thread(inbound, [a, b])
        self.assertEqual((result.thread, result.how), ('t-a', 'in_reply_to'))

    def test_message_id_compare_strips_whitespace_but_is_case_sensitive(self):
        record = SentRecord(thread='t', message_id='  <Abc@x>  ', to=[])
        hit = Inbound(kind='reply', reason='In-Reply-To', in_reply_to='<Abc@x>')
        miss = Inbound(kind='reply', reason='In-Reply-To', in_reply_to='<abc@x>')
        self.assertEqual(match_thread(hit, [record]).thread, 't')
        self.assertEqual(match_thread(miss, [record]).how, 'none')


class BounceTest(unittest.TestCase):
    def test_dsn_whose_embedded_original_carries_our_message_id_matches_via_bounce_original(self):
        a = sent('t-a', to='bob@y.example')
        raw = dsn(embedded='none').replace(
            b'--B--',
            crlf('--B\nContent-Type: text/rfc822-headers\n\nMessage-ID: %s\n\n' % a.message_id) + b'--B--',
        )
        inbound = classify(raw)
        self.assertEqual(inbound.original_message_id, a.message_id)
        other = sent('t-other', to='bob@y.example')
        result = match_thread(inbound, [other, a])
        self.assertEqual((result.thread, result.how), ('t-a', 'bounce_original'))

    def test_bounce_with_no_embedded_id_falls_to_its_bounced_address(self):
        a = sent('t-a', to='bob@y.example')
        inbound = classify(dsn(embedded='none'))
        self.assertIsNone(inbound.original_message_id)
        result = match_thread(inbound, [a, sent('t-b', to='carol@example.net')])
        self.assertEqual((result.thread, result.how), ('t-a', 'address'))

    def test_bounce_address_fallback_ignores_the_mailer_daemon_sender(self):
        carol = sent('t-c', to='mailer-daemon@mx.y.example')
        inbound = classify(dsn(embedded='none'))
        self.assertEqual(match_thread(inbound, [carol]).how, 'none')


class AddressTest(unittest.TestCase):
    def test_same_address_in_two_threads_is_ambiguous_with_both_keys_and_no_thread(self):
        inbound = classify(reply_bytes('alice@example.net'))
        self.assertEqual(inbound.kind, 'unrelated')
        result = match_thread(inbound, [sent('t-b'), sent('t-a')])
        self.assertIsNone(result.thread)
        self.assertEqual(result.how, 'ambiguous')
        self.assertEqual(result.candidates, ['t-a', 't-b'])

    def test_same_address_twice_in_one_thread_is_not_ambiguous(self):
        result = match_thread(classify(reply_bytes('alice@example.net')), [sent('t-a'), sent('t-a')])
        self.assertEqual((result.thread, result.how), ('t-a', 'address'))

    def test_address_compare_is_case_insensitive(self):
        record = SentRecord(thread='t-a', message_id='<m@x>', to=['Alice@Example.NET'])
        result = match_thread(classify(reply_bytes('ALICE@example.net')), [record])
        self.assertEqual((result.thread, result.how), ('t-a', 'address'))

    def test_auto_reply_without_threading_headers_matches_by_from_address(self):
        raw = crlf('From: alice@example.net\nAuto-Submitted: auto-replied\n\nout of office\n')
        inbound = classify(raw)
        self.assertEqual(inbound.kind, 'auto_reply')
        self.assertEqual(match_thread(inbound, [sent('t-a')]).how, 'address')

    def test_stranger_address_is_none(self):
        result = match_thread(classify(reply_bytes('stranger@else.example')), [sent('t-a')])
        self.assertEqual(result, ThreadMatch(thread=None, how='none', candidates=[]))


class NoMatchTest(unittest.TestCase):
    def test_empty_sent_is_none(self):
        inbound = classify(reply_bytes('alice@example.net', in_reply_to='<x@y>'))
        self.assertEqual(match_thread(inbound, []).how, 'none')
        self.assertEqual(match_thread(inbound, iter(())).how, 'none')

    def test_inbound_from_garbage_bytes_is_none_without_raising(self):
        for raw in (b'', b'\x00\xff\xfe garbage', b'no headers at all'):
            result = match_thread(classify(raw), [sent('t-a')])
            self.assertEqual(result.how, 'none')
            self.assertIsNone(result.thread)

    def test_inbound_with_missing_fields_is_none(self):
        self.assertEqual(match_thread(Inbound(kind='unrelated', reason='x'), [sent('t-a')]).how, 'none')
        self.assertEqual(match_thread(object(), [sent('t-a')]).how, 'none')


if __name__ == '__main__':
    unittest.main()
