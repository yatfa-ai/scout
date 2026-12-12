import unittest

from scout_mail import Inbound, SuppressedRecipient, build_message, check_recipients, classify, suppressed_from

from .test_inbound import BASE, dsn


def bounce(recipients):
    return classify(dsn(recipients=recipients))


def message(cc=(), **extra):
    spec = dict(BASE, to=['alice@example.net'])
    spec.update(extra)
    built = build_message(spec)
    if cc:  # build_message has no cc key; the transport still sends to a Cc header
        built['Cc'] = ', '.join(cc)
    return built


class SuppressedFromTest(unittest.TestCase):
    def test_a_permanent_bounce_suppresses_all_its_addresses(self):
        found = suppressed_from(
            [bounce((('Bob@Y.example', 'failed', '5.1.1'), ('carol@z.example', 'failed', '5.2.2')))]
        )
        self.assertEqual(found, frozenset({'bob@y.example', 'carol@z.example'}))
        self.assertIsInstance(found, frozenset)

    def test_a_delayed_bounce_suppresses_nothing(self):
        self.assertEqual(suppressed_from([bounce((('bob@y.example', 'delayed', '4.4.1'),))]), frozenset())

    def test_a_failed_4xx_bounce_suppresses_nothing(self):
        self.assertEqual(suppressed_from([bounce((('bob@y.example', 'failed', '4.2.2'),))]), frozenset())

    def test_a_mixed_notice_suppresses_nothing_even_for_its_failed_address(self):
        mixed = bounce((('bob@y.example', 'failed', '5.1.1'), ('carol@z.example', 'delayed', '4.4.1')))
        self.assertEqual(suppressed_from([mixed]), frozenset())

    def test_reply_auto_reply_and_unrelated_add_nothing(self):
        reply = classify(
            b'From: bob@y.example\r\nTo: scout@example.org\r\nIn-Reply-To: <a@b>\r\n\r\nhi\r\n'
        )
        auto = classify(b'From: bob@y.example\r\nAuto-Submitted: auto-replied\r\n\r\nout\r\n')
        other = classify(b'From: bob@y.example\r\n\r\nhi\r\n')
        self.assertEqual([reply.kind, auto.kind, other.kind], ['reply', 'auto_reply', 'unrelated'])
        self.assertEqual(suppressed_from([reply, auto, other]), frozenset())

    def test_already_is_unioned_stripped_and_case_folded(self):
        found = suppressed_from(
            [bounce((('bob@y.example', 'failed', '5.1.1'),))], already=[' Old@X.example ', 'BOB@y.example', '']
        )
        self.assertEqual(found, frozenset({'old@x.example', 'bob@y.example'}))

    def test_missing_fields_and_odd_input_never_raise(self):
        class Bare:
            kind = 'bounce'

        self.assertEqual(suppressed_from([Bare(), object(), Inbound(kind='bounce', reason='x', permanent=True)]), frozenset())
        self.assertEqual(suppressed_from(None), frozenset())
        self.assertEqual(suppressed_from([]), frozenset())
        self.assertEqual(suppressed_from([], already='Solo@X.example'), frozenset({'solo@x.example'}))

    def test_permanent_must_be_exactly_true(self):
        odd = Inbound(kind='bounce', reason='x', permanent=1, bounced=['bob@y.example'])
        self.assertEqual(suppressed_from([odd]), frozenset())


class CheckRecipientsTest(unittest.TestCase):
    def test_refuses_a_suppressed_to_address_case_insensitively(self):
        with self.assertRaises(SuppressedRecipient) as caught:
            check_recipients(message(to=['Alice@Example.NET']), {'alice@example.net'})
        self.assertEqual(caught.exception.addresses, ['alice@example.net'])

    def test_refuses_a_suppressed_cc_address(self):
        with self.assertRaises(SuppressedRecipient) as caught:
            check_recipients(message(cc=['Zed@Example.net']), ['zed@example.net'])
        self.assertEqual(caught.exception.addresses, ['zed@example.net'])

    def test_lists_every_offender_sorted_and_names_addresses_only(self):
        msg = message(to=['b@example.net', 'a@example.net'], cc=['ok@example.net'], body_text='SECRET-BODY')
        with self.assertRaises(SuppressedRecipient) as caught:
            check_recipients(msg, {'B@example.net', 'a@example.net'})
        self.assertEqual(caught.exception.addresses, ['a@example.net', 'b@example.net'])
        self.assertIn('a@example.net', str(caught.exception))
        self.assertNotIn('SECRET-BODY', str(caught.exception))
        self.assertNotIn('Hello', str(caught.exception))

    def test_passes_when_nothing_matches_or_the_set_is_empty(self):
        self.assertIsNone(check_recipients(message(), {'other@example.net'}))
        self.assertIsNone(check_recipients(message(), ()))
        self.assertIsNone(check_recipients(message(), frozenset()))


if __name__ == '__main__':
    unittest.main()
