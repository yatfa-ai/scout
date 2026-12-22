"""SCOUT_SMTP_TOKEN_COMMAND and `send --chunk N` (scout-459): a fresh token per chunk of a send pass."""

import base64
import io
import json
import os
import shlex
import socket
import sys
import tempfile
import unittest
from unittest import mock

from scout_mail import ConfigError, DeliveryError, SmtpConfig, TokenCommandError, fetch_token, load_config, run_send_pass
from scout_mail.__main__ import main

from .fake_smtp import FakeSmtpServer
from .test_sendpass import item, received, statuses

SECRET = 'ya29.leak-sentinel-token'


def sasl_b64(user, token):
    return base64.b64encode(b'user=%s\x01auth=Bearer %s\x01\x01' % (user.encode(), token.encode())).decode('ascii')


class FetchTokenTest(unittest.TestCase):
    def config(self, command):
        return SmtpConfig('mx.example.org', 587, 'starttls', 'u', token_command=command)

    def run_python(self, code, timeout=30):
        return fetch_token(self.config('%s -c %s' % (sys.executable, shlex.quote(code))), timeout=timeout)

    def test_the_first_line_of_stdout_stripped_is_the_token(self):
        self.assertEqual(self.run_python('print("  tok-1  ");print("second line")'), 'tok-1')

    def test_a_non_zero_exit_names_the_status_and_never_the_output(self):
        code = 'import sys; print("%s"); sys.stderr.write("%s"); sys.exit(7)' % (SECRET, SECRET)
        with self.assertRaises(TokenCommandError) as caught:
            self.run_python(code)
        self.assertIn('exit status 7', str(caught.exception))
        self.assertNotIn(SECRET, str(caught.exception))

    def test_empty_output_a_blank_first_line_and_unusable_tokens_are_failures(self):
        for code in ('pass', 'print("")', 'print("")\nprint("tok")', 'print("a\\x01b")', 'print("caf\\u00e9")'):
            with self.subTest(code=code):
                with self.assertRaises(TokenCommandError):
                    self.run_python(code)

    def test_a_command_that_cannot_be_started_or_times_out_is_a_failure(self):
        with self.assertRaisesRegex(TokenCommandError, 'could not be run'):
            fetch_token(self.config('/nonexistent/scout-token-command'))
        with self.assertRaisesRegex(TokenCommandError, 'timed out after 0.5 seconds'):
            self.run_python('import time; time.sleep(5)', timeout=0.5)

    def test_it_runs_the_argv_without_a_shell(self):
        run = mock.Mock(return_value=mock.Mock(returncode=0, stdout='tok\n', stderr=''))
        token = fetch_token(self.config('get-token --who "a b" ; echo $HOME'), run=run)
        self.assertEqual(token, 'tok')
        run.assert_called_once_with(
            ['get-token', '--who', 'a b', ';', 'echo', '$HOME'], capture_output=True, text=True, timeout=30
        )

    def test_a_token_command_error_is_a_delivery_error(self):
        self.assertTrue(issubclass(TokenCommandError, DeliveryError))


