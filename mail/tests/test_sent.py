import base64
import imaplib
import unittest
from unittest import mock

from scout_mail import FetchError, ImapConfig, append_sent, build_message, fetch_new, load_imap_config

from .fake_imap import FakeImapServer

PASSWORD = 'hunter2-sentinel-password'
TOKEN = 'ya29.sentinel-append-token'


def sent_bytes():
    return build_message(
        {
            'from': 'Scout <scout@example.org>',
            'to': 'Bob <bob@example.net>',
            'subject': 'Caf\u00e9 plans',
            'body_text': 'Salut Bob,\n\nOn se voit \u00e0 midi \u2014 caf\u00e9 \u2615?\n',
        }
    ).as_bytes()


def config_for(server, **extra):
    values = dict(host='127.0.0.1', port=server.port, security='none', user='scout', password='secret')
    values.update(extra)
    return ImapConfig(**values)


class AppendSentTest(unittest.TestCase):
    def serve(self, **kwargs):
        server = FakeImapServer(**kwargs)
        self.addCleanup(server.server_close)
        server._thread.start()
        self.addCleanup(server.shutdown)
        return server

    def test_the_bytes_arrive_byte_identical_with_crlf_and_non_ascii_body_intact(self):
        server = self.serve()
        raw = sent_bytes()
        self.assertIn(b'\r\n', raw)
        self.assertIsNone(append_sent(config_for(server), raw))
        self.assertEqual([body for _, body in server.appended['Sent']], [raw])

    def test_raw_eight_bit_utf8_bytes_arrive_byte_identical(self):
        server = self.serve()
        raw = 'Subject: x\r\nContent-Type: text/plain; charset=utf-8\r\n\r\ncaf\u00e9 \u2615\r\n'.encode('utf-8')
        self.assertTrue(any(byte > 127 for byte in raw))
        append_sent(config_for(server), raw)
        self.assertEqual(server.appended['Sent'][0][1], raw)

    def test_a_large_message_with_a_literal_that_looks_like_commands_arrives_whole(self):
        server = self.serve()
        raw = b'Subject: x\r\n\r\n' + b'a1 LOGOUT\r\n* BYE\r\n' * 5000
        append_sent(config_for(server), raw)
        self.assertEqual(server.appended['Sent'][0][1], raw)
        self.assertEqual(server.commands, ['CAPABILITY', 'LOGIN', 'APPEND', 'LOGOUT'])

    def test_the_copy_is_flagged_seen(self):
        server = self.serve()
        append_sent(config_for(server), sent_bytes())
        self.assertEqual(server.appended['Sent'][0][0], ['\\Seen'])

    def test_the_target_folder_comes_from_the_setting_and_an_argument_wins(self):
        server = self.serve(folders=('Sent', 'Sent Items', 'Archive/Out'))
        raw = sent_bytes()
        append_sent(config_for(server, sent_mailbox='Sent Items'), raw)
        append_sent(config_for(server, sent_mailbox='Sent Items'), raw, mailbox='Archive/Out')
        append_sent(config_for(server), raw)  # the default is Sent
        self.assertEqual(
            {name: len(items) for name, items in server.appended.items()},
            {'Sent Items': 1, 'Archive/Out': 1, 'Sent': 1},
        )

    def test_the_sent_mailbox_setting_is_read_from_the_environment(self):
        base = {'SCOUT_ENV_FILE': '/nonexistent-ignored', 'SCOUT_IMAP_HOST': 'imap.example.org',
                'SCOUT_IMAP_USER': 'u', 'SCOUT_IMAP_PASSWORD': PASSWORD}
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as directory:
            empty = os.path.join(directory, 'env')
            open(empty, 'w').close()
            base['SCOUT_ENV_FILE'] = empty
            self.assertEqual(load_imap_config(base).sent_mailbox, 'Sent')
            self.assertEqual(load_imap_config(dict(base, SCOUT_IMAP_SENT_MAILBOX='')).sent_mailbox, 'Sent')
            self.assertEqual(
                load_imap_config(dict(base, SCOUT_IMAP_SENT_MAILBOX='INBOX.Sent Mail')).sent_mailbox,
                'INBOX.Sent Mail',
            )
            self.assertEqual(load_imap_config(base).mailbox, 'INBOX')
            from scout_mail import ConfigError

            with self.assertRaisesRegex(ConfigError, 'SENT_MAILBOX'):
                load_imap_config(dict(base, SCOUT_IMAP_SENT_MAILBOX='Envoy\u00e9s'))
            with open(empty, 'w') as handle:
                handle.write('SCOUT_IMAP_SENT_MAILBOX=From File\n')
            self.assertEqual(load_imap_config(base).sent_mailbox, 'From File')

    def test_an_explicit_config_without_the_new_field_still_works(self):
        config = ImapConfig('h', 993, 'ssl', 'u', 'p')
        self.assertEqual((config.mailbox, config.sent_mailbox), ('INBOX', 'Sent'))

    def test_a_missing_folder_raises_with_the_server_text(self):
        server = self.serve(folders=())
        with self.assertRaisesRegex(FetchError, 'TRYCREATE.*no such mailbox Sent') as caught:
            append_sent(config_for(server), sent_bytes())
        self.assertNotIn('secret', str(caught.exception))
        self.assertEqual(server.appended, {})
        self.assertEqual(server.commands[-1], 'LOGOUT')

    def test_a_refused_login_leaves_the_password_out_even_when_the_server_echoes_it(self):
        for echo in (True, 'line'):
            for password in (PASSWORD, 'p@ss"w\\d'):
                with self.subTest(echo=echo, password=password):
                    server = self.serve(echo_password=echo)
                    with self.assertRaises(FetchError) as caught:
                        append_sent(config_for(server, password=password), sent_bytes())
                    text = str(caught.exception)
                    self.assertIn('rejected', text)
                    self.assertIn('***', text)
                    self.assertNotIn(password, text)
                    self.assertNotIn('"%s"' % password.replace('\\', '\\\\').replace('"', '\\"'), text)
                    self.assertEqual(server.appended, {})

    def test_a_refused_login_without_an_echo_is_a_fetch_error(self):
        server = self.serve()
        with self.assertRaisesRegex(FetchError, 'AUTHENTICATIONFAILED'):
            append_sent(config_for(server, password='wrong'), sent_bytes())

    # Token-mode mutants killed here, on the Sent-copy path: `_login` ignoring the token (the
    # append below fails and the session never carries AUTHENTICATE), and `_imap_scrubber`
    # dropping the base64-SASL token form (the echoed refusal carries it). The full mutant list
    # and the examples that kill the other two forms sit in test_imap.py's FetchTest.
    def test_a_token_only_config_appends_against_the_fake(self):
        server = self.serve(token=TOKEN)
        raw = sent_bytes()
        self.assertIsNone(append_sent(config_for(server, password=None, token=TOKEN), raw))
        self.assertEqual(server.appended['Sent'][0][1], raw)
        self.assertEqual(server.commands, ['CAPABILITY', 'AUTHENTICATE', 'APPEND', 'LOGOUT'])

    def test_a_refused_token_leaves_no_token_form_in_the_error_when_the_server_echoes_it(self):
        server = self.serve(token='real-append-token', echo_token=True)
        wrong = 'wrong-oauth-append-token'
        with self.assertRaisesRegex(FetchError, 'AUTHENTICATIONFAILED') as caught:
            append_sent(config_for(server, password=None, token=wrong), sent_bytes())
        text = str(caught.exception)
        self.assertIn('***', text)
        sasl = b'user=scout\x01auth=Bearer %s\x01\x01' % wrong.encode('utf-8')
        for leaked in (
            wrong,
            base64.b64encode(sasl).decode('ascii'),
            base64.b64encode(wrong.encode('utf-8')).decode('ascii'),
        ):
            self.assertNotIn(leaked, text)
        self.assertEqual(server.appended, {})

    def test_appending_to_the_mailbox_that_is_read_is_refused_before_any_network_call(self):
        server = self.serve()
        cases = (
            (config_for(server, sent_mailbox='INBOX'), {}),  # the sent setting names the read mailbox
            (config_for(server), {'mailbox': 'INBOX'}),  # the argument names it
            (config_for(server), {'mailbox': 'inbox'}),  # INBOX is case-insensitive in IMAP
            (config_for(server, mailbox='Replies'), {'mailbox': 'Replies'}),
        )
        for config, kwargs in cases:
            with self.subTest(sent_mailbox=config.sent_mailbox, mailbox=config.mailbox, kwargs=kwargs):
                with mock.patch.object(imaplib, 'IMAP4', side_effect=AssertionError('connected')):
                    with self.assertRaisesRegex(FetchError, 'mailbox that is read'):
                        append_sent(config, sent_bytes(), **kwargs)
        self.assertEqual(server.sessions, [])

    def test_the_session_is_exactly_capability_login_append_logout(self):
        server = self.serve()
        append_sent(config_for(server), sent_bytes())
        self.assertEqual(server.commands, ['CAPABILITY', 'LOGIN', 'APPEND', 'LOGOUT'])
        for verb in ('SELECT', 'EXAMINE', 'STORE', 'EXPUNGE', 'DELETE', 'COPY', 'UID FETCH', 'UID SEARCH'):
            self.assertNotIn(verb, server.commands)
        self.assertNotIn('selected', server.sessions[0])

    def test_a_failed_append_still_logs_out(self):
        server = self.serve(folders=())
        with self.assertRaises(FetchError):
            append_sent(config_for(server), sent_bytes())
        self.assertEqual(server.commands, ['CAPABILITY', 'LOGIN', 'APPEND', 'LOGOUT'])

    def test_bad_arguments_are_refused_before_any_connection(self):
        server = self.serve()
        config = config_for(server)
        for raw in ('text', b'', None):
            with self.subTest(raw=raw):
                with self.assertRaises(ValueError):
                    append_sent(config, raw)
        for mailbox in ('', 'Envoy\u00e9s', 'a\r\nb'):
            with self.subTest(mailbox=mailbox):
                with self.assertRaises(ValueError):
                    append_sent(config, sent_bytes(), mailbox=mailbox)
        self.assertEqual(server.sessions, [])

    def test_a_connection_failure_is_a_fetch_error_without_the_password(self):
        server = self.serve()
        config = config_for(server, password=PASSWORD)
        server.shutdown()
        server.server_close()
        with self.assertRaises(FetchError) as caught:
            append_sent(config, sent_bytes(), timeout=2)
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_the_password_is_scrubbed_from_an_error_raised_by_the_library(self):
        config = ImapConfig('127.0.0.1', 1, 'none', 'u', PASSWORD)
        with mock.patch.object(imaplib.IMAP4, '__init__', side_effect=OSError('boom %s' % PASSWORD)):
            with self.assertRaises(FetchError) as caught:
                append_sent(config, sent_bytes())
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_fetch_new_stays_read_only_beside_it(self):
        server = self.serve(messages={1: b'Subject: a\r\n\r\nb\r\n'})
        fetch_new(config_for(server))
        self.assertNotIn('APPEND', server.commands)
        self.assertEqual(server.appended, {})


if __name__ == '__main__':
    unittest.main()
