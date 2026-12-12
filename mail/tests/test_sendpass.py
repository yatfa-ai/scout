import contextlib
import io
import json
import os
import socket
import tempfile
import unittest
from unittest import mock

from scout_mail import ConfigError, DeliveryError, SmtpConfig, SuppressedRecipient, run_send_pass
from scout_mail.__main__ import main

from .fake_smtp import FakeSmtpServer

PASSWORD = 'pass-word-xyz-123'


def spec(to='alice@example.net', subject='Hello', body='Hi there.'):
    return {'from': 'Scout <scout@example.org>', 'to': to, 'subject': subject, 'body_text': body}


def item(item_id, to=None, **extra):
    value = {'id': item_id, 'approved': True, 'spec': spec(to or 'r%s@example.net' % item_id)}
    value.update(extra)
    return value


def statuses(results):
    return [r['status'] for r in results]


def message_ids(server):
    found = []
    for session in server.sessions:
        for raw in session['messages']:
            for line in raw.decode('latin-1').split('\r\n'):
                if line.lower().startswith('message-id:'):
                    found.append(line.split(':', 1)[1].strip())
    return found


def received(server):
    return sum(len(s['messages']) for s in server.sessions)


def config(server, **extra):
    values = dict(host='127.0.0.1', port=server.port, security='none')
    values.update(extra)
    return SmtpConfig(**values)