class LoadConfigTest(unittest.TestCase):
    HOST = {'SCOUT_ENV_FILE': os.devnull, 'SCOUT_SMTP_HOST': 'mx.example.org'}

    def env(self, **extra):
        return dict(self.HOST, **extra)

    def test_the_command_with_a_user_loads_with_no_token_or_password(self):
        config = load_config(self.env(SCOUT_SMTP_USER='u', SCOUT_SMTP_TOKEN_COMMAND='get-token --fresh'))
        self.assertEqual((config.user, config.token, config.password, config.token_command), ('u', None, None, 'get-token --fresh'))

    def test_the_command_is_refused_with_a_token_or_a_password_and_without_a_user(self):
        for extra, pattern in (
            ({'SCOUT_SMTP_TOKEN': 'x'}, 'must not be set together'),
            ({'SCOUT_SMTP_PASSWORD': 'x'}, 'must not be set together'),
            ({'SCOUT_SMTP_TOKEN': 'x', 'SCOUT_SMTP_PASSWORD': 'y'}, 'must not both be set'),
            ({}, 'SCOUT_SMTP_USER is required'),
        ):
            with self.subTest(extra=extra):
                with self.assertRaisesRegex(ConfigError, pattern):
                    load_config(self.env(SCOUT_SMTP_TOKEN_COMMAND='get-token', **dict(extra, **({'SCOUT_SMTP_USER': 'u'} if extra else {}))))

    def test_an_empty_command_counts_as_unset_and_an_unbalanced_quote_is_refused(self):
        config = load_config(self.env(SCOUT_SMTP_TOKEN_COMMAND=''))
        self.assertIsNone(config.token_command)
        with self.assertRaisesRegex(ConfigError, 'not a usable command line') as caught:
            load_config(self.env(SCOUT_SMTP_USER='u', SCOUT_SMTP_TOKEN_COMMAND='get-token "unterminated'))
        self.assertNotIn('unterminated', str(caught.exception))

    def test_the_command_may_come_from_the_env_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'scout.env')
            with open(path, 'w') as handle:
                handle.write('SCOUT_SMTP_HOST=mx.example.org\nSCOUT_SMTP_USER=u\nSCOUT_SMTP_TOKEN_COMMAND=get-token --x\n')
            config = load_config({'SCOUT_ENV_FILE': path})
        self.assertEqual(config.token_command, 'get-token --x')

    def test_deliver_refuses_a_config_whose_token_was_never_fetched(self):
        from scout_mail import build_message, deliver

        message = build_message({'from': 'a@example.org', 'to': 'b@example.net', 'subject': 's', 'body_text': 'b'})
        config = SmtpConfig('127.0.0.1', 1, 'none', 'u', token_command='get-token')
        with mock.patch.object(socket, 'create_connection', side_effect=AssertionError('connected')):
            with self.assertRaisesRegex(DeliveryError, 'no token was fetched'):
                deliver(message, config)


