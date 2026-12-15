import base64
import os
import smtplib
import ssl
import tempfile
import unittest
from unittest import mock

from scout_mail import (
    ConfigError,
    DeliveryError,
    SmtpConfig,
    SuppressedRecipient,
    build_message,
    deliver,
    load_config,
)
from scout_mail.transport import xoauth2_sasl

from .fake_smtp import FakeSmtpServer

PASSWORD = 'hunter2-sentinel-password'
TOKEN = 'ya29.smtp-sentinel-token'


def make_message(**extra):
    spec = {
        'from': 'Scout <scout@example.org>',
        'to': ['alice@example.net', 'bob@example.net'],
        'subject': 'Hello',
        'body_text': 'Line one.\n.starts with a dot\nLine three.',
        'body_html': '<p>Line one.</p>',
    }
    spec.update(extra)
    return build_message(spec)


class ConfigTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.empty_env_file = self.write_env('')

    def write_env(self, text):
        path = os.path.join(self.dir.name, 'env-%d' % len(os.listdir(self.dir.name)))
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def env(self, **values):
        base = {'SCOUT_ENV_FILE': self.empty_env_file}
        base.update(values)
        return base

    def test_defaults_follow_the_security_mode(self):
        self.assertEqual(load_config(self.env(SCOUT_SMTP_HOST='mx.example.org')).port, 587)
        self.assertEqual(
            load_config(self.env(SCOUT_SMTP_HOST='mx.example.org', SCOUT_SMTP_SECURITY='SSL')).port, 465
        )
        config = load_config(self.env(SCOUT_SMTP_HOST='127.0.0.1', SCOUT_SMTP_SECURITY='none'))
        self.assertEqual((config.security, config.port), ('none', 25))

    def test_starttls_is_the_default_security(self):
        self.assertEqual(load_config(self.env(SCOUT_SMTP_HOST='mx.example.org')).security, 'starttls')

    def test_host_is_required_and_empty_placeholders_count_as_unset(self):
        with self.assertRaisesRegex(ConfigError, 'SCOUT_SMTP_HOST'):
            load_config(self.env())
        with self.assertRaisesRegex(ConfigError, 'SCOUT_SMTP_HOST'):
            load_config(
                self.env(
                    SCOUT_SMTP_HOST='',
                    SCOUT_SMTP_PORT='',
                    SCOUT_SMTP_SECURITY='',
                    SCOUT_SMTP_USER='',
                    SCOUT_SMTP_PASSWORD='',
                )
            )

    def test_security_none_is_refused_unless_the_host_is_loopback(self):
        for host in ('mx.example.org', '10.0.0.5', '0.0.0.0', 'localhost.example.org'):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ConfigError, 'loopback'):
                    load_config(self.env(SCOUT_SMTP_HOST=host, SCOUT_SMTP_SECURITY='none'))
        for host in ('127.0.0.1', '127.1.2.3', 'localhost', '::1', '[::1]'):
            with self.subTest(host=host):
                self.assertEqual(
                    load_config(self.env(SCOUT_SMTP_HOST=host, SCOUT_SMTP_SECURITY='none')).security, 'none'
                )

    def test_unknown_security_and_bad_ports_are_refused(self):
        host = {'SCOUT_SMTP_HOST': 'mx.example.org'}
        with self.assertRaises(ConfigError):
            load_config(self.env(SCOUT_SMTP_SECURITY='tls', **host))
        for port in ('abc', '0', '70000', '-1'):
            with self.subTest(port=port):
                with self.assertRaises(ConfigError):
                    load_config(self.env(SCOUT_SMTP_PORT=port, **host))

    def test_user_and_password_come_as_a_pair(self):
        host = {'SCOUT_SMTP_HOST': 'mx.example.org'}
        with self.assertRaisesRegex(ConfigError, 'together'):
            load_config(self.env(SCOUT_SMTP_USER='u', **host))
        with self.assertRaisesRegex(ConfigError, 'together'):
            load_config(self.env(SCOUT_SMTP_PASSWORD=PASSWORD, **host))
        config = load_config(self.env(SCOUT_SMTP_USER='u', SCOUT_SMTP_PASSWORD=PASSWORD, **host))
        self.assertEqual((config.user, config.password), ('u', PASSWORD))

    def test_a_token_only_config_loads_and_hides_the_token_from_the_repr(self):
        config = load_config(
            self.env(SCOUT_SMTP_HOST='mx.example.org', SCOUT_SMTP_USER='u', SCOUT_SMTP_TOKEN=TOKEN)
        )
        self.assertEqual((config.user, config.password, config.token), ('u', None, TOKEN))
        self.assertNotIn(TOKEN, repr(config))

    def test_the_password_and_the_token_are_refused_together(self):
        with self.assertRaisesRegex(ConfigError, 'must not both be set'):
            load_config(
                self.env(
                    SCOUT_SMTP_HOST='mx.example.org',
                    SCOUT_SMTP_USER='u',
                    SCOUT_SMTP_PASSWORD=PASSWORD,
                    SCOUT_SMTP_TOKEN=TOKEN,
                )
            )

    def test_a_token_without_a_user_is_refused(self):
        with self.assertRaisesRegex(ConfigError, 'SCOUT_SMTP_USER'):
            load_config(self.env(SCOUT_SMTP_HOST='mx.example.org', SCOUT_SMTP_TOKEN=TOKEN))

    def test_an_empty_token_counts_as_unset(self):
        # The user without either credential is still the pair refusal.
        with self.assertRaisesRegex(ConfigError, 'together'):
            load_config(self.env(SCOUT_SMTP_HOST='mx.example.org', SCOUT_SMTP_USER='u', SCOUT_SMTP_TOKEN=''))
        # And a host-only environment still loads as an anonymous relay.
        config = load_config(self.env(SCOUT_SMTP_HOST='mx.example.org', SCOUT_SMTP_TOKEN=''))
        self.assertEqual((config.user, config.token), (None, None))

    def test_no_config_error_carries_the_token(self):
        host = {'SCOUT_SMTP_HOST': 'mx.example.org', 'SCOUT_SMTP_TOKEN': TOKEN}
        for extra in (
            {'SCOUT_SMTP_PASSWORD': PASSWORD},  # both credentials: refused without naming the token
            {'SCOUT_SMTP_PORT': 'x'},
            {'SCOUT_SMTP_SECURITY': 'none'},
        ):
            with self.subTest(extra=extra):
                with self.assertRaises(ConfigError) as caught:
                    load_config(self.env(**dict(host, **extra)))
                self.assertNotIn(TOKEN, str(caught.exception))

    def test_env_file_is_read_and_the_environment_wins(self):
        path = self.write_env(
            '# comment\n\nSCOUT_SMTP_HOST=file.example.org\nexport SCOUT_SMTP_PORT=2525\n'
            'SCOUT_SMTP_USER="fileuser"\nSCOUT_SMTP_PASSWORD=\'p w\'\n'
        )
        config = load_config({'SCOUT_ENV_FILE': path, 'SCOUT_SMTP_PORT': '465'})
        self.assertEqual(
            (config.host, config.port, config.user, config.password),
            ('file.example.org', 465, 'fileuser', 'p w'),
        )

    def test_default_env_file_is_dot_env_in_the_working_directory(self):
        previous = os.getcwd()
        self.addCleanup(os.chdir, previous)
        os.chdir(self.dir.name)
        with open('.env', 'w', encoding='utf-8') as handle:
            handle.write('SCOUT_SMTP_HOST=cwd.example.org\n')
        self.assertEqual(load_config({}).host, 'cwd.example.org')
        os.remove('.env')
        with self.assertRaisesRegex(ConfigError, 'SCOUT_SMTP_HOST'):
            load_config({})

    def test_a_named_env_file_that_does_not_exist_is_refused(self):
        with self.assertRaisesRegex(ConfigError, 'does not exist'):
            load_config({'SCOUT_ENV_FILE': os.path.join(self.dir.name, 'absent')})

    def test_a_malformed_env_file_line_is_named_by_number_and_never_quoted(self):
        path = self.write_env('SCOUT_SMTP_HOST=ok\n%s\n' % PASSWORD)
        with self.assertRaises(ConfigError) as caught:
            load_config({'SCOUT_ENV_FILE': path})
        self.assertIn('line 2', str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_the_config_repr_hides_the_password(self):
        config = SmtpConfig('h', 25, 'none', 'u', PASSWORD)
        self.assertNotIn(PASSWORD, repr(config))

    def test_no_config_error_carries_the_password(self):
        host = {'SCOUT_SMTP_HOST': 'mx.example.org', 'SCOUT_SMTP_PASSWORD': PASSWORD}
        for extra in ({}, {'SCOUT_SMTP_PORT': 'x'}, {'SCOUT_SMTP_SECURITY': 'none'}, {'SCOUT_SMTP_USER': 'u', 'SCOUT_SMTP_PORT': '0'}):
            with self.subTest(extra=extra):
                with self.assertRaises(ConfigError) as caught:
                    load_config(self.env(**dict(host, **extra)))
                self.assertNotIn(PASSWORD, str(caught.exception))


class FakeServerDeliveryTest(unittest.TestCase):
    def config(self, server, **extra):
        values = dict(host='127.0.0.1', port=server.port, security='none')
        values.update(extra)
        return SmtpConfig(**values)

    def test_a_suppressed_recipient_is_refused_before_any_connection(self):
        with FakeSmtpServer() as server:
            with self.assertRaises(SuppressedRecipient) as caught:
                deliver(make_message(), self.config(server), timeout=5, suppressed={'BOB@example.net'})
        self.assertEqual(caught.exception.addresses, ['bob@example.net'])
        self.assertEqual(server.sessions, [])

    def test_an_unsuppressed_message_still_delivers_when_a_suppression_set_is_given(self):
        message = make_message()
        with FakeSmtpServer() as server:
            refused = deliver(message, self.config(server), timeout=5, suppressed=['carol@example.net'])
        (session,) = server.sessions
        self.assertEqual(refused, {})
        self.assertEqual(session['messages'], [message.as_bytes()])

    def test_the_server_receives_exactly_the_message_bytes(self):
        message = make_message()
        with FakeSmtpServer() as server:
            refused = deliver(message, self.config(server), timeout=5)
        (session,) = server.sessions
        self.assertEqual(refused, {})
        self.assertEqual(session['messages'], [message.as_bytes()])

    def test_the_envelope_has_one_mail_from_and_one_rcpt_to_per_recipient(self):
        with FakeSmtpServer() as server:
            deliver(make_message(), self.config(server), timeout=5)
        (session,) = server.sessions
        self.assertEqual(session['sender'], 'scout@example.org')
        self.assertEqual(session['rcpt'], ['alice@example.net', 'bob@example.net'])
        commands = [c.split(' ', 1)[0] for c in session['commands']]
        self.assertEqual(commands, ['EHLO', 'MAIL', 'RCPT', 'RCPT', 'DATA', 'QUIT'])

    def test_no_auth_is_attempted_without_credentials(self):
        with FakeSmtpServer() as server:
            deliver(make_message(), self.config(server), timeout=5)
        self.assertFalse([c for c in server.sessions[0]['commands'] if c.startswith('AUTH')])

    def test_auth_is_used_when_credentials_are_set_and_precedes_mail_from(self):
        with FakeSmtpServer(credentials=('scout', PASSWORD)) as server:
            deliver(make_message(), self.config(server, user='scout', password=PASSWORD), timeout=5)
        commands = [c.split(' ', 1)[0] for c in server.sessions[0]['commands']]
        self.assertEqual(commands[:3], ['EHLO', 'AUTH', 'MAIL'])
        self.assertEqual(len(server.sessions[0]['messages']), 1)

    # Token-mode mutants, each named and tied to the example that kills it:
    #   * `deliver` skips the token branch and falls back to the password login (or no auth at
    #     all): killed by test_token_auth_is_used_when_a_token_is_set_and_precedes_mail_from (no
    #     AUTH XOAUTH2 in the session, and the fake refuses the send) and by
    #     test_starttls_token_mode_authenticates_with_xoauth2_in_the_same_order (no auth call).
    #   * `deliver` drops the token-mode EHLO greeting (auth() does not greet, login() does):
    #     killed by test_token_auth_is_used_when_a_token_is_set_and_precedes_mail_from, whose
    #     session loses its leading EHLO.
    #   * `_scrubber` drops one of the three token forms (raw, base64 of the whole SASL string,
    #     base64 of the token alone): killed by
    #     test_the_token_is_scrubbed_from_an_error_raised_by_the_library, which embeds all three
    #     forms in the raised error and asserts each absent; the base64-SASL form alone is also
    #     killed by the echoed-refusal example, whose server repeats the client's wire answer.
    def test_token_auth_is_used_when_a_token_is_set_and_precedes_mail_from(self):
        with FakeSmtpServer(credentials=('scout', None), token=TOKEN) as server:
            deliver(make_message(), self.config(server, user='scout', token=TOKEN), timeout=5)
        commands = server.sessions[0]['commands']
        self.assertEqual(commands[:3], ['EHLO', 'AUTH XOAUTH2', 'MAIL'])
        self.assertEqual(len(server.sessions[0]['messages']), 1)

    def test_a_rejected_token_leaves_no_token_form_in_the_error_when_the_server_echoes_it(self):
        with FakeSmtpServer(credentials=('scout', None), token='real-send-token', echo_token=True) as server:
            with self.assertRaises(DeliveryError) as caught:
                deliver(
                    make_message(),
                    self.config(server, user='scout', token='wrong-oauth-send-token'),
                    timeout=5,
                )
        text = str(caught.exception)
        self.assertIn('535', text)
        self.assertIn('***', text)
        sasl = b'user=scout\x01auth=Bearer %s\x01\x01' % 'wrong-oauth-send-token'.encode('utf-8')
        for leaked in (
            'wrong-oauth-send-token',
            base64.b64encode(sasl).decode('ascii'),
            base64.b64encode('wrong-oauth-send-token'.encode('utf-8')).decode('ascii'),
        ):
            self.assertNotIn(leaked, text)
        self.assertEqual(server.sessions[0]['messages'], [])

    def test_a_rejected_recipient_is_returned_in_the_mapping_and_the_rest_are_delivered(self):
        with FakeSmtpServer(reject=['bob@example.net']) as server:
            refused = deliver(make_message(), self.config(server), timeout=5)
        self.assertEqual(list(refused), ['bob@example.net'])
        self.assertEqual(refused['bob@example.net'][0], 550)
        self.assertEqual(server.sessions[0]['rcpt'], ['alice@example.net'])
        self.assertEqual(len(server.sessions[0]['messages']), 1)

    def test_every_recipient_refused_raises_with_the_mapping_attached(self):
        with FakeSmtpServer(reject=['alice@example.net', 'bob@example.net']) as server:
            with self.assertRaises(DeliveryError) as caught:
                deliver(make_message(), self.config(server), timeout=5)
        self.assertEqual(sorted(caught.exception.refused), ['alice@example.net', 'bob@example.net'])
        self.assertEqual(server.sessions[0]['messages'], [])

    def test_a_failed_login_raises_without_the_password_even_when_the_server_echoes_it(self):
        with FakeSmtpServer(credentials=('scout', 'a-different-password')) as server:
            with self.assertRaises(DeliveryError) as caught:
                deliver(make_message(), self.config(server, user='scout', password='echoed-secret-xyz'), timeout=5)
        text = str(caught.exception)
        self.assertIn('535', text)
        self.assertNotIn('echoed-secret-xyz', text)
        self.assertIsNone(caught.exception.__cause__)
        self.assertEqual(server.sessions[0]['messages'], [])

    def test_a_connection_failure_raises_delivery_error(self):
        with mock.patch('smtplib.SMTP', side_effect=ConnectionRefusedError(111, 'refused')):
            with self.assertRaises(DeliveryError):
                deliver(make_message(), SmtpConfig('127.0.0.1', 25, 'none'), timeout=2)

    def test_a_non_ascii_body_reaches_a_server_without_8bitmime_as_7_bit_octets(self):
        message = make_message(subject='caf\u00e9', body_text='Bonjour Ren\u00e9 \u2014 caf\u00e9.\n')
        for eightbitmime in (False, True):
            with self.subTest(eightbitmime=eightbitmime):
                with FakeSmtpServer(eightbitmime=eightbitmime) as server:
                    deliver(message, self.config(server), timeout=5)
                (session,) = server.sessions
                (received,) = session['messages']
                self.assertEqual(received, message.as_bytes())
                self.assertTrue(all(octet < 128 for octet in received))
                self.assertNotIn('BODY=8BITMIME', session['mail_lines'][0].upper())
                self.assertNotIn(b'8bit', received.lower())

    def test_a_message_with_no_recipient_is_refused_before_connecting(self):
        message = make_message()
        del message['To']
        with mock.patch.object(smtplib, 'SMTP') as smtp_class:
            with self.assertRaises(DeliveryError):
                deliver(message, SmtpConfig('127.0.0.1', 25, 'none'))
        smtp_class.assert_not_called()


class SecurityPathTest(unittest.TestCase):
    def smtp_double(self, refused=None):
        double = mock.MagicMock()
        double.sendmail.return_value = refused or {}
        return double

    def test_starttls_builds_plain_smtp_and_starts_tls_before_login(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP', return_value=double) as plain, mock.patch.object(
            smtplib, 'SMTP_SSL'
        ) as wrapped:
            deliver(make_message(), SmtpConfig('mx.example.org', 587, 'starttls', 'u', PASSWORD), timeout=7)
        plain.assert_called_once_with('mx.example.org', 587, timeout=7)
        wrapped.assert_not_called()
        names = [call[0] for call in double.method_calls]
        self.assertEqual(names, ['ehlo', 'starttls', 'ehlo', 'login', 'sendmail', 'quit'])
        self.assertIsInstance(double.starttls.call_args.kwargs['context'], ssl.SSLContext)
        double.login.assert_called_once_with('u', PASSWORD)

    def test_starttls_token_mode_authenticates_with_xoauth2_in_the_same_order(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP', return_value=double) as plain, mock.patch.object(
            smtplib, 'SMTP_SSL'
        ) as wrapped:
            deliver(make_message(), SmtpConfig('mx.example.org', 587, 'starttls', 'u', token=TOKEN), timeout=7)
        plain.assert_called_once_with('mx.example.org', 587, timeout=7)
        wrapped.assert_not_called()
        names = [call[0] for call in double.method_calls]
        self.assertEqual(names, ['ehlo', 'starttls', 'ehlo', 'auth', 'sendmail', 'quit'])
        self.assertEqual(double.auth.call_args.args[0], 'XOAUTH2')
        # The authobject hands smtplib the raw SASL string as a str (the stdlib base64-encodes it
        # on the wire); pre-encoded base64 would double-encode.
        self.assertEqual(double.auth.call_args.args[1](None), xoauth2_sasl('u', TOKEN).decode('ascii'))

    def test_starttls_without_credentials_does_not_log_in(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP', return_value=double):
            deliver(make_message(), SmtpConfig('mx.example.org', 587, 'starttls'))
        self.assertNotIn('login', [call[0] for call in double.method_calls])

    def test_ssl_builds_smtp_ssl_with_a_verifying_context_and_never_starttls(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP_SSL', return_value=double) as wrapped, mock.patch.object(
            smtplib, 'SMTP'
        ) as plain:
            deliver(make_message(), SmtpConfig('mx.example.org', 465, 'ssl', 'u', PASSWORD), timeout=9)
        plain.assert_not_called()
        args, kwargs = wrapped.call_args
        self.assertEqual(args, ('mx.example.org', 465))
        self.assertEqual(kwargs['timeout'], 9)
        self.assertEqual(kwargs['context'].verify_mode, ssl.CERT_REQUIRED)
        self.assertTrue(kwargs['context'].check_hostname)
        self.assertNotIn('starttls', [call[0] for call in double.method_calls])
        self.assertLess(
            [call[0] for call in double.method_calls].index('login'),
            [call[0] for call in double.method_calls].index('sendmail'),
        )

    def test_starttls_uses_a_verifying_context(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP', return_value=double):
            deliver(make_message(), SmtpConfig('mx.example.org', 587, 'starttls'))
        context = double.starttls.call_args.kwargs['context']
        self.assertEqual(context.verify_mode, ssl.CERT_REQUIRED)

    def test_a_server_without_starttls_is_never_downgraded_to_plain_text(self):
        # smtplib refuses starttls() when the server does not advertise it; nothing is sent.
        with FakeSmtpServer(credentials=('u', PASSWORD)) as server:
            with self.assertRaises(DeliveryError) as caught:
                deliver(
                    make_message(),
                    SmtpConfig('127.0.0.1', server.port, 'starttls', 'u', PASSWORD),
                    timeout=5,
                )
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertEqual(server.sessions[0]['messages'], [])
        self.assertFalse([c for c in server.sessions[0]['commands'] if c.startswith('AUTH')])

    def test_the_default_timeout_is_set_when_none_is_given(self):
        double = self.smtp_double()
        with mock.patch.object(smtplib, 'SMTP', return_value=double) as plain:
            deliver(make_message(), SmtpConfig('127.0.0.1', 25, 'none'))
        self.assertGreater(plain.call_args.kwargs['timeout'], 0)

    def test_the_password_is_scrubbed_from_any_error_the_library_raises(self):
        for secret in (PASSWORD, base64.b64encode(('\0u\0' + PASSWORD).encode()).decode()):
            double = self.smtp_double()
            double.login.side_effect = smtplib.SMTPAuthenticationError(535, ('bad ' + secret).encode())
            with self.subTest(secret=secret[:8]):
                with mock.patch.object(smtplib, 'SMTP', return_value=double):
                    with self.assertRaises(DeliveryError) as caught:
                        deliver(make_message(), SmtpConfig('127.0.0.1', 25, 'none', 'u', PASSWORD))
                self.assertNotIn(secret, str(caught.exception))
                self.assertNotIn(PASSWORD, repr(caught.exception.args))
                double.close.assert_not_called()

    def test_the_token_is_scrubbed_from_an_error_raised_by_the_library(self):
        token = 'library-error-token'
        sasl = b'user=u\x01auth=Bearer %s\x01\x01' % token.encode('utf-8')
        forms = (
            token,
            base64.b64encode(sasl).decode('ascii'),
            base64.b64encode(token.encode('utf-8')).decode('ascii'),
        )
        config = SmtpConfig('127.0.0.1', 25, 'none', 'u', password=None, token=token)
        with mock.patch.object(smtplib, 'SMTP', side_effect=OSError('boom %s' % ' '.join(forms))):
            with self.assertRaises(DeliveryError) as caught:
                deliver(make_message(), config)
        for form in forms:
            self.assertNotIn(form, str(caught.exception))
        self.assertNotIn(token, repr(caught.exception.args))

    def test_the_connection_is_closed_when_quit_fails(self):
        double = self.smtp_double()
        double.quit.side_effect = smtplib.SMTPServerDisconnected('gone')
        with mock.patch.object(smtplib, 'SMTP', return_value=double):
            deliver(make_message(), SmtpConfig('127.0.0.1', 25, 'none'))
        double.close.assert_called_once_with()


class Xoauth2SaslTest(unittest.TestCase):
    def test_the_sasl_string_is_what_the_stdlib_encodes_on_the_wire(self):
        # imaplib.authenticate and smtplib.auth take this string from their auth callback and
        # base64-encode it (measured on Python 3.11), so these are the bytes a server decodes.
        self.assertEqual(
            xoauth2_sasl('u@x', 't0k'), b'user=u@x\x01auth=Bearer t0k\x01\x01'
        )
        self.assertEqual(
            base64.b64encode(xoauth2_sasl('u@x', 't0k')).decode('ascii'),
            base64.b64encode(b'user=u@x\x01auth=Bearer t0k\x01\x01').decode('ascii'),
        )


if __name__ == '__main__':
    unittest.main()