class SendPassTest(unittest.TestCase):
    def test_a_dry_run_is_the_default_and_the_server_records_nothing(self):
        with FakeSmtpServer() as server:
            results = run_send_pass([item(1), item(2)], config(server))
        self.assertEqual(statuses(results), ['dry_run', 'dry_run'])
        self.assertEqual(server.sessions, [])
        self.assertTrue(all(r['message_id'].startswith('<') for r in results))

    def test_a_dry_run_needs_no_config_and_never_calls_deliver(self):
        deliver_fn = mock.Mock()
        results = run_send_pass([item(1)], deliver_fn=deliver_fn)
        self.assertEqual(statuses(results), ['dry_run'])
        deliver_fn.assert_not_called()

    def test_send_true_without_a_config_raises_before_touching_any_item(self):
        deliver_fn = mock.Mock()
        with self.assertRaises(ConfigError):
            run_send_pass([item(1)], send=True, deliver_fn=deliver_fn)
        deliver_fn.assert_not_called()

    def test_send_true_delivers_every_item_and_the_report_matches_what_arrived(self):
        with FakeSmtpServer() as server:
            results = run_send_pass([item(1), item('b'), item(3)], config(server), send=True)
            arrived = message_ids(server)
            rcpt = [r for s in server.sessions for r in s['rcpt']]
        self.assertEqual(statuses(results), ['sent'] * 3)
        self.assertEqual([r['id'] for r in results], [1, 'b', 3])
        self.assertEqual([r['message_id'] for r in results], arrived)
        self.assertEqual(rcpt, ['r1@example.net', 'rb@example.net', 'r3@example.net'])

    def test_a_partially_refused_recipient_is_listed_in_the_detail_of_a_sent_item(self):
        both = item(1, to=['alice@example.net', 'bob@example.net'])
        with FakeSmtpServer(reject=['bob@example.net']) as server:
            (result,) = run_send_pass([both], config(server), send=True)
        self.assertEqual(result['status'], 'sent')
        self.assertIn('bob@example.net', result['detail'])
        self.assertNotIn('alice@example.net', result['detail'])

    def test_anything_but_the_literal_true_is_refused_and_the_server_sees_nothing(self):
        for approved in ('true', 1, 'yes', None, [True], False):
            with self.subTest(approved=approved):
                bad = item(1, approved=approved)
                with FakeSmtpServer() as server:
                    (result,) = run_send_pass([bad], config(server), send=True)
                self.assertEqual((result['status'], result['message_id']), ('refused', None))
                self.assertEqual(server.sessions, [])

    def test_a_missing_approved_key_and_a_missing_spec_are_refused(self):
        no_approved = {'id': 1, 'spec': spec()}
        no_spec = {'id': 2, 'approved': True}
        with FakeSmtpServer() as server:
            results = run_send_pass([no_approved, no_spec], config(server), send=True)
        self.assertEqual(statuses(results), ['refused', 'refused'])
        self.assertEqual(server.sessions, [])

    def test_a_spec_build_message_refuses_is_refused_and_the_others_still_go(self):
        broken = item(1)
        broken['spec']['subject'] = 'x\ny'
        with FakeSmtpServer() as server:
            results = run_send_pass([broken, item(2)], config(server), send=True)
            count = received(server)
        self.assertEqual(statuses(results), ['refused', 'sent'])
        self.assertIn('refused', results[0]['detail'])
        self.assertEqual(count, 1)

    def test_a_malformed_item_or_id_is_refused_without_aborting_the_pass(self):
        batch = ['nope', {'approved': True, 'spec': spec()}, item(True), item(''), item([1]), item(5)]
        results = run_send_pass(batch)
        self.assertEqual(statuses(results), ['refused'] * 5 + ['dry_run'])
        self.assertEqual([r['id'] for r in results], [None, None, None, None, None, 5])
        json.dumps(results)

    def test_a_suppressed_recipient_is_refused_while_a_sibling_item_is_still_sent(self):
        blocked = item(1, to='Bounced@Example.net')
        with FakeSmtpServer() as server:
            results = run_send_pass(
                [blocked, item(2)], config(server), send=True, suppressed={'bounced@example.net'}
            )
            rcpt = [r for s in server.sessions for r in s['rcpt']]
        self.assertEqual(statuses(results), ['refused', 'sent'])
        self.assertEqual(results[0]['detail'], 'suppressed recipient(s): bounced@example.net')
        self.assertEqual(rcpt, ['r2@example.net'])

    def test_a_dry_run_checks_suppression_too(self):
        results = run_send_pass([item(1, to='bob@example.net'), item(2)], suppressed=['BOB@example.net'])
        self.assertEqual(statuses(results), ['refused', 'dry_run'])

    def test_the_suppression_set_is_also_handed_to_deliver(self):
        deliver_fn = mock.Mock(return_value={})
        run_send_pass([item(1)], object(), send=True, suppressed={'x@example.net'}, deliver_fn=deliver_fn)
        self.assertEqual(deliver_fn.call_args.kwargs['suppressed'], {'x@example.net'})

    def test_deliver_raising_suppressed_recipient_is_a_refusal_not_a_failure(self):
        deliver_fn = mock.Mock(side_effect=[SuppressedRecipient({'a@example.net'}), {}])
        results = run_send_pass([item(1), item(2)], object(), send=True, deliver_fn=deliver_fn)
        self.assertEqual(statuses(results), ['refused', 'sent'])

    def test_limit_two_of_five_sends_two_and_defers_three(self):
        with FakeSmtpServer() as server:
            results = run_send_pass([item(n) for n in range(5)], config(server), send=True, limit=2)
            count = received(server)
        self.assertEqual(statuses(results), ['sent', 'sent', 'deferred', 'deferred', 'deferred'])
        self.assertEqual(count, 2)

    def test_a_refused_item_does_not_use_up_the_limit(self):
        batch = [item(1, approved=False), item(2), item(3)]
        results = run_send_pass(batch, limit=1)
        self.assertEqual(statuses(results), ['refused', 'dry_run', 'deferred'])

    def test_limit_zero_defers_everything_and_a_dry_run_applies_the_limit_too(self):
        self.assertEqual(statuses(run_send_pass([item(1), item(2)], limit=0)), ['deferred', 'deferred'])
        self.assertEqual(statuses(run_send_pass([item(1), item(2)], limit=1)), ['dry_run', 'deferred'])

    def test_a_bad_limit_or_gap_raises_value_error(self):
        for kwargs in ({'limit': -1}, {'limit': 1.5}, {'limit': True}, {'min_gap_seconds': -1}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                run_send_pass([item(1)], **kwargs)

    def test_min_gap_seconds_sleeps_between_sends_n_minus_one_times(self):
        sleeps = []
        deliver_fn = mock.Mock(return_value={})
        run_send_pass(
            [item(1), item(2), item(3), item(4)],
            object(),
            send=True,
            min_gap_seconds=7,
            deliver_fn=deliver_fn,
            sleep=sleeps.append,
        )
        self.assertEqual(sleeps, [7, 7, 7])
        self.assertEqual(deliver_fn.call_count, 4)

    def test_no_sleep_for_a_single_send_a_dry_run_or_a_zero_gap(self):
        sleeps = []
        run_send_pass([item(1), item(2)], min_gap_seconds=5, sleep=sleeps.append)
        run_send_pass([item(1), item(2)], object(), send=True, deliver_fn=lambda *a, **k: {}, sleep=sleeps.append)
        run_send_pass([item(1)], object(), send=True, min_gap_seconds=5, deliver_fn=lambda *a, **k: {}, sleep=sleeps.append)
        self.assertEqual(sleeps, [])

    def test_a_deferred_or_refused_item_does_not_cost_a_gap(self):
        sleeps = []
        run_send_pass(
            [item(1), item(2, approved=False), item(3), item(4)],
            object(),
            send=True,
            limit=2,
            min_gap_seconds=3,
            deliver_fn=lambda *a, **k: {},
            sleep=sleeps.append,
        )
        self.assertEqual(sleeps, [3])

    def test_rejected_auth_fails_the_first_item_defers_the_rest_and_hides_the_password(self):
        secret = 'echoed-secret-xyz'
        with FakeSmtpServer(credentials=('scout', 'a-different-password')) as server:
            results = run_send_pass(
                [item(1), item(2), item(3)], config(server, user='scout', password=secret), send=True
            )
            count = received(server)
        self.assertEqual(statuses(results), ['failed', 'deferred', 'deferred'])
        self.assertEqual(count, 0)
        self.assertIn('535', results[0]['detail'])
        self.assertNotIn(secret, json.dumps(results))

    def test_a_refused_item_after_a_failure_stays_refused_not_deferred(self):
        deliver_fn = mock.Mock(side_effect=DeliveryError('boom'))
        results = run_send_pass(
            [item(1), item(2, approved=False), item(3)], object(), send=True, deliver_fn=deliver_fn
        )
        self.assertEqual(statuses(results), ['failed', 'refused', 'deferred'])
        self.assertEqual(deliver_fn.call_count, 1)

    def test_every_recipient_refused_is_a_failed_item(self):
        with FakeSmtpServer(reject=['r1@example.net']) as server:
            results = run_send_pass([item(1), item(2)], config(server), send=True)
        self.assertEqual(statuses(results), ['failed', 'deferred'])

    def test_duplicate_ids_are_refused_wherever_they_occur_and_nothing_is_sent_for_them(self):
        with FakeSmtpServer() as server:
            results = run_send_pass([item(1), item(2), item(1, to='other@example.net')], config(server), send=True)
            rcpt = [r for s in server.sessions for r in s['rcpt']]
        self.assertEqual(statuses(results), ['refused', 'sent', 'refused'])
        self.assertIn('duplicate', results[0]['detail'])
        self.assertEqual(rcpt, ['r2@example.net'])

    def test_a_string_id_and_an_integer_id_that_look_alike_are_distinct(self):
        self.assertEqual(statuses(run_send_pass([item(1), item('1')])), ['dry_run', 'dry_run'])

    def test_results_are_json_serialisable_with_the_documented_keys(self):
        (result,) = run_send_pass([item(1)])
        self.assertEqual(sorted(result), ['detail', 'id', 'message_id', 'status'])
        json.dumps(result)


def _no_network(*args, **kwargs):
    raise AssertionError('the dry run opened a socket')


class SendCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)

    def path(self, name, text):
        path = os.path.join(self.dir.name, name)
        with open(path, 'w', encoding='utf-8') as handle:
            handle.write(text)
        return path

    def run_cli(self, argv, stdin='', environ=None):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.dict(os.environ, environ or {}, clear=environ is not None))
            code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def test_without_send_no_connection_is_opened_and_no_smtp_settings_are_read(self):
        batch = json.dumps([item(1), item(2)])
        with mock.patch.object(socket, 'socket', side_effect=_no_network), mock.patch.object(
            socket, 'create_connection', side_effect=_no_network
        ), mock.patch('scout_mail.__main__.load_config', side_effect=AssertionError('loaded settings')):
            code, out, err = self.run_cli(['send', '-'], stdin=batch, environ={})
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(statuses(json.loads(out)), ['dry_run', 'dry_run'])

    def test_send_delivers_through_the_configured_server_and_exits_zero(self):
        with FakeSmtpServer() as server:
            env = {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}
            code, out, err = self.run_cli(['send', '-', '--send'], stdin=json.dumps([item(1)]), environ=env)
            count = received(server)
        self.assertEqual((code, err, count), (0, '', 1))
        self.assertEqual(statuses(json.loads(out)), ['sent'])

    def test_bad_json_a_non_list_and_a_missing_file_exit_three(self):
        self.assertEqual(self.run_cli(['send', '-'], stdin='{nope')[0], 3)
        code, out, err = self.run_cli(['send', '-'], stdin=json.dumps({'id': 1}))
        self.assertEqual((code, out), (3, ''))
        self.assertIn('refused', err)
        self.assertEqual(self.run_cli(['send', os.path.join(self.dir.name, 'absent.json')])[0], 3)

    def test_send_without_smtp_settings_exits_three_before_any_item(self):
        env = {'SCOUT_ENV_FILE': os.path.join(self.dir.name, 'no.env')}
        code, out, err = self.run_cli(['send', '-', '--send'], stdin=json.dumps([item(1)]), environ=env)
        self.assertEqual((code, out), (3, ''))
        self.assertIn('SCOUT_ENV_FILE', err)

    def test_a_failed_item_exits_one_and_prints_the_report(self):
        with FakeSmtpServer(credentials=('scout', 'right')) as server:
            env = {
                'SCOUT_SMTP_HOST': '127.0.0.1',
                'SCOUT_SMTP_PORT': str(server.port),
                'SCOUT_SMTP_SECURITY': 'none',
                'SCOUT_SMTP_USER': 'scout',
                'SCOUT_SMTP_PASSWORD': 'wrong-password-abc',
            }
            code, out, err = self.run_cli(['send', '-', '--send'], stdin=json.dumps([item(1), item(2)]), environ=env)
        self.assertEqual(code, 1)
        self.assertEqual(statuses(json.loads(out)), ['failed', 'deferred'])
        self.assertNotIn('wrong-password-abc', out + err)

    def test_a_refused_item_alone_does_not_make_the_exit_nonzero(self):
        code, out, _ = self.run_cli(['send', '-'], stdin=json.dumps([item(1, approved='true')]), environ={})
        self.assertEqual(code, 0)
        self.assertEqual(statuses(json.loads(out)), ['refused'])

    def test_limit_and_suppress_file_are_honoured(self):
        suppress = self.path('suppress.txt', '# bounced\nR1@example.net\n\n  \n')
        batch = json.dumps([item(1), item(2), item(3)])
        code, out, _ = self.run_cli(['send', '-', '--limit', '1', '--suppress-file', suppress], stdin=batch, environ={})
        self.assertEqual(code, 0)
        self.assertEqual(statuses(json.loads(out)), ['refused', 'dry_run', 'deferred'])

    def test_min_gap_seconds_is_passed_to_the_pass(self):
        with mock.patch('scout_mail.__main__.run_send_pass', return_value=[]) as run:
            code, out, _ = self.run_cli(
                ['send', '-', '--min-gap-seconds', '2.5', '--limit', '4'], stdin='[]', environ={}
            )
        self.assertEqual((code, json.loads(out)), (0, []))
        self.assertEqual(run.call_args.kwargs['min_gap_seconds'], 2.5)
        self.assertEqual(run.call_args.kwargs['limit'], 4)
        self.assertIs(run.call_args.kwargs['send'], False)

    def test_a_missing_suppress_file_exits_three(self):
        code, _, err = self.run_cli(['send', '-', '--suppress-file', os.path.join(self.dir.name, 'x')], stdin='[]', environ={})
        self.assertEqual(code, 3)
        self.assertIn('refused', err)

    def test_bad_options_exit_two_with_usage(self):
        for argv in (
            ['send'],
            ['send', '-', '--limit'],
            ['send', '-', '--limit', 'many'],
            ['send', '-', '--limit', '-1'],
            ['send', '-', '--min-gap-seconds', '-3'],
            ['send', '-', '--min-gap-seconds', 'nan'],
            ['send', '-', '--bogus'],
            ['send', 'a.json', 'b.json'],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv, stdin='[]', environ={})
                self.assertEqual((code, out), (2, ''))
                self.assertIn('usage:', err)


if __name__ == '__main__':
    unittest.main()