class ChunkedPassTest(unittest.TestCase):
    """run_send_pass with a stub config_for_attempt and deliver_fn."""

    def setUp(self):
        self.base = SmtpConfig('mx.example.org', 587, 'starttls', 'u')
        self.calls = []
        self.delivered = []

    def fetch(self, attempt):
        self.calls.append(attempt)
        return SmtpConfig('mx.example.org', 587, 'starttls', 'u', token='tok-%d' % attempt)

    def deliver(self, message, config, suppressed=()):
        self.delivered.append(config.token)
        return {}

    def test_five_items_in_chunks_of_two_fetch_at_attempts_one_three_and_five(self):
        results = run_send_pass(
            [item(n) for n in range(1, 6)], self.base, send=True, deliver_fn=self.deliver,
            config_for_attempt=self.fetch, chunk=2,
        )
        self.assertEqual(statuses(results), ['sent'] * 5)
        self.assertEqual(self.calls, [1, 3, 5])
        self.assertEqual(self.delivered, ['tok-1', 'tok-1', 'tok-3', 'tok-3', 'tok-5'])

    def test_the_default_chunk_of_one_fetches_before_every_attempt(self):
        run_send_pass(
            [item(n) for n in range(1, 4)], self.base, send=True, deliver_fn=self.deliver, config_for_attempt=self.fetch,
        )
        self.assertEqual(self.calls, [1, 2, 3])

    def test_the_fetch_happens_after_the_gap_and_the_initial_wait_sleeps(self):
        events = []
        run_send_pass(
            [item(1), item(2)], self.base, send=True, min_gap_seconds=60, initial_wait_seconds=5, chunk=1,
            deliver_fn=lambda message, config, suppressed=(): events.append('deliver') or {},
            config_for_attempt=lambda attempt: events.append('fetch %d' % attempt) or self.base,
            sleep=lambda seconds: events.append('sleep %g' % seconds),
        )
        self.assertEqual(events, ['sleep 5', 'fetch 1', 'deliver', 'sleep 60', 'fetch 2', 'deliver'])

    def test_a_failure_at_the_second_chunk_defers_the_rest_and_keeps_the_earlier_sends(self):
        def fetch(attempt):
            if attempt == 3:
                raise TokenCommandError('SCOUT_SMTP_TOKEN_COMMAND failed with exit status 1')
            return self.fetch(attempt)

        sent = []
        results = run_send_pass(
            [item(n) for n in range(1, 6)], self.base, send=True, deliver_fn=self.deliver, config_for_attempt=fetch,
            chunk=2, on_sent=sent.append,
        )
        self.assertEqual(statuses(results), ['sent', 'sent', 'deferred', 'deferred', 'deferred'])
        for result in results[2:]:
            self.assertIn('SCOUT_SMTP_TOKEN_COMMAND', result['detail'])
        self.assertEqual(self.delivered, ['tok-1', 'tok-1'])
        self.assertEqual(len(sent), 2)

    def test_a_refused_item_and_a_suppressed_one_do_not_use_a_place_in_a_chunk(self):
        from scout_mail import SuppressedRecipient

        def deliver(message, config, suppressed=()):
            if 'r2@' in str(message['To']):
                raise SuppressedRecipient('suppressed')
            self.delivered.append(config.token)
            return {}

        batch = [item(1), item(2), dict(item(3), approved=False), item(4), item(5)]
        results = run_send_pass(
            batch, self.base, send=True, deliver_fn=deliver, config_for_attempt=self.fetch, chunk=2,
        )
        self.assertEqual(statuses(results), ['sent', 'refused', 'refused', 'sent', 'sent'])
        self.assertEqual(self.calls, [1, 3])
        self.assertEqual(self.delivered, ['tok-1', 'tok-1', 'tok-3'])

    def test_a_dry_run_and_the_limit_never_call_it(self):
        run_send_pass([item(1), item(2)], config_for_attempt=self.fetch)
        run_send_pass([item(1), item(2)], self.base, send=True, limit=0, deliver_fn=self.deliver, config_for_attempt=self.fetch)
        self.assertEqual(self.calls, [])

    def test_without_the_callback_every_attempt_gets_the_same_config(self):
        configs = []
        results = run_send_pass(
            [item(n) for n in range(1, 4)], self.base, send=True, chunk=2,
            deliver_fn=lambda message, config, suppressed=(): configs.append(config) or {},
        )
        self.assertEqual(statuses(results), ['sent'] * 3)
        self.assertTrue(all(c is self.base for c in configs))
        self.assertEqual([set(r) for r in results], [{'id', 'status', 'message_id', 'detail'}] * 3)

    def test_a_chunk_that_is_not_a_positive_integer_is_refused(self):
        for chunk in (0, -1, 1.5, True, '2'):
            with self.subTest(chunk=chunk):
                with self.assertRaises(ValueError):
                    run_send_pass([item(1)], chunk=chunk)


class TokenCommandCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.counter = os.path.join(self.dir.name, 'counter')
        self.marker = os.path.join(self.dir.name, 'ran')
        self.script = self.write_script(
            'token.py',
            'import os, sys\n'
            'counter, prefix = sys.argv[1], sys.argv[2]\n'
            'n = int(open(counter).read()) + 1 if os.path.exists(counter) else 1\n'
            'open(counter, "w").write(str(n))\n'
            'print("%s-%d" % (prefix, n))\n',
        )

    def write_script(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w') as handle:
            handle.write(text)
        return path

    def command(self, script=None, *args):
        return ' '.join([sys.executable, script or self.script] + list(args or [self.counter, 'tok']))

    def env(self, server, command, **extra):
        env = {
            'SCOUT_ENV_FILE': os.devnull,
            'SCOUT_SMTP_HOST': '127.0.0.1',
            'SCOUT_SMTP_PORT': str(server.port),
            'SCOUT_SMTP_SECURITY': 'none',
            'SCOUT_SMTP_USER': 'scout',
            'SCOUT_SMTP_TOKEN_COMMAND': command,
        }
        env.update(extra)
        return env

    def run_cli(self, argv, items, environ):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True):
            code = main(argv, stdin=io.StringIO(json.dumps(items)), stdout=out, stderr=err, sleep=lambda seconds: None)
        return code, out.getvalue(), err.getvalue()

    def accepted(self, count):
        return ['tok-%d' % n for n in range(1, count + 2)]

    def test_each_chunk_authenticates_with_a_different_token(self):
        with FakeSmtpServer(credentials=('scout', None), token=self.accepted(5)) as server:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--chunk', '2', '--min-gap-seconds', '1'],
                [item(n) for n in range(1, 6)], self.env(server, self.command()),
            )
            answers = [a for session in server.sessions for a in session['auth_answers']]
            count = received(server)
        self.assertEqual((code, err, count), (0, '', 5))
        self.assertEqual(statuses(json.loads(out)), ['sent'] * 5)
        self.assertEqual(answers, [sasl_b64('scout', 'tok-%d' % n) for n in (1, 1, 2, 2, 3)])

    def test_the_default_chunk_is_one_token_per_message(self):
        with FakeSmtpServer(credentials=('scout', None), token=self.accepted(3)) as server:
            code, out, err = self.run_cli(['send', '-', '--send'], [item(1), item(2), item(3)], self.env(server, self.command()))
            answers = [a for session in server.sessions for a in session['auth_answers']]
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(answers, [sasl_b64('scout', 'tok-%d' % n) for n in (1, 2, 3)])

    def test_the_command_is_run_once_before_anything_is_sent_and_its_token_is_reused_for_the_first_chunk(self):
        with FakeSmtpServer(credentials=('scout', None), token=self.accepted(2)) as server:
            self.run_cli(['send', '-', '--send', '--chunk', '5'], [item(1), item(2)], self.env(server, self.command()))
        with open(self.counter) as handle:
            self.assertEqual(handle.read(), '1')

    def test_a_command_that_fails_prints_nothing_or_times_out_exits_three_before_any_connection(self):
        scripts = {
            'exit1': 'import sys; print("%s"); sys.stderr.write("%s"); sys.exit(1)\n' % (SECRET, SECRET),
            'empty': 'pass\n',
        }
        with FakeSmtpServer(credentials=('scout', None), token=SECRET) as server:
            for name, text in scripts.items():
                with self.subTest(name=name):
                    path = self.write_script(name + '.py', text)
                    code, out, err = self.run_cli(
                        ['send', '-', '--send'], [item(1)], self.env(server, '%s %s' % (sys.executable, path))
                    )
                    self.assertEqual((code, out), (3, ''))
                    self.assertIn('refused before anything is sent', err)
                    self.assertNotIn(SECRET, err)
            with mock.patch('scout_mail.transport.TOKEN_COMMAND_TIMEOUT', 0.5):
                path = self.write_script('slow.py', 'import time; time.sleep(5)\n')
                code, out, err = self.run_cli(
                    ['send', '-', '--send'], [item(1)], self.env(server, '%s %s' % (sys.executable, path))
                )
            self.assertEqual((code, out), (3, ''))
            self.assertIn('timed out', err)
            self.assertEqual(server.sessions, [])

    def test_the_command_with_a_token_or_a_password_exits_three_before_any_connection(self):
        with FakeSmtpServer(credentials=('scout', None), token='x') as server:
            for extra in ({'SCOUT_SMTP_TOKEN': 'x'}, {'SCOUT_SMTP_PASSWORD': 'x'}):
                with self.subTest(extra=extra):
                    code, out, err = self.run_cli(['send', '-', '--send'], [item(1)], self.env(server, self.command(), **extra))
                    self.assertEqual((code, out), (3, ''))
                    self.assertIn('SCOUT_SMTP_TOKEN_COMMAND', err)
            self.assertEqual(server.sessions, [])
        self.assertFalse(os.path.exists(self.counter))

    def test_chunk_without_the_command_exits_two(self):
        with FakeSmtpServer() as server:
            env = self.env(server, '')
            for argv in (['send', '-', '--send', '--chunk', '2'], ['send', '-', '--chunk', '2']):
                with self.subTest(argv=argv):
                    code, out, err = self.run_cli(argv, [item(1)], env)
                    self.assertEqual((code, out), (2, ''))
                    self.assertIn('--chunk', err)
            self.assertEqual(server.sessions, [])

    def test_a_chunk_that_is_not_a_positive_whole_number_exits_two(self):
        for value in ('0', '-1', '1.5', 'x', ''):
            with self.subTest(value=value):
                code, out, err = self.run_cli(['send', '-', '--chunk', value], [], {'SCOUT_ENV_FILE': os.devnull})
                self.assertEqual((code, out), (2, ''))
        code, out, err = self.run_cli(['send', '-', '--chunk'], [], {'SCOUT_ENV_FILE': os.devnull})
        self.assertEqual(code, 2)

    def test_a_dry_run_never_runs_the_command(self):
        marker_script = self.write_script('mark.py', 'open(%r, "w").write("ran")\nprint("tok")\n' % self.marker)
        env = {'SCOUT_ENV_FILE': os.devnull, 'SCOUT_SMTP_TOKEN_COMMAND': '%s %s' % (sys.executable, marker_script)}
        with mock.patch.object(socket, 'create_connection', side_effect=AssertionError('connected')):
            code, out, err = self.run_cli(['send', '-', '--chunk', '2'], [item(1), item(2)], env)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(statuses(json.loads(out)), ['dry_run', 'dry_run'])
        self.assertFalse(os.path.exists(self.marker))

    def test_a_command_that_fails_at_a_later_chunk_stops_the_pass_and_exits_one(self):
        script = self.write_script(
            'flaky.py',
            'import os, sys\n'
            'counter = sys.argv[1]\n'
            'n = int(open(counter).read()) + 1 if os.path.exists(counter) else 1\n'
            'open(counter, "w").write(str(n))\n'
            'if n >= 2:\n    print("%s"); sys.stderr.write("%s"); sys.exit(1)\n'
            'print("tok-1")\n' % (SECRET, SECRET),
        )
        sent_out = os.path.join(self.dir.name, 'sent.json')
        with FakeSmtpServer(credentials=('scout', None), token='tok-1') as server:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--chunk', '2', '--sent-out', sent_out],
                [item(n) for n in range(1, 6)], self.env(server, self.command(script, self.counter)),
            )
            count = received(server)
        results = json.loads(out)
        self.assertEqual((code, count), (1, 2))
        self.assertEqual(statuses(results), ['sent', 'sent', 'deferred', 'deferred', 'deferred'])
        self.assertIn('SCOUT_SMTP_TOKEN_COMMAND', results[2]['detail'])
        self.assertIn('SCOUT_SMTP_TOKEN_COMMAND failed', err)
        with open(sent_out) as handle:
            self.assertEqual(len(json.load(handle)), 2)
        self.assertNotIn(SECRET, out + err)

    def test_a_rejected_token_leaks_nowhere(self):
        script = self.write_script('leak.py', 'print("%s")\n' % SECRET)
        sent_out = os.path.join(self.dir.name, 'sent.json')
        with FakeSmtpServer(credentials=('scout', None), token='the-real-token', echo_token=True) as server:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--sent-out', sent_out], [item(1), item(2)],
                self.env(server, '%s %s' % (sys.executable, script)),
            )
        results = json.loads(out)
        self.assertEqual((code, statuses(results)), (1, ['failed', 'deferred']))
        journal = ''
        if os.path.exists(sent_out):
            with open(sent_out) as handle:
                journal = handle.read()
        forms = [
            SECRET,
            sasl_b64('scout', SECRET),
            base64.b64encode(SECRET.encode()).decode('ascii'),
        ]
        for form in forms:
            self.assertNotIn(form, out + err + journal)


if __name__ == '__main__':
    unittest.main()
