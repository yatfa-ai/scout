"""SCOUT_IMAP_TOKEN_COMMAND (scout-475): a fresh OAuth token per IMAP connection of `fetch_new` / `append_sent`."""

import base64
import os
import shlex
import sys
import tempfile
import unittest
from unittest import mock

from scout_mail import (
    ConfigError,
    FetchError,
    FetchResult,
    ImapConfig,
    append_sent,
    fetch_new,
    load_imap_config,
    run_sent_pass,
)

from .fake_imap import FakeImapServer
from .test_imap import config_for, raw
from .test_sent import sent_bytes

SECRET = 'ya29.leak-sentinel-token'
COMMAND = 'get-imap-token --who me'


def python_command(code):
    return '%s -c %s' % (sys.executable, shlex.quote(code))


def sasl_b64(user, token):
    return base64.b64encode(b'user=%s\x01auth=Bearer %s\x01\x01' % (user.encode(), token.encode())).decode('ascii')


class LoadConfigTest(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.env_file = os.path.join(directory.name, 'empty.env')
        open(self.env_file, 'w').close()

    def env(self, **values):
        base = {
            'SCOUT_ENV_FILE': self.env_file,
            'SCOUT_IMAP_HOST': 'imap.example.org',
            'SCOUT_IMAP_USER': 'u',
            'SCOUT_IMAP_TOKEN_COMMAND': COMMAND,
        }
        base.update(values)
        return base

    def test_a_command_with_a_user_is_accepted_and_hidden_from_the_repr(self):
        config = load_imap_config(self.env(SCOUT_IMAP_TOKEN_COMMAND='  %s  ' % COMMAND))
        self.assertEqual((config.token_command, config.token, config.password), (COMMAND, None, None))
        self.assertNotIn('get-imap-token', repr(config))

    def test_a_command_is_refused_beside_a_password_or_a_token(self):
        for extra in ({'SCOUT_IMAP_PASSWORD': 'pw'}, {'SCOUT_IMAP_TOKEN': 'tok'}):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_TOKEN_COMMAND must not be set together'):
                    load_imap_config(self.env(**extra))

    def test_a_command_needs_a_user(self):
        environ = self.env()
        del environ['SCOUT_IMAP_USER']
        with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_USER is required with SCOUT_IMAP_TOKEN_COMMAND'):
            load_imap_config(environ)

    def test_an_unparseable_command_is_refused(self):
        with self.assertRaisesRegex(ConfigError, 'not a usable command line'):
            load_imap_config(self.env(SCOUT_IMAP_TOKEN_COMMAND='get-token "unterminated'))

    def test_a_blank_command_is_stripped_to_unset_and_gets_the_old_required_error(self):
        with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_PASSWORD or SCOUT_IMAP_TOKEN is required'):
            load_imap_config(self.env(SCOUT_IMAP_TOKEN_COMMAND='   '))

    def test_an_empty_command_counts_as_unset(self):
        with self.assertRaisesRegex(ConfigError, 'SCOUT_IMAP_PASSWORD or SCOUT_IMAP_TOKEN is required'):
            load_imap_config(self.env(SCOUT_IMAP_TOKEN_COMMAND=''))
        config = load_imap_config(self.env(SCOUT_IMAP_TOKEN_COMMAND='', SCOUT_IMAP_PASSWORD='pw'))
        self.assertIsNone(config.token_command)


class ServedTest(unittest.TestCase):
    def serve(self, messages=None, **kwargs):
        server = FakeImapServer({1: raw(1), 2: raw(2)} if messages is None else messages, **kwargs)
        self.addCleanup(server.server_close)
        server.__enter__()
        self.addCleanup(server.__exit__)
        return server

    def command_config(self, server, **extra):
        return config_for(server, password=None, token_command=COMMAND, **extra)


class FetchNewTest(ServedTest):
    def test_the_commands_token_is_what_the_server_sees_on_the_wire(self):
        server = self.serve(token='tok-one')
        with mock.patch('scout_mail.imap.fetch_token', return_value='tok-one') as fetch:
            result = fetch_new(self.command_config(server))
        self.assertEqual([uid for uid, _ in result.messages], [1, 2])
        self.assertEqual(fetch.call_count, 1)
        self.assertEqual(fetch.call_args.kwargs['setting'], 'SCOUT_IMAP_TOKEN_COMMAND')
        self.assertEqual(server.commands[:2], ['CAPABILITY', 'AUTHENTICATE'])  # the fake refuses any other token

    def test_every_connection_runs_the_command_again_and_logs_in_with_the_new_token(self):
        server = self.serve(token='tok-one')
        config = self.command_config(server)
        with mock.patch('scout_mail.imap.fetch_token', side_effect=['tok-one', 'tok-two']) as fetch:
            fetch_new(config)
            server.token = 'tok-two'
            fetch_new(config)
        self.assertEqual(fetch.call_count, 2)
        # The fake accepts only its current token, so both logins succeeding means each carried its own.
        self.assertEqual(server.commands.count('AUTHENTICATE'), 2)
        self.assertEqual(server.commands.count('EXAMINE'), 2)

    def test_the_real_command_is_run_without_a_shell_and_its_first_line_is_the_token(self):
        server = self.serve(token='tok-real')
        config = self.command_config(server)
        config = ImapConfig(**{**config.__dict__, 'token_command': python_command('print("  tok-real  ");print("x")')})
        self.assertEqual([uid for uid, _ in fetch_new(config).messages], [1, 2])

    def test_the_password_and_fixed_token_paths_never_run_a_command(self):
        server = self.serve(token='fixed-tok')
        with mock.patch('scout_mail.imap.fetch_token') as fetch:
            fetch_new(config_for(server, password=None, token='fixed-tok'))
            fetch_new(config_for(server))
            # A fixed token beside a command (a hand-built config) keeps the fixed token.
            fetch_new(config_for(server, password=None, token='fixed-tok', token_command=COMMAND))
        fetch.assert_not_called()

    def test_a_failing_command_is_a_fetch_error_naming_the_setting_and_opens_no_connection(self):
        server = self.serve(token='tok')
        cases = {
            'exit': ('import sys; print("%s"); sys.stderr.write("%s"); sys.exit(7)' % (SECRET, SECRET), 'exit status 7'),
            'nothing': ('pass', 'printed no token'),
            'missing': (None, 'could not be run'),
        }
        for name, (code, expected) in cases.items():
            with self.subTest(name):
                command = python_command(code) if code else '/nonexistent/scout-imap-token-command'
                config = config_for(server, password=None, token_command=command)
                with self.assertRaises(FetchError) as caught:
                    fetch_new(config)
                text = str(caught.exception)
                self.assertIn('SCOUT_IMAP_TOKEN_COMMAND', text)
                self.assertNotIn('SCOUT_SMTP', text)
                self.assertIn(expected, text)
                self.assertNotIn(SECRET, text)
        self.assertEqual(server.sessions, [])

    def test_a_command_that_times_out_is_a_fetch_error_and_opens_no_connection(self):
        server = self.serve(token='tok')
        config = config_for(server, password=None, token_command=python_command('import time; time.sleep(30)'))
        with mock.patch('scout_mail.transport.TOKEN_COMMAND_TIMEOUT', 0.2):
            with self.assertRaisesRegex(FetchError, 'SCOUT_IMAP_TOKEN_COMMAND timed out after 0.2 seconds'):
                fetch_new(config)
        self.assertEqual(server.sessions, [])

    def test_the_fetched_token_is_scrubbed_from_an_echoed_refusal(self):
        server = self.serve(token='the-real-one', echo_token=True)
        fetched = 'fetched-but-refused-token'
        with mock.patch('scout_mail.imap.fetch_token', return_value=fetched):
            with self.assertRaisesRegex(FetchError, 'AUTHENTICATIONFAILED') as caught:
                fetch_new(self.command_config(server))
        text = str(caught.exception)
        self.assertIn('***', text)
        for leaked in (fetched, sasl_b64('scout', fetched), base64.b64encode(fetched.encode()).decode('ascii')):
            self.assertNotIn(leaked, text)

    def test_the_command_is_not_run_when_the_arguments_are_refused_first(self):
        with mock.patch('scout_mail.imap.fetch_token') as fetch:
            with self.assertRaises(ValueError):
                fetch_new(ImapConfig('127.0.0.1', 1, 'none', 'u', password=None, token_command=COMMAND), limit=0)
        fetch.assert_not_called()


class AppendSentTest(ServedTest):
    def test_each_append_logs_in_with_a_fresh_token(self):
        server = self.serve(token='tok-one')
        config = self.command_config(server)
        with mock.patch('scout_mail.imap.fetch_token', side_effect=['tok-one', 'tok-two']) as fetch:
            append_sent(config, sent_bytes())
            server.token = 'tok-two'
            append_sent(config, sent_bytes())
        self.assertEqual(fetch.call_count, 2)
        self.assertEqual(len(server.appended['Sent']), 2)
        self.assertEqual(server.commands.count('AUTHENTICATE'), 2)

    def test_a_failing_command_is_a_fetch_error_and_nothing_is_appended(self):
        server = self.serve(token='tok')
        config = config_for(server, password=None, token_command=python_command('import sys; sys.exit(3)'))
        with self.assertRaisesRegex(FetchError, 'SCOUT_IMAP_TOKEN_COMMAND failed with exit status 3'):
            append_sent(config, sent_bytes())
        self.assertEqual((server.sessions, server.appended), ([], {}))

    def test_the_fetched_token_is_scrubbed_from_an_echoed_refusal(self):
        server = self.serve(token='the-real-one', echo_token=True)
        fetched = 'append-fetched-refused-token'
        with mock.patch('scout_mail.imap.fetch_token', return_value=fetched):
            with self.assertRaises(FetchError) as caught:
                append_sent(self.command_config(server), sent_bytes())
        self.assertNotIn(fetched, str(caught.exception))
        self.assertNotIn(sasl_b64('scout', fetched), str(caught.exception))


class SentPassTest(unittest.TestCase):
    def test_the_sent_folder_config_carries_the_token_command_through(self):
        seen = []

        def fetch_fn(config, *args, **kwargs):
            seen.append(config)
            return FetchResult(uidvalidity=7, messages=[])

        config = ImapConfig('127.0.0.1', 1, 'none', 'u', password=None, token_command=COMMAND, sent_mailbox='Sent')
        run_sent_pass(config, [], fetch_fn=fetch_fn)
        self.assertEqual((seen[0].mailbox, seen[0].token_command, seen[0].token), ('Sent', COMMAND, None))


if __name__ == '__main__':
    unittest.main()
