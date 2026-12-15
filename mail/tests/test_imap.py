import base64
import imaplib
import os
import tempfile
import unittest
from unittest import mock

from scout_mail import (
    ConfigError,
    FetchError,
    ImapConfig,
    build_message,
    classify,
    fetch_new,
    load_imap_config,
)

from .fake_imap import FakeImapServer

PASSWORD = 'hunter2-sentinel-password'
TOKEN = 'ya29.sentinel-oauth-token'


def raw(n):
    return ('Message-ID: <m%d@example.org>\r\nSubject: Number %d\r\n\r\nbody %d \xe9\r\n' % (n, n, n)).encode('utf-8')


def config_for(server, **extra):
    values = dict(host='127.0.0.1', port=server.port, security='none', user='scout', password='secret')
    values.update(extra)
    return ImapConfig(**values)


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
        base = {
            'SCOUT_ENV_FILE': self.empty_env_file,
            'SCOUT_IMAP_HOST': 'imap.example.org',
            'SCOUT_IMAP_USER': 'u',
            'SCOUT_IMAP_PASSWORD': PASSWORD,
        }
        base.update(values)
        return base

    def test_defaults_are_ssl_port_993_and_inbox(self):
        config = load_imap_config(self.env())
        self.assertEqual((config.security, config.port, config.mailbox), ('ssl', 993, 'INBOX'))

    def test_ports_follow_the_security_mode(self):
        self.assertEqual(load_imap_config(self.env(SCOUT_IMAP_SECURITY='STARTTLS')).port, 143)
        config = load_imap_config(self.env(SCOUT_IMAP_HOST='127.0.0.1', SCOUT_IMAP_SECURITY='none'))
        self.assertEqual((config.security, config.port), ('none', 143))
        self.assertEqual(load_imap_config(self.env(SCOUT_IMAP_PORT='1993')).port, 1993)

    def test_security_none_is_refused_unless_the_host_is_loopback(self):
        for host in ('imap.example.org', '10.0.0.5', '0.0.0.0'):
            with self.subTest(host=host):
                with self.assertRaisesRegex(ConfigError, 'loopback'):
                    load_imap_config(self.env(SCOUT_IMAP_HOST=host, SCOUT_IMAP_SECURITY='none'))
        for host in ('127.0.0.1', 'localhost', '::1'):
            with self.subTest(host=host):
                config = load_imap_config(self.env(SCOUT_IMAP_HOST=host, SCOUT_IMAP_SECURITY='none'))
                self.assertEqual(config.security, 'none')

    def test_unknown_security_and_bad_ports_are_refused(self):
        with self.assertRaises(ConfigError):
            load_imap_config(self.env(SCOUT_IMAP_SECURITY='tls'))
        for port in ('abc', '0', '70000', '-1'):
            with self.subTest(port=port):
                with self.assertRaises(ConfigError):
                    load_imap_config(self.env(SCOUT_IMAP_PORT=port))

    def test_host_user_and_password_are_each_required(self):
        for name in ('SCOUT_IMAP_HOST', 'SCOUT_IMAP_USER', 'SCOUT_IMAP_PASSWORD'):
            with self.subTest(missing=name):
                environ = self.env()
                del environ[name]
                with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_'):
                    load_imap_config(environ)

    def test_a_token_only_config_loads_and_hides_the_token_from_the_repr(self):
        config = load_imap_config(self.env(SCOUT_IMAP_PASSWORD='', SCOUT_IMAP_TOKEN=TOKEN))
        self.assertEqual((config.user, config.password, config.token), ('u', None, TOKEN))
        self.assertNotIn(TOKEN, repr(config))

    def test_the_password_and_the_token_are_refused_together(self):
        with self.assertRaisesRegex(ConfigError, 'must not both be set'):
            load_imap_config(self.env(SCOUT_IMAP_TOKEN=TOKEN))

    def test_a_user_without_either_credential_is_refused(self):
        with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_(PASSWORD|TOKEN)'):
            load_imap_config(self.env(SCOUT_IMAP_PASSWORD=''))

    def test_the_user_is_required_with_either_credential(self):
        for credential in ({'SCOUT_IMAP_TOKEN': TOKEN, 'SCOUT_IMAP_PASSWORD': ''}, {}):
            with self.subTest(credential=credential):
                environ = self.env(**credential)
                del environ['SCOUT_IMAP_USER']
                with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_USER'):
                    load_imap_config(environ)

    def test_an_empty_token_counts_as_unset(self):
        with self.assertRaises(ConfigError):
            load_imap_config(self.env(SCOUT_IMAP_PASSWORD='', SCOUT_IMAP_TOKEN=''))
        config = load_imap_config(self.env(SCOUT_IMAP_TOKEN=''))
        self.assertIsNone(config.token)

    def test_empty_values_count_as_unset(self):
        for name in ('SCOUT_IMAP_HOST', 'SCOUT_IMAP_USER', 'SCOUT_IMAP_PASSWORD'):
            with self.subTest(empty=name):
                with self.assertRaises(ConfigError):
                    load_imap_config(self.env(**{name: ''}))
        config = load_imap_config(
            self.env(SCOUT_IMAP_PORT='', SCOUT_IMAP_SECURITY='', SCOUT_IMAP_MAILBOX='')
        )
        self.assertEqual((config.security, config.port, config.mailbox), ('ssl', 993, 'INBOX'))

    def test_mailbox_is_configurable_and_must_be_printable_ascii(self):
        self.assertEqual(load_imap_config(self.env(SCOUT_IMAP_MAILBOX='Scout Replies')).mailbox, 'Scout Replies')
        with self.assertRaisesRegex(ConfigError, 'MAILBOX'):
            load_imap_config(self.env(SCOUT_IMAP_MAILBOX='Bo\xeete'))

    def test_env_file_is_read_and_the_environment_wins(self):
        path = self.write_env(
            'SCOUT_IMAP_HOST=file.example.org\nexport SCOUT_IMAP_PORT=1143\n'
            'SCOUT_IMAP_USER="fileuser"\nSCOUT_IMAP_PASSWORD=\'p w\'\nSCOUT_SMTP_HOST=smtp.example.org\n'
        )
        config = load_imap_config({'SCOUT_ENV_FILE': path, 'SCOUT_IMAP_PORT': '1993'})
        self.assertEqual(
            (config.host, config.port, config.user, config.password),
            ('file.example.org', 1993, 'fileuser', 'p w'),
        )

    def test_smtp_variables_do_not_leak_into_the_imap_config(self):
        environ = {'SCOUT_ENV_FILE': self.empty_env_file, 'SCOUT_SMTP_HOST': 'smtp.example.org'}
        with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_HOST'):
            load_imap_config(environ)

    def test_a_named_env_file_that_does_not_exist_is_refused(self):
        with self.assertRaisesRegex(ConfigError, 'does not exist'):
            load_imap_config({'SCOUT_ENV_FILE': os.path.join(self.dir.name, 'absent')})

    def test_the_config_repr_and_errors_hide_the_password(self):
        self.assertNotIn(PASSWORD, repr(load_imap_config(self.env())))
        with self.assertRaises(ConfigError) as caught:
            load_imap_config(self.env(SCOUT_IMAP_PORT='x'))
        self.assertNotIn(PASSWORD, str(caught.exception))


class FetchTest(unittest.TestCase):
    def serve(self, messages=None, **kwargs):
        server = FakeImapServer({1: raw(1), 2: raw(2), 5: raw(5), 9: raw(9)} if messages is None else messages, **kwargs)
        self.addCleanup(server.server_close)
        server.__enter__()
        self.addCleanup(server.__exit__)
        return server

    def test_everything_is_returned_oldest_first_with_exact_bytes_when_the_cursor_is_zero(self):
        server = self.serve()
        result = fetch_new(config_for(server))
        self.assertEqual(result.messages, [(1, raw(1)), (2, raw(2)), (5, raw(5)), (9, raw(9))])
        self.assertEqual(result.uidvalidity, 7)

    def test_only_uids_above_the_cursor_are_returned(self):
        server = self.serve()
        self.assertEqual([uid for uid, _ in fetch_new(config_for(server), after_uid=2).messages], [5, 9])
        self.assertEqual([uid for uid, _ in fetch_new(config_for(server), after_uid=3).messages], [5, 9])

    def test_nothing_new_returns_nothing_even_though_the_server_answers_with_the_last_message(self):
        server = self.serve()
        result = fetch_new(config_for(server), after_uid=9)
        self.assertEqual(result.messages, [])
        self.assertIn('UID SEARCH', server.commands)
        self.assertNotIn('UID FETCH', server.commands)
        self.assertEqual(fetch_new(config_for(server), after_uid=500).messages, [])

    def test_an_empty_mailbox_returns_nothing_and_still_reports_uidvalidity(self):
        server = self.serve(messages={}, uidvalidity=31)
        result = fetch_new(config_for(server))
        self.assertEqual((result.messages, result.uidvalidity), ([], 31))

    def test_limit_keeps_the_oldest_messages_so_the_cursor_can_advance(self):
        server = self.serve()
        first = fetch_new(config_for(server), limit=2)
        self.assertEqual([uid for uid, _ in first.messages], [1, 2])
        second = fetch_new(config_for(server), after_uid=first.messages[-1][0], limit=2)
        self.assertEqual([uid for uid, _ in second.messages], [5, 9])

    def test_limit_and_cursor_are_validated_before_any_connection(self):
        config = ImapConfig('127.0.0.1', 1, 'none', 'u', 'p')
        for limit in (0, -1, 1.5, True):
            with self.subTest(limit=limit), self.assertRaises(ValueError):
                fetch_new(config, limit=limit)
        for after in (-1, '3', None):
            with self.subTest(after=after), self.assertRaises(ValueError):
                fetch_new(config, after_uid=after)

    def test_a_different_mailbox_is_opened_by_name(self):
        server = self.serve(mailbox='Scout Replies')
        self.assertEqual(len(fetch_new(config_for(server, mailbox='Scout Replies')).messages), 4)
        with self.assertRaises(FetchError):
            fetch_new(config_for(server))

    def test_a_message_expunged_between_search_and_fetch_is_skipped(self):
        server = self.serve()
        real = imaplib.IMAP4.uid

        def uid(connection, command, *args):
            if command == 'FETCH' and args[0] == '2':
                server.messages.pop(2)
            return real(connection, command, *args)

        with mock.patch.object(imaplib.IMAP4, 'uid', uid):
            result = fetch_new(config_for(server))
        self.assertEqual([uid for uid, _ in result.messages], [1, 5, 9])

    def test_the_session_is_read_only_by_construction(self):
        server = self.serve()
        fetch_new(config_for(server))
        self.assertEqual(
            server.commands, ['CAPABILITY', 'LOGIN', 'EXAMINE', 'UID SEARCH'] + ['UID FETCH'] * 4 + ['LOGOUT']
        )
        self.assertEqual(server.sessions[0]['selected'][0], 'EXAMINE')
        for verb in ('STORE', 'EXPUNGE', 'DELETE', 'APPEND', 'SELECT', 'COPY', 'MOVE', 'UID STORE', 'UID EXPUNGE'):
            self.assertNotIn(verb, server.commands)
        fetch_lines = [line for line in server.lines if 'FETCH' in line]
        self.assertEqual(len(fetch_lines), 4)
        for line in fetch_lines:
            self.assertTrue(line.endswith('(BODY.PEEK[])'), line)
            self.assertNotIn('BODY[', line)
            self.assertNotIn('RFC822', line)

    def test_a_missing_uidvalidity_is_an_error_not_a_guess(self):
        server = self.serve(uidvalidity=None)
        with self.assertRaisesRegex(FetchError, 'UIDVALIDITY'):
            fetch_new(config_for(server))

    def test_a_refused_login_leaves_the_password_out_even_when_the_server_echoes_it(self):
        server = self.serve(echo_password=True)
        with self.assertRaises(FetchError) as caught:
            fetch_new(config_for(server, password=PASSWORD))
        self.assertIn('rejected', str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))
        self.assertIn('***', str(caught.exception))

    def test_a_password_with_quote_and_backslash_stays_out_when_the_server_echoes_the_login_line(self):
        for password in ('has"quote', 'back\\slash', 'p@ss"w\\d', 'mixed\\"tail', "it's"):
            with self.subTest(password=password):
                server = self.serve(echo_password='line')
                with self.assertRaises(FetchError) as caught:
                    fetch_new(config_for(server, password=password))
                text = str(caught.exception)
                self.assertIn('rejected', text)
                self.assertIn('***', text)
                quoted = '"%s"' % password.replace('\\', '\\\\').replace('"', '\\"')
                for leaked in (password, quoted, quoted.replace('\\', '\\\\')):
                    self.assertNotIn(leaked, text)

    def test_a_refused_login_without_an_echo_is_a_fetch_error(self):
        server = self.serve()
        with self.assertRaisesRegex(FetchError, 'AUTHENTICATIONFAILED') as caught:
            fetch_new(config_for(server, password='wrong'))
        self.assertNotIn('wrong', str(caught.exception))

    # Token-mode mutants, each named and tied to the example that kills it:
    #   * `_login` ignores the token and falls back to the password login: killed by
    #     test_a_token_only_config_fetches_against_the_fake (the fetch fails) and by
    #     test_a_token_session_sends_the_same_read_only_commands (AUTHENTICATE never appears);
    #     test_a_token_only_config_appends_against_the_fake kills it on the Sent-copy path.
    #   * `_imap_scrubber` drops one of the three token forms (raw, base64 of the whole SASL
    #     string, base64 of the token alone): killed by
    #     test_the_token_is_scrubbed_from_an_error_raised_by_the_library, which embeds all three
    #     forms in the raised error and asserts each absent; the base64-SASL form alone is also
    #     killed by the echoed-refusal examples, whose server repeats the client's wire answer.
    def test_a_token_only_config_fetches_against_the_fake(self):
        server = self.serve(token=TOKEN)
        result = fetch_new(config_for(server, password=None, token=TOKEN))
        self.assertEqual([uid for uid, _ in result.messages], [1, 2, 5, 9])
        self.assertIn('AUTHENTICATE', server.commands)
        self.assertNotIn('LOGIN', server.commands)

    def test_a_token_session_sends_the_same_read_only_commands(self):
        server = self.serve(token=TOKEN)
        fetch_new(config_for(server, password=None, token=TOKEN))
        self.assertEqual(
            server.commands,
            ['CAPABILITY', 'AUTHENTICATE', 'EXAMINE', 'UID SEARCH'] + ['UID FETCH'] * 4 + ['LOGOUT'],
        )
        self.assertEqual(server.sessions[0]['selected'][0], 'EXAMINE')

    def test_a_refused_token_leaves_no_token_form_in_the_error_when_the_server_echoes_it(self):
        server = self.serve(token='real-fetch-token', echo_token=True)
        wrong = 'wrong-oauth-fetch-token'
        with self.assertRaisesRegex(FetchError, 'AUTHENTICATIONFAILED') as caught:
            fetch_new(config_for(server, password=None, token=wrong))
        text = str(caught.exception)
        self.assertIn('***', text)
        sasl = b'user=scout\x01auth=Bearer %s\x01\x01' % wrong.encode('utf-8')
        for leaked in (
            wrong,
            base64.b64encode(sasl).decode('ascii'),
            base64.b64encode(wrong.encode('utf-8')).decode('ascii'),
        ):
            self.assertNotIn(leaked, text)

    def test_the_token_is_scrubbed_from_an_error_raised_by_the_library(self):
        token = 'library-error-token'
        sasl = b'user=u\x01auth=Bearer %s\x01\x01' % token.encode('utf-8')
        forms = (
            token,
            base64.b64encode(sasl).decode('ascii'),
            base64.b64encode(token.encode('utf-8')).decode('ascii'),
        )
        config = ImapConfig('127.0.0.1', 1, 'none', 'u', password=None, token=token)
        with mock.patch.object(imaplib.IMAP4, '__init__', side_effect=OSError('boom %s' % ' '.join(forms))):
            with self.assertRaises(FetchError) as caught:
                fetch_new(config)
        for form in forms:
            self.assertNotIn(form, str(caught.exception))

    def test_the_credential_refusals_happen_before_any_connection(self):
        server = self.serve()
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        empty = os.path.join(directory.name, 'env')
        open(empty, 'w').close()
        base = {'SCOUT_ENV_FILE': empty, 'SCOUT_IMAP_HOST': 'h', 'SCOUT_IMAP_USER': 'u',
                'SCOUT_IMAP_PASSWORD': PASSWORD}
        for environ in (
            dict(base, SCOUT_IMAP_TOKEN=TOKEN),  # the password is set too: both is refused
            dict(base, SCOUT_IMAP_PASSWORD=''),  # the user without either credential
            {name: value for name, value in dict(base, SCOUT_IMAP_PASSWORD='').items()
             if name != 'SCOUT_IMAP_USER'},  # the user missing with a credential
            {name: value for name, value in base.items()
             if name not in ('SCOUT_IMAP_USER', 'SCOUT_IMAP_PASSWORD')},  # neither credential at all
        ):
            with self.subTest(environ=sorted(environ)), self.assertRaises(ConfigError):
                load_imap_config(environ)
        self.assertEqual(server.sessions, [])

    def test_a_connection_failure_is_a_fetch_error(self):
        server = self.serve()
        config = config_for(server)
        server.shutdown()
        server.server_close()
        with self.assertRaises(FetchError) as caught:
            fetch_new(config, timeout=2)
        self.assertNotIn('secret', str(caught.exception))

    def test_the_password_is_scrubbed_from_an_error_raised_by_the_library(self):
        config = ImapConfig('127.0.0.1', 1, 'none', 'u', PASSWORD)
        with mock.patch.object(imaplib.IMAP4, '__init__', side_effect=OSError('boom %s' % PASSWORD)):
            with self.assertRaises(FetchError) as caught:
                fetch_new(config)
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_ssl_mode_uses_a_verifying_context_and_starttls_mode_upgrades_before_login(self):
        config = ImapConfig('imap.example.org', 993, 'ssl', 'u', 'p')
        with mock.patch.object(imaplib, 'IMAP4_SSL', side_effect=OSError('stop')) as ssl_class:
            with self.assertRaises(FetchError):
                fetch_new(config, timeout=5)
        args, kwargs = ssl_class.call_args
        self.assertEqual((args, kwargs['timeout']), (('imap.example.org', 993), 5))
        self.assertTrue(kwargs['ssl_context'].check_hostname)

        server = self.serve()
        order = []
        with mock.patch.object(
            imaplib.IMAP4, 'starttls', lambda self, ssl_context=None: order.append('starttls')
        ):
            fetch_new(config_for(server, security='starttls'))
        self.assertEqual(order, ['starttls'])

    def test_round_trip_a_built_message_is_classified(self):
        message = build_message(
            {
                'from': 'Alice <alice@example.net>',
                'to': 'scout@example.org',
                'subject': 'Re: Hello',
                'body_text': 'Thanks, sounds good.',
                'in_reply_to': '<orig@example.org>',
            }
        )
        server = self.serve(messages={4: message.as_bytes(), 6: raw(6)})
        result = fetch_new(config_for(server))
        self.assertEqual(result.messages[0], (4, message.as_bytes()))
        reply = classify(result.messages[0][1])
        self.assertEqual((reply.kind, reply.in_reply_to, reply.from_addr), ('reply', '<orig@example.org>', 'alice@example.net'))
        self.assertEqual(classify(result.messages[1][1]).kind, 'unrelated')


if __name__ == '__main__':
    unittest.main()
