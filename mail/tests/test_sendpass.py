import contextlib
import email
import email.policy
import io
import json
import os
import socket
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

from scout_mail import append_sent, build_message, ConfigError, DeliveryError, SmtpConfig, SuppressedRecipient, parse_sent, run_send_pass
from scout_mail.__main__ import main
from scout_mail.quota import (
    earliest_sent_at, format_sent_at, gap_wait, latest_sent_at, parse_sent_at, ramp_day, ramped_quota, remaining,
    sent_in_window, undated,
)

from .fake_imap import FakeImapServer
from .fake_smtp import FakeSmtpServer
from .test_inbound import crlf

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

    def test_initial_wait_seconds_sleeps_exactly_once_before_the_first_delivery(self):
        events = []
        run_send_pass(
            [item(1), item(2), item(3)],
            object(),
            send=True,
            initial_wait_seconds=40,
            deliver_fn=lambda *a, **k: events.append('deliver') or {},
            sleep=lambda seconds: events.append('sleep %s' % seconds),
        )
        self.assertEqual(events, ['sleep 40', 'deliver', 'deliver', 'deliver'])

    def test_initial_wait_comes_before_the_first_delivery_and_adds_to_no_in_pass_gap(self):
        events = []
        run_send_pass(
            [item(1), item(2)],
            object(),
            send=True,
            min_gap_seconds=7,
            initial_wait_seconds=40,
            deliver_fn=lambda *a, **k: events.append('deliver') or {},
            sleep=lambda seconds: events.append('sleep %s' % seconds),
        )
        self.assertEqual(events, ['sleep 40', 'deliver', 'sleep 7', 'deliver'])

    def test_initial_wait_is_not_slept_in_a_dry_run(self):
        sleeps = []
        results = run_send_pass([item(1), item(2)], initial_wait_seconds=40, sleep=sleeps.append)
        self.assertEqual((sleeps, statuses(results)), ([], ['dry_run', 'dry_run']))

    def test_initial_wait_is_not_slept_when_every_item_is_refused_or_deferred(self):
        sleeps = []
        delivered = mock.Mock(return_value={})
        run_send_pass(
            [item(1, approved=False), item(2, approved=False)],
            object(), send=True, initial_wait_seconds=40, deliver_fn=delivered, sleep=sleeps.append,
        )
        results = run_send_pass(
            [item(1), item(2)], object(), send=True, limit=0, initial_wait_seconds=40,
            deliver_fn=delivered, sleep=sleeps.append,
        )
        self.assertEqual((sleeps, delivered.call_count, statuses(results)), ([], 0, ['deferred', 'deferred']))

    def test_a_first_item_refused_as_suppressed_by_deliver_then_sent_ones_wait_once(self):
        events = []

        def deliver_fn(message, config, suppressed=()):
            events.append('deliver')
            if events.count('deliver') == 1:
                raise SuppressedRecipient('suppressed: r1@example.net')
            return {}

        results = run_send_pass(
            [item(1), item(2), item(3)], object(), send=True, min_gap_seconds=5, initial_wait_seconds=40,
            deliver_fn=deliver_fn, sleep=lambda seconds: events.append('sleep %s' % seconds),
        )
        self.assertEqual(statuses(results), ['refused', 'sent', 'sent'])
        self.assertEqual(events, ['sleep 40', 'deliver', 'deliver', 'sleep 5', 'deliver'])

    def test_a_zero_initial_wait_sleeps_nothing(self):
        sleeps = []
        run_send_pass([item(1)], object(), send=True, initial_wait_seconds=0, deliver_fn=lambda *a, **k: {}, sleep=sleeps.append)
        self.assertEqual(sleeps, [])

    def test_a_bad_initial_wait_raises_value_error(self):
        for value in (-1, True, '5', None, float('nan')):
            with self.subTest(value=value), self.assertRaises(ValueError):
                run_send_pass([item(1)], initial_wait_seconds=value)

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


class OnSentTest(unittest.TestCase):
    def run_recording(self, items, **kwargs):
        records = []
        with FakeSmtpServer() as server:
            results = run_send_pass(items, config(server), send=True, on_sent=records.append, **kwargs)
            ids = message_ids(server)
        return results, records, ids

    def test_a_sent_item_gives_a_record_with_the_results_message_id_and_the_thread_defaults_to_id(self):
        results, records, ids = self.run_recording([item(7), item('b')])
        self.assertEqual(
            records,
            [
                {'thread': 7, 'message_id': results[0]['message_id'], 'to': ['r7@example.net']},
                {'thread': 'b', 'message_id': results[1]['message_id'], 'to': ['rb@example.net']},
            ],
        )
        self.assertEqual([r['message_id'] for r in records], ids)

    def test_an_explicit_thread_is_honoured_string_or_integer(self):
        _, records, _ = self.run_recording([item(1, thread='campaign-a'), item(2, thread=42)])
        self.assertEqual([r['thread'] for r in records], ['campaign-a', 42])

    def test_to_lists_every_recipient_and_includes_cc_when_the_message_has_one(self):
        multi = {'id': 2, 'approved': True, 'spec': spec(to=['a@example.net', 'B <b@example.net>'])}
        _, more, _ = self.run_recording([multi])
        self.assertEqual(more[0]['to'], ['a@example.net', 'b@example.net'])
        # build_message has no Cc key today; the record reads the built message's To and Cc.
        real = build_message(spec(to='a@example.net'))
        real['Cc'] = 'c@example.net'
        calls = []
        with mock.patch('scout_mail.sendpass.build_message', return_value=real):
            run_send_pass([item(3)], object(), send=True, deliver_fn=lambda *a, **k: {}, on_sent=calls.append)
        self.assertEqual(calls[0]['to'], ['a@example.net', 'c@example.net'])

    def test_a_bad_thread_refuses_the_item_naming_the_key_not_the_content(self):
        for bad in (True, '', None, 1.5, ['x'], {'a': 1}):
            with self.subTest(thread=repr(bad)):
                calls = []
                results = run_send_pass([item(1, thread=bad)], on_sent=calls.append)
                self.assertEqual(statuses(results), ['refused'])
                self.assertIn('thread', results[0]['detail'])
                self.assertEqual(calls, [])
        (result,) = run_send_pass([item(1, thread=['secret-thread-name'])])
        self.assertNotIn('secret-thread-name', result['detail'])

    def test_a_dry_run_adds_no_record(self):
        calls = []
        run_send_pass([item(1), item(2)], on_sent=calls.append)
        self.assertEqual(calls, [])

    def test_refused_failed_and_deferred_items_add_no_record(self):
        with FakeSmtpServer(credentials=('scout', 'right')) as server:
            cfg = config(server, user='scout', password=PASSWORD)
            calls = []
            results = run_send_pass(
                [item(1, approved='true'), item(2, to='blocked@example.net'), item(3), item(4)],
                cfg,
                send=True,
                suppressed=['blocked@example.net'],
                on_sent=calls.append,
            )
        self.assertEqual(statuses(results), ['refused', 'refused', 'failed', 'deferred'])
        self.assertEqual(calls, [])

    def test_a_deferred_item_over_the_limit_adds_no_record(self):
        results, records, _ = self.run_recording([item(1), item(2), item(3)], limit=1)
        self.assertEqual(statuses(results), ['sent', 'deferred', 'deferred'])
        self.assertEqual([r['thread'] for r in records], [1])

    def test_on_sent_is_called_before_the_gap_sleep_and_the_next_delivery(self):
        events = []

        def deliver_fn(message, cfg, suppressed=()):
            events.append('deliver %s' % message['To'])
            return {}

        run_send_pass(
            [item(1), item(2), item(3)],
            object(),
            send=True,
            min_gap_seconds=5,
            deliver_fn=deliver_fn,
            sleep=lambda seconds: events.append('sleep'),
            on_sent=lambda record: events.append('record %s' % record['thread']),
        )
        self.assertEqual(
            events,
            [
                'deliver r1@example.net', 'record 1', 'sleep',
                'deliver r2@example.net', 'record 2', 'sleep',
                'deliver r3@example.net', 'record 3',
            ],
        )

    def test_the_result_keys_are_unchanged_when_on_sent_is_given(self):
        results, _, _ = self.run_recording([item(1)])
        self.assertEqual(sorted(results[0]), ['detail', 'id', 'message_id', 'status'])

    def test_an_on_sent_error_propagates_and_stops_the_pass(self):
        deliver_fn = mock.Mock(return_value={})

        def boom(record):
            raise OSError('disk full')

        with self.assertRaises(OSError):
            run_send_pass([item(1), item(2)], object(), send=True, deliver_fn=deliver_fn, on_sent=boom)
        self.assertEqual(deliver_fn.call_count, 1)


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

    def test_a_repeated_suppress_file_refuses_the_addresses_of_all_the_files(self):
        first = self.path('first.txt', '# ledger\nR1@example.net\n')
        second = self.path('second.txt', '\n  r3@example.net  \n')
        batch = json.dumps([item(1), item(2), item(3)])
        code, out, _ = self.run_cli(
            ['send', '-', '--suppress-file', first, '--suppress-file', second], stdin=batch, environ={}
        )
        self.assertEqual(code, 0)
        self.assertEqual(statuses(json.loads(out)), ['refused', 'dry_run', 'refused'])

    def test_a_missing_second_suppress_file_exits_three_naming_it_and_sends_nothing(self):
        first = self.path('first.txt', 'r1@example.net\n')
        missing = os.path.join(self.dir.name, 'absent-second.txt')

        def no_network(*args, **kwargs):
            raise AssertionError('opened a socket')

        with mock.patch.object(socket, 'socket', side_effect=no_network), mock.patch.object(
            socket, 'create_connection', side_effect=no_network
        ):
            code, out, err = self.run_cli(
                ['send', '-', '--suppress-file', first, '--suppress-file', missing, '--send'],
                stdin=json.dumps([item(1), item(2)]),
                environ={},
            )
        self.assertEqual((code, out), (3, ''))
        self.assertIn(missing, err)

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

    def env_for(self, server):
        return {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}

    def read_json(self, path):
        with open(path, encoding='utf-8') as handle:
            return json.load(handle)

    def test_sent_out_records_each_real_send_in_a_file_parse_sent_accepts(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        batch = json.dumps([item(1, thread='t-one'), item(2)])
        with FakeSmtpServer() as server:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--sent-out', out_path], stdin=batch, environ=self.env_for(server)
            )
            ids = message_ids(server)
        self.assertEqual((code, err), (0, ''))
        results = json.loads(out)
        records = self.read_json(out_path)
        self.assertEqual([r['message_id'] for r in records], [r['message_id'] for r in results])
        self.assertEqual([r['message_id'] for r in records], ids)
        self.assertEqual([r['thread'] for r in records], ['t-one', 2])
        self.assertEqual([r.thread for r in parse_sent(records)], ['t-one', 2])
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['sent.json'])

    def test_two_passes_accumulate_and_a_repeated_message_id_is_not_duplicated(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        with FakeSmtpServer() as server:
            env = self.env_for(server)
            self.run_cli(['send', '-', '--send', '--sent-out', out_path], stdin=json.dumps([item(1)]), environ=env)
            self.run_cli(['send', '-', '--send', '--sent-out', out_path], stdin=json.dumps([item(2)]), environ=env)
        records = self.read_json(out_path)
        self.assertEqual([r['thread'] for r in records], [1, 2])
        # The same message_id again (a retried record) is skipped, not appended.
        from scout_mail.__main__ import _sent_recorder

        record = _sent_recorder(out_path, list(records), io.StringIO())
        record(dict(records[0]))
        self.assertEqual(self.read_json(out_path), records)

    def test_a_dry_run_accepts_the_option_and_writes_nothing(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        code, _, err = self.run_cli(['send', '-', '--sent-out', out_path], stdin=json.dumps([item(1)]), environ={})
        self.assertEqual((code, err), (0, ''))
        self.assertFalse(os.path.exists(out_path))
        existing = self.path('existing.json', 'not json at all')
        code, _, _ = self.run_cli(['send', '-', '--sent-out', existing], stdin=json.dumps([item(1)]), environ={})
        self.assertEqual(code, 0)
        with open(existing, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), 'not json at all')

    def test_a_malformed_existing_file_exits_three_and_the_server_sees_nothing(self):
        for text in ('{nope', '{"thread": 1}', json.dumps([{'thread': 'a'}])):
            with self.subTest(text=text):
                path = self.path('bad.json', text)
                with FakeSmtpServer() as server:
                    code, out, err = self.run_cli(
                        ['send', '-', '--send', '--sent-out', path], stdin=json.dumps([item(1)]), environ=self.env_for(server)
                    )
                    count, sessions = received(server), len(server.sessions)
                self.assertEqual((code, out, count, sessions), (3, '', 0, 0))
                self.assertIn('--sent-out', err)
                with open(path, encoding='utf-8') as handle:
                    self.assertEqual(handle.read(), text)

    def test_an_unwritable_path_exits_three_before_any_send(self):
        path = os.path.join(self.dir.name, 'no-such-dir', 'sent.json')
        with FakeSmtpServer() as server:
            code, out, _ = self.run_cli(
                ['send', '-', '--send', '--sent-out', path], stdin=json.dumps([item(1)]), environ=self.env_for(server)
            )
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (3, '', 0))

    def test_the_file_is_updated_after_each_send_so_a_later_failure_loses_nothing(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        snapshots = []

        def deliver_fn(message, cfg, suppressed=()):
            snapshots.append(self.read_json(out_path))
            if len(snapshots) == 3:
                raise DeliveryError('server went away')
            return {}

        real_pass = run_send_pass
        with mock.patch(
            'scout_mail.__main__.run_send_pass', lambda *a, **k: real_pass(*a, deliver_fn=deliver_fn, **k)
        ):
            code, out, _ = self.run_cli(
                ['send', '-', '--send', '--sent-out', out_path],
                stdin=json.dumps([item(1), item(2), item(3)]),
                environ={'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_SECURITY': 'none'},
            )
        self.assertEqual(code, 1)
        self.assertEqual(statuses(json.loads(out)), ['sent', 'sent', 'failed'])
        self.assertEqual([len(s) for s in snapshots], [0, 1, 2])
        self.assertEqual([r['thread'] for r in self.read_json(out_path)], [1, 2])

    def test_a_failed_rewrite_prints_the_unsaved_record_and_exits_three(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        real = os.replace
        calls = []

        def flaky(src, dst):
            calls.append(src)
            if len(calls) > 1:
                raise OSError('disk full')
            return real(src, dst)

        with FakeSmtpServer() as server, mock.patch('scout_mail.__main__.os.replace', flaky):
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--sent-out', out_path], stdin=json.dumps([item(1)]), environ=self.env_for(server)
            )
        self.assertEqual((code, out), (3, ''))
        self.assertIn('NOT recorded', err)
        self.assertIn('"thread": 1', err)
        self.assertEqual(self.read_json(out_path), [])
        self.assertEqual(sorted(os.listdir(self.dir.name)), ['sent.json'])

    def test_sent_out_needs_a_value(self):
        code, out, err = self.run_cli(['send', '-', '--sent-out'], stdin='[]', environ={})
        self.assertEqual((code, out), (2, ''))
        self.assertIn('usage:', err)

    def test_round_trip_a_reply_to_a_sent_out_message_is_matched_by_sync(self):
        out_path = os.path.join(self.dir.name, 'sent.json')
        with FakeSmtpServer() as server:
            self.run_cli(
                ['send', '-', '--send', '--sent-out', out_path],
                stdin=json.dumps([item(1, thread='lead-9'), item(2)]),
                environ=self.env_for(server),
            )
        records = self.read_json(out_path)
        parse_sent(records)
        reply = crlf(
            'From: R1 <r1@example.net>\nTo: scout@example.org\nSubject: Re: Hello\n'
            'Message-ID: <reply-1@example.net>\nIn-Reply-To: %s\n\nYes please.\n' % records[0]['message_id']
        )
        empty_env = self.path('empty.env', '')
        env = {
            'SCOUT_ENV_FILE': empty_env,
            'SCOUT_IMAP_HOST': '127.0.0.1',
            'SCOUT_IMAP_SECURITY': 'none',
            'SCOUT_IMAP_USER': 'scout',
            'SCOUT_IMAP_PASSWORD': 'secret',
        }
        with FakeImapServer(messages={1: reply}) as imap:
            env['SCOUT_IMAP_PORT'] = str(imap.port)
            code, out, err = self.run_cli(['sync', '--sent', out_path, '--after-uid', '0'], environ=env)
        self.assertEqual((code, err), (0, ''))
        (message,) = json.loads(out)['messages']
        self.assertEqual((message['kind'], message['thread'], message['how']), ('reply', 'lead-9', 'in_reply_to'))


TEMPLATE = {
    'from': 'Scout <scout@example.org>',
    'subject': 'About {{topic}}',
    'body_text': 'Hi {{first_name}}, a question on {{topic}}.',
    'body_html': '<p>Hi {{first_name}}</p>',
}


def titem(item_id, to='ann@example.test', fields=None, template=None, **extra):
    value = {
        'id': item_id,
        'approved': True,
        'template': dict(TEMPLATE if template is None else template),
        'fields': {'first_name': 'Ann', 'topic': 'queues'} if fields is None else fields,
    }
    if to is not None:
        value['to'] = to
    value.update(extra)
    return value


def delivered(server):
    """Every message the server took, parsed, in arrival order."""
    return [
        email.message_from_bytes(raw, policy=email.policy.default)
        for session in server.sessions
        for raw in session['messages']
    ]


class TemplateItemTest(unittest.TestCase):
    def test_two_items_from_one_template_give_distinct_bodies_and_recipients(self):
        items = [
            titem(1, to='ann@example.test', fields={'first_name': 'Ann', 'topic': 'queues'}),
            titem(2, to=['bo@example.invalid'], fields={'first_name': 'Bo', 'topic': 'tåg'}),
        ]
        results = run_send_pass(items)
        self.assertEqual(statuses(results), ['dry_run', 'dry_run'])
        self.assertNotEqual(results[0]['message_id'], results[1]['message_id'])

    def test_a_real_send_delivers_each_filled_text_to_its_own_recipient(self):
        items = [
            titem(1, to='ann@example.test', fields={'first_name': 'Ann', 'topic': 'queues'}),
            titem(2, to=['bo@example.invalid'], fields={'first_name': 'Bo<', 'topic': 'tåg'}),
        ]
        with FakeSmtpServer() as server:
            results = run_send_pass(items, config(server), send=True)
            rcpt = [s['rcpt'] for s in server.sessions]
            messages = delivered(server)
        self.assertEqual(statuses(results), ['sent', 'sent'])
        self.assertEqual(sum(len(r) for r in rcpt), 2)
        self.assertEqual([m['To'] for m in messages], ['ann@example.test', 'bo@example.invalid'])
        self.assertEqual([m['Subject'] for m in messages], ['About queues', 'About tåg'])
        self.assertIn('Hi Ann, a question on queues.', messages[0].get_body(('plain',)).get_content())
        self.assertIn('Hi Bo<, a question on tåg.', messages[1].get_body(('plain',)).get_content())
        self.assertEqual(messages[1].get_body(('html',)).get_content().strip(), '<p>Hi Bo&lt;</p>')

    def test_an_item_with_a_missing_field_is_refused_and_a_sibling_still_sends(self):
        items = [titem(1, fields={'first_name': 'Ann'}), titem(2)]
        with FakeSmtpServer() as server:
            results = run_send_pass(items, config(server), send=True)
            count = received(server)
        self.assertEqual(statuses(results), ['refused', 'sent'])
        self.assertEqual(count, 1)
        self.assertEqual(results[0]['detail'], 'template refused: missing field(s): topic')

    def test_a_dry_run_reports_the_missing_field_item_as_refused(self):
        results = run_send_pass([titem(1, fields={}), titem(2)])
        self.assertEqual(statuses(results), ['refused', 'dry_run'])
        self.assertIn('topic, first_name', results[0]['detail'])

    def test_a_refusal_names_field_names_and_tokens_never_values_or_content(self):
        secret = 'SECRET-VALUE-42'
        bad_template = dict(TEMPLATE, body_text='Hi {{Name}} on {{topic}}')
        results = run_send_pass(
            [
                titem(1, fields={'first_name': secret}),
                titem(2, fields={'first_name': secret, 'topic': secret}, template=bad_template),
                titem(3, fields={'first_name': 5}),
                titem(4, fields={'first_name': secret, 'topic': 'x\nBcc: evil@example.test'}),
            ]
        )
        self.assertEqual(statuses(results), ['refused'] * 4)
        self.assertIn('{{Name}}', results[1]['detail'])
        for result in results:
            self.assertNotIn(secret, result['detail'])
            self.assertNotIn('Bcc: evil', result['detail'])

    def test_a_spec_and_a_template_together_or_neither_are_refused(self):
        both = titem(1, spec=spec())
        neither = {'id': 2, 'approved': True}
        results = run_send_pass([both, neither, titem(3)])
        self.assertEqual(statuses(results), ['refused', 'refused', 'dry_run'])
        self.assertEqual(results[0]['detail'], 'give a spec or a template, not both')
        self.assertEqual(results[1]['detail'], 'the item needs a spec or a template')

    def test_an_item_to_and_a_template_to_together_are_refused_as_ambiguous(self):
        both = titem(1, template=dict(TEMPLATE, to='x@example.test'))
        (result,) = run_send_pass([both])
        self.assertEqual(result['status'], 'refused')
        self.assertIn('ambiguous', result['detail'])

    def test_a_template_with_its_own_to_and_no_item_to_is_built_as_written(self):
        item_ = titem(1, to=None, template=dict(TEMPLATE, to='own@example.test'))
        (result,) = run_send_pass([item_])
        self.assertEqual(result['status'], 'dry_run')

    def test_no_recipient_anywhere_is_refused_by_build_message(self):
        (result,) = run_send_pass([titem(1, to=None)])
        self.assertEqual(result['status'], 'refused')
        self.assertTrue(result['detail'].startswith('message refused:'))

    def test_a_placeholder_in_from_is_refused_as_malformed(self):
        (result,) = run_send_pass([titem(1, template=dict(TEMPLATE, **{'from': '{{x}}@example.org'}), fields={'x': 'a', 'first_name': 'A', 'topic': 'b'})])
        self.assertEqual(result['status'], 'refused')
        self.assertIn('malformed', result['detail'])

    def test_a_placeholder_in_the_item_to_is_refused_as_malformed(self):
        (result,) = run_send_pass([titem(1, to='{{first_name}}@example.test')])
        self.assertEqual(result['status'], 'refused')
        self.assertIn('malformed', result['detail'])

    def test_bad_fields_shapes_are_refused(self):
        for fields in (None, [], 'x', {'Bad': 'v', 'first_name': 'A', 'topic': 'b'}, {'first_name': 1, 'topic': 'b'}):
            with self.subTest(fields=fields):
                (result,) = run_send_pass([dict(titem(1), fields=fields)])
                self.assertEqual(result['status'], 'refused')

    def test_fields_default_to_an_empty_object(self):
        plain = dict(TEMPLATE, subject='Hello', body_text='No placeholders.', body_html='<p>None</p>')
        no_fields = titem(1, template=plain)
        del no_fields['fields']
        (result,) = run_send_pass([no_fields])
        self.assertEqual(result['status'], 'dry_run')

    def test_approved_must_still_be_the_literal_true_for_a_template_item(self):
        with FakeSmtpServer() as server:
            (result,) = run_send_pass([titem(1, approved='true')], config(server), send=True)
            self.assertEqual(server.sessions, [])
        self.assertEqual(result['status'], 'refused')

    def test_a_suppressed_recipient_of_a_template_item_is_refused(self):
        (result,) = run_send_pass([titem(1, to='ann@example.test')], suppressed={'ann@example.test'})
        self.assertEqual(result['status'], 'refused')

    def test_a_spec_item_result_list_is_unchanged(self):
        results = run_send_pass([item(1), item('b', to='b@example.net')])
        self.assertEqual([sorted(r) for r in results], [['detail', 'id', 'message_id', 'status']] * 2)
        self.assertEqual([(r['id'], r['status'], r['detail']) for r in results],
                         [(1, 'dry_run', 'built, not sent'), ('b', 'dry_run', 'built, not sent')])

    def test_on_sent_records_a_template_items_thread_and_message_id(self):
        records = []
        with FakeSmtpServer() as server:
            results = run_send_pass(
                [titem('t1', thread='lead-5'), titem('t2', to='bo@example.invalid')],
                config(server),
                send=True,
                on_sent=records.append,
            )
        self.assertEqual(
            records,
            [
                {'thread': 'lead-5', 'message_id': results[0]['message_id'], 'to': ['ann@example.test']},
                {'thread': 't2', 'message_id': results[1]['message_id'], 'to': ['bo@example.invalid']},
            ],
        )


class TemplateCliTest(unittest.TestCase):
    EXAMPLE = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'examples', 'template-batch.json')

    def run_cli(self, argv, stdin=''):
        out, err = io.StringIO(), io.StringIO()
        code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def test_the_example_batch_is_a_clean_dry_run(self):
        code, out, err = self.run_cli(['send', self.EXAMPLE])
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(statuses(json.loads(out)), ['dry_run', 'dry_run'])

    def test_a_dry_run_refusal_prints_no_field_values(self):
        with open(self.EXAMPLE, encoding='utf-8') as handle:
            batch = json.load(handle)
        batch[0]['fields'] = {'first_name': 'PRIVATE-NAME-77'}
        code, out, err = self.run_cli(['send', '-'], stdin=json.dumps(batch))
        self.assertEqual((code, err), (0, ''))
        results = json.loads(out)
        self.assertEqual(statuses(results), ['refused', 'dry_run'])
        self.assertEqual(results[0]['detail'], 'template refused: missing field(s): topic')
        self.assertNotIn('PRIVATE-NAME-77', out)

    def test_sent_out_records_a_template_items_thread_and_message_id(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = os.path.join(directory, 'sent.json')
            with open(self.EXAMPLE, encoding='utf-8') as handle:
                batch = json.load(handle)
            batch[0]['thread'] = 'lead-ann'
            with FakeSmtpServer() as server:
                env = {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}
                with mock.patch.dict(os.environ, env):
                    code, out, err = self.run_cli(['send', '-', '--send', '--sent-out', out_path], stdin=json.dumps(batch))
                ids = message_ids(server)
            with open(out_path, encoding='utf-8') as handle:
                records = json.load(handle)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual([r['thread'] for r in records], ['lead-ann', 't1-bo'])
        self.assertEqual([r['message_id'] for r in records], ids)
        self.assertEqual(records[1]['to'], ['bo@example.invalid'])


if __name__ == '__main__':
    unittest.main()


class OnDeliveredTest(unittest.TestCase):
    def test_on_delivered_runs_after_on_sent_before_the_gap_sleep_with_the_delivered_message(self):
        events, seen = [], []

        def deliver_fn(message, cfg, suppressed=()):
            events.append('deliver')
            return {}

        results = run_send_pass(
            [item(1), item(2)],
            object(),
            send=True,
            min_gap_seconds=5,
            deliver_fn=deliver_fn,
            sleep=lambda seconds: events.append('sleep'),
            on_sent=lambda record: events.append('sent-record'),
            on_delivered=lambda message: (events.append('copy'), seen.append(message['Message-ID'])),
        )
        self.assertEqual(events, ['deliver', 'sent-record', 'copy', 'sleep', 'deliver', 'sent-record', 'copy'])
        self.assertEqual(seen, [r['message_id'] for r in results])
        self.assertEqual([r['sent_copy'] for r in results], ['filed', 'filed'])

    def test_a_raising_on_delivered_keeps_the_item_sent_and_the_pass_going(self):
        def boom(message):
            raise OSError('no such folder')

        results = run_send_pass(
            [item(1), item(2)], object(), send=True, deliver_fn=lambda *a, **k: {}, on_delivered=boom
        )
        self.assertEqual(statuses(results), ['sent', 'sent'])
        self.assertEqual([r['sent_copy'] for r in results], ['failed: no such folder'] * 2)

    def test_on_delivered_is_not_called_for_dry_run_refused_failed_or_deferred_items(self):
        calls = []
        run_send_pass([item(1)], on_delivered=calls.append)
        with FakeSmtpServer(credentials=('scout', 'right')) as server:
            cfg = config(server, user='scout', password=PASSWORD)
            results = run_send_pass(
                [item(1, approved='true'), item(2), item(3)], cfg, send=True, on_delivered=calls.append
            )
        self.assertEqual(statuses(results), ['refused', 'failed', 'deferred'])
        self.assertEqual(calls, [])
        self.assertTrue(all('sent_copy' not in r for r in results))

    def test_without_on_delivered_the_result_shape_is_exactly_the_old_one(self):
        results = run_send_pass([item(1)], object(), send=True, deliver_fn=lambda *a, **k: {})
        self.assertEqual(sorted(results[0]), ['detail', 'id', 'message_id', 'status'])


class AppendSentCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.env_file = os.path.join(self.dir.name, 'empty.env')
        open(self.env_file, 'w').close()

    def run_cli(self, argv, stdin, environ):
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, environ, clear=True):
            code = main(argv, stdin=io.StringIO(stdin), stdout=out, stderr=err)
        return code, out.getvalue(), err.getvalue()

    def env(self, smtp, imap=None, **extra):
        env = {
            'SCOUT_ENV_FILE': self.env_file,
            'SCOUT_SMTP_HOST': '127.0.0.1',
            'SCOUT_SMTP_PORT': str(smtp.port),
            'SCOUT_SMTP_SECURITY': 'none',
        }
        if imap is not None:
            env.update(
                SCOUT_IMAP_HOST='127.0.0.1',
                SCOUT_IMAP_PORT=str(imap.port),
                SCOUT_IMAP_SECURITY='none',
                SCOUT_IMAP_USER='scout',
                SCOUT_IMAP_PASSWORD='secret',
            )
        env.update(extra)
        return env

    def smtp_bodies(self, server):
        return [raw for session in server.sessions for raw in session['messages']]

    def test_a_real_send_files_one_seen_copy_per_message_in_order_identical_to_the_smtp_bytes(self):
        with FakeSmtpServer() as smtp, FakeImapServer() as imap:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--append-sent'], json.dumps([item(1), item(2)]), self.env(smtp, imap)
            )
            sent_bytes = self.smtp_bodies(smtp)
            appended = imap.appended
        self.assertEqual((code, err), (0, ''))
        results = json.loads(out)
        self.assertEqual(statuses(results), ['sent', 'sent'])
        self.assertEqual([r['sent_copy'] for r in results], ['filed', 'filed'])
        self.assertEqual(list(appended), ['Sent'])
        self.assertEqual([flags for flags, _ in appended['Sent']], [['\\Seen'], ['\\Seen']])
        self.assertEqual([raw for _, raw in appended['Sent']], sent_bytes)
        self.assertEqual(len(sent_bytes), 2)

    def test_a_dry_run_with_the_flag_opens_no_session_reads_no_imap_settings_and_appends_nothing(self):
        with FakeSmtpServer() as smtp, FakeImapServer() as imap:
            code, out, err = self.run_cli(
                ['send', '-', '--append-sent'],
                json.dumps([item(1)]),
                {'SCOUT_ENV_FILE': self.env_file},
            )
            sessions = (smtp.sessions, imap.sessions, imap.appended)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(statuses(json.loads(out)), ['dry_run'])
        self.assertNotIn('sent_copy', json.loads(out)[0])
        self.assertEqual(sessions, ([], [], {}))

    def test_a_missing_sent_folder_leaves_the_item_sent_goes_on_and_exits_four(self):
        with FakeSmtpServer() as smtp, FakeImapServer(folders=()) as imap:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--append-sent'], json.dumps([item(1), item(2)]), self.env(smtp, imap)
            )
            count = received(smtp)
        self.assertEqual(code, 4)
        results = json.loads(out)
        self.assertEqual(statuses(results), ['sent', 'sent'])
        self.assertTrue(all(r['sent_copy'].startswith('failed') for r in results))
        self.assertEqual(count, 2)
        self.assertEqual(err.count('WAS sent'), 2)
        self.assertIn('do not send it again', err)

    def test_a_failed_smtp_item_exits_one_and_its_copy_is_not_attempted(self):
        with FakeSmtpServer(credentials=('scout', 'right')) as smtp, FakeImapServer() as imap:
            env = self.env(smtp, imap, SCOUT_SMTP_USER='scout', SCOUT_SMTP_PASSWORD='wrong-smtp-pw')
            code, out, err = self.run_cli(['send', '-', '--send', '--append-sent'], json.dumps([item(1)]), env)
            sessions, appended = imap.sessions, imap.appended
        self.assertEqual(code, 1)
        self.assertEqual(statuses(json.loads(out)), ['failed'])
        self.assertNotIn('sent_copy', json.loads(out)[0])
        self.assertEqual((sessions, appended), ([], {}))

    def test_a_failed_item_and_a_failed_copy_together_exit_one(self):
        # the first item is delivered (its copy fails: no Sent folder), the second item then fails
        with mock.patch('scout_mail.__main__.run_send_pass') as run:
            run.return_value = [
                {'id': 1, 'status': 'sent', 'message_id': '<a@x>', 'detail': '', 'sent_copy': 'failed: no folder'},
                {'id': 2, 'status': 'failed', 'message_id': '<b@x>', 'detail': 'boom'},
            ]
            with FakeSmtpServer() as smtp, FakeImapServer() as imap:
                code, _, err = self.run_cli(
                    ['send', '-', '--send', '--append-sent'], json.dumps([item(1)]), self.env(smtp, imap)
                )
        self.assertEqual(code, 1)
        self.assertIn('WAS sent', err)

    def test_the_same_sent_and_inbound_mailbox_exits_three_before_anything_is_sent(self):
        for sent_mailbox in ('INBOX', 'inbox'):
            with self.subTest(sent_mailbox=sent_mailbox), FakeSmtpServer() as smtp, FakeImapServer() as imap:
                env = self.env(smtp, imap, SCOUT_IMAP_SENT_MAILBOX=sent_mailbox, SCOUT_IMAP_MAILBOX='INBOX')
                code, out, err = self.run_cli(['send', '-', '--send', '--append-sent'], json.dumps([item(1)]), env)
                seen = (smtp.sessions, imap.sessions)
            self.assertEqual((code, out, seen), (3, '', ([], [])))
            self.assertIn('refused', err)

    def test_missing_imap_settings_exit_three_before_anything_is_sent(self):
        with FakeSmtpServer() as smtp:
            code, out, err = self.run_cli(
                ['send', '-', '--send', '--append-sent'], json.dumps([item(1)]), self.env(smtp)
            )
            sessions = smtp.sessions
        self.assertEqual((code, out, sessions), (3, '', []))
        self.assertIn('SCOUT_IMAP_HOST', err)

    def test_without_the_flag_there_is_no_sent_copy_key_and_no_imap_session(self):
        with FakeSmtpServer() as smtp, FakeImapServer() as imap:
            code, out, err = self.run_cli(['send', '-', '--send'], json.dumps([item(1)]), self.env(smtp, imap))
            sessions, appended = imap.sessions, imap.appended
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(sorted(json.loads(out)[0]), ['detail', 'id', 'message_id', 'status'])
        self.assertEqual((sessions, appended), ([], {}))

    def test_the_imap_password_never_appears_in_stdout_or_stderr_on_a_failed_login(self):
        wrong = 'wrong-imap-pw-Zq7!"\\'
        with FakeSmtpServer() as smtp, FakeImapServer(echo_password='line') as imap:
            env = self.env(smtp, imap, SCOUT_IMAP_PASSWORD=wrong)
            code, out, err = self.run_cli(['send', '-', '--send', '--append-sent'], json.dumps([item(1)]), env)
            count = received(smtp)
        self.assertEqual((code, count), (4, 1))
        self.assertIn('failed', json.loads(out)[0]['sent_copy'])
        self.assertNotIn('wrong-imap-pw-Zq7', out + err)
        self.assertNotIn(wrong, out + err)

    def test_sent_out_and_append_sent_together_write_both_and_the_record_exists_before_the_copy(self):
        sent_out = os.path.join(self.dir.name, 'sent.json')
        snapshots = []
        real_append = append_sent

        def watching_append(imap_config, raw, *args, **kwargs):
            with open(sent_out, encoding='utf-8') as handle:
                snapshots.append(json.load(handle))
            return real_append(imap_config, raw, *args, **kwargs)

        with FakeSmtpServer() as smtp, FakeImapServer() as imap, mock.patch(
            'scout_mail.__main__.append_sent', watching_append
        ):
            code, out, _ = self.run_cli(
                ['send', '-', '--send', '--append-sent', '--sent-out', sent_out],
                json.dumps([item(1)]),
                self.env(smtp, imap),
            )
            appended = imap.appended
        self.assertEqual(code, 0)
        self.assertEqual(len(appended['Sent']), 1)
        with open(sent_out, encoding='utf-8') as handle:
            record = json.load(handle)
        self.assertEqual([r['message_id'] for r in record], [json.loads(out)[0]['message_id']])
        # the record was already on disk when the append started
        self.assertEqual(snapshots, [record])

    def test_the_sent_out_record_is_present_even_when_the_copy_fails(self):
        sent_out = os.path.join(self.dir.name, 'sent.json')
        with FakeSmtpServer() as smtp, FakeImapServer(folders=()) as imap:
            code, out, _ = self.run_cli(
                ['send', '-', '--send', '--append-sent', '--sent-out', sent_out],
                json.dumps([item(1)]),
                self.env(smtp, imap),
            )
        self.assertEqual(code, 4)
        with open(sent_out, encoding='utf-8') as handle:
            self.assertEqual([r['message_id'] for r in json.load(handle)], [json.loads(out)[0]['message_id']])


NOW = datetime(2026, 12, 13, 12, 0, 0, tzinfo=timezone.utc)


def stamp(seconds_ago):
    return format_sent_at(NOW - timedelta(seconds=seconds_ago))


def old_entry(n, seconds_ago=None):
    value = {'thread': 't%d' % n, 'message_id': '<old-%d@example.org>' % n, 'to': ['x%d@example.net' % n]}
    if seconds_ago is not None:
        value['sent_at'] = stamp(seconds_ago)
    return value


class SentAtTest(unittest.TestCase):
    def test_sent_out_records_carry_a_utc_sent_at_from_the_injected_clock_and_sync_still_reads_them(self):
        with tempfile.TemporaryDirectory() as directory:
            out_path = os.path.join(directory, 'sent.json')
            ticks = iter([NOW, NOW + timedelta(seconds=7)])
            with FakeSmtpServer() as server:
                env = {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}
                with mock.patch.dict(os.environ, env, clear=True):
                    code = main(
                        ['send', '-', '--send', '--sent-out', out_path],
                        stdin=io.StringIO(json.dumps([item(1), item(2)])),
                        stdout=io.StringIO(),
                        stderr=io.StringIO(),
                        clock=lambda: next(ticks),
                    )
            self.assertEqual(code, 0)
            with open(out_path, encoding='utf-8') as handle:
                records = json.load(handle)
            self.assertEqual([r['sent_at'] for r in records], ['2026-12-13T12:00:00Z', '2026-12-13T12:00:07Z'])
            self.assertEqual([r.thread for r in parse_sent(records)], [1, 2])
            # `sync --sent` and the --sent-out validation keep accepting a file that carries sent_at.
            from scout_mail.__main__ import _open_sent_out

            self.assertEqual(_open_sent_out(out_path), records)
            sync_env = {
                'SCOUT_ENV_FILE': os.path.join(directory, 'empty.env'),
                'SCOUT_IMAP_HOST': '127.0.0.1',
                'SCOUT_IMAP_SECURITY': 'none',
                'SCOUT_IMAP_USER': 'scout',
                'SCOUT_IMAP_PASSWORD': 'secret',
            }
            open(sync_env['SCOUT_ENV_FILE'], 'w').close()
            with FakeImapServer(messages={}) as imap, mock.patch.dict(os.environ, dict(sync_env, SCOUT_IMAP_PORT=str(imap.port)), clear=True):
                out, err = io.StringIO(), io.StringIO()
                code = main(['sync', '--sent', out_path, '--after-uid', '0'], stdin=io.StringIO(''), stdout=out, stderr=err)
            self.assertEqual((code, err.getvalue()), (0, ''))


class QuotaCliTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.sent_out = os.path.join(self.dir.name, 'sent.json')
        self.now = NOW
        self.sleeps = []

    def write_sent(self, entries):
        with open(self.sent_out, 'w', encoding='utf-8') as handle:
            json.dump(entries, handle)

    def read_sent(self):
        with open(self.sent_out, encoding='utf-8') as handle:
            return json.load(handle)

    def run_cli(self, argv, items, server=None):
        env = {}
        if server is not None:
            env = {'SCOUT_SMTP_HOST': '127.0.0.1', 'SCOUT_SMTP_PORT': str(server.port), 'SCOUT_SMTP_SECURITY': 'none'}
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True):
            code = main(
                argv, stdin=io.StringIO(json.dumps(items)), stdout=out, stderr=err,
                clock=lambda: self.now, sleep=self.sleeps.append,
            )
        return code, out.getvalue(), err.getvalue()

    def send(self, server, items, *flags):
        return self.run_cli(['send', '-', '--send', '--sent-out', self.sent_out] + list(flags), items, server)

    def test_two_consecutive_passes_with_a_quota_of_three_send_three_then_none(self):
        items = [item(n) for n in range(1, 6)]
        with FakeSmtpServer() as server:
            code, out, err = self.send(server, items, '--limit', '20', '--quota', '3')
            first = json.loads(out)
            self.assertEqual((code, err, received(server)), (0, '', 3))
            self.now = NOW + timedelta(hours=1)
            code, out, err = self.send(server, items, '--limit', '20', '--quota', '3')
            second = json.loads(out)
            self.assertEqual((code, err, received(server)), (0, '', 3))
        self.assertEqual(statuses(first), ['sent'] * 3 + ['deferred'] * 2)
        self.assertEqual(statuses(second), ['deferred'] * 5)
        self.assertEqual(len(self.read_sent()), 3)
        for result in first[3:]:
            self.assertIn('quota of 3', result['detail'])
            self.assertIn('0 already sent', result['detail'])
            self.assertNotIn('per-pass limit', result['detail'])
        self.assertIn('3 already sent', second[0]['detail'])
        self.assertIn('86400 seconds', second[0]['detail'])

    def test_an_entry_just_older_than_the_window_stops_counting_at_the_boundary(self):
        window = 3600
        for age, expected in ((window - 1, 0), (window, 1), (window + 1, 1)):
            with self.subTest(age=age):
                self.write_sent([old_entry(1, age)])
                with FakeSmtpServer() as server:
                    code, out, _ = self.send(server, [item(1)], '--quota', '1', '--quota-window-seconds', str(window))
                    count = received(server)
                self.assertEqual((code, count), (0, expected))
                self.assertEqual(statuses(json.loads(out)), ['sent' if expected else 'deferred'])

    def test_a_per_pass_limit_below_the_quota_balance_still_binds_and_keeps_its_wording(self):
        with FakeSmtpServer() as server:
            code, out, err = self.send(server, [item(1), item(2), item(3)], '--limit', '1', '--quota', '5')
            count = received(server)
        self.assertEqual((code, err, count), (0, '', 1))
        results = json.loads(out)
        self.assertEqual(statuses(results), ['sent', 'deferred', 'deferred'])
        self.assertEqual(results[1]['detail'], 'over the per-pass limit of 1')

    def test_the_quota_balance_binds_when_it_is_below_the_per_pass_limit(self):
        self.write_sent([old_entry(1, 60), old_entry(2, 120)])
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(1), item(2), item(3)], '--limit', '3', '--quota', '3')
            count = received(server)
        self.assertEqual((code, count), (0, 1))
        self.assertEqual(statuses(json.loads(out)), ['sent', 'deferred', 'deferred'])
        self.assertIn('2 already sent', json.loads(out)[1]['detail'])

    def test_a_dry_run_with_the_quota_used_up_reports_deferred_and_writes_nothing(self):
        self.write_sent([old_entry(1, 10), old_entry(2, 20)])
        with open(self.sent_out, encoding='utf-8') as handle:
            before = handle.read()
        with mock.patch.object(socket, 'socket', side_effect=_no_network):
            code, out, err = self.run_cli(
                ['send', '-', '--sent-out', self.sent_out, '--quota', '2'], [item(1), item(2)]
            )
        self.assertEqual((code, err), (0, ''))
        results = json.loads(out)
        self.assertEqual(statuses(results), ['deferred', 'deferred'])
        self.assertIn('quota of 2', results[0]['detail'])
        with open(self.sent_out, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), before)

    def test_a_dry_run_with_room_predicts_the_real_pass_and_does_not_create_the_file(self):
        code, out, _ = self.run_cli(['send', '-', '--sent-out', self.sent_out, '--quota', '1'], [item(1), item(2)])
        self.assertEqual((code, statuses(json.loads(out))), (0, ['dry_run', 'deferred']))
        self.assertFalse(os.path.exists(self.sent_out))

    def test_quota_without_sent_out_is_a_usage_error(self):
        for argv in (['send', '-', '--quota', '3'], ['send', '-', '--send', '--quota', '3']):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv, [item(1)])
                self.assertEqual((code, out), (2, ''))
                self.assertIn('--quota needs --sent-out', err)
                self.assertIn('usage:', err)

    def test_bad_quota_values_are_usage_errors(self):
        for flags in (
            ['--quota', '-1'], ['--quota', '2.5'], ['--quota', 'x'], ['--quota', ''], ['--quota'],
            ['--quota', '1', '--quota-window-seconds', '0'], ['--quota', '1', '--quota-window-seconds', '-5'],
            ['--quota', '1', '--quota-window-seconds', 'nan'], ['--quota', '1', '--quota-window-seconds', 'inf'],
            ['--quota', '1', '--quota-window-seconds', 'x'], ['--quota-window-seconds', '60'],
        ):
            with self.subTest(flags=flags):
                code, out, err = self.run_cli(['send', '-', '--sent-out', self.sent_out] + flags, [item(1)])
                self.assertEqual((code, out), (2, ''))
                self.assertIn('usage:', err)

    def test_a_quota_of_zero_sends_nothing(self):
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(1)], '--quota', '0')
            count = received(server)
        self.assertEqual((code, count, statuses(json.loads(out))), (0, 0, ['deferred']))

    def test_a_legacy_entry_without_sent_at_exits_three_and_nothing_is_sent(self):
        legacy = [old_entry(1, 30), old_entry(2), old_entry(3)]
        legacy[2]['sent_at'] = 'yesterday'
        self.write_sent(legacy)
        for send in (True, False):
            with self.subTest(send=send), FakeSmtpServer() as server:
                if send:
                    code, out, err = self.send(server, [item(1)], '--quota', '5')
                else:
                    code, out, err = self.run_cli(['send', '-', '--sent-out', self.sent_out, '--quota', '5'], [item(1)])
                sessions = len(server.sessions)
            self.assertEqual((code, out, sessions), (3, '', 0))
            self.assertIn('2 records', err)
            self.assertIn('no parseable sent_at', err)
            self.assertIn('move that file aside', err)
            self.assertIn('by hand', err)
            self.assertEqual(self.read_sent(), legacy)

    def test_without_a_quota_a_legacy_file_is_still_accepted_and_the_pass_is_unchanged(self):
        self.write_sent([old_entry(1)])
        with FakeSmtpServer() as server:
            code, out, err = self.send(server, [item(1), item(2)], '--limit', '1')
        results = json.loads(out)
        self.assertEqual((code, err, statuses(results)), (0, '', ['sent', 'deferred']))
        self.assertEqual(results[1]['detail'], 'over the per-pass limit of 1')
        self.assertEqual(sorted(results[0]), ['detail', 'id', 'message_id', 'status'])

    def test_a_real_pass_stamps_the_records_it_writes_so_the_next_pass_counts_them(self):
        with FakeSmtpServer() as server:
            self.send(server, [item(1)], '--quota', '2')
            records = self.read_sent()
            self.assertEqual([r['sent_at'] for r in records], ['2026-12-13T12:00:00Z'])
            self.now = NOW + timedelta(seconds=86399)
            code, out, _ = self.send(server, [item(2), item(3)], '--quota', '2')
            self.assertEqual(statuses(json.loads(out)), ['sent', 'deferred'])
            self.now = NOW + timedelta(seconds=86400)
            code, out, _ = self.send(server, [item(4), item(5)], '--quota', '2')
            self.assertEqual(statuses(json.loads(out)), ['sent', 'deferred'])
            self.assertEqual(received(server), 3)

    def gap(self, server, items, *flags):
        return self.send(server, items, '--min-gap-seconds', '600', '--gap-across-passes', *flags)

    def test_two_passes_wait_out_the_gap_since_the_newest_send(self):
        with FakeSmtpServer() as server:
            code, out, err = self.gap(server, [item(1)])
            self.assertEqual((code, err, self.sleeps, statuses(json.loads(out))), (0, '', [], ['sent']))
            self.now = NOW + timedelta(seconds=60)
            code, out, err = self.gap(server, [item(2)])
            self.assertEqual((code, err, self.sleeps, statuses(json.loads(out))), (0, '', [540], ['sent']))
            # Two records now: the gap runs from the newest (+60 s), not the oldest (0 s).
            self.now = NOW + timedelta(seconds=120)
            self.sleeps.clear()
            code, out, err = self.gap(server, [item(3)])
            self.assertEqual((code, err, self.sleeps), (0, '', [540]))
            self.now = NOW + timedelta(seconds=120 + 600)
            self.sleeps.clear()
            code, out, err = self.gap(server, [item(4)])
            self.assertEqual((code, self.sleeps), (0, []))
            self.assertEqual(received(server), 4)

    def test_the_wait_is_measured_from_the_newest_record_not_the_oldest(self):
        self.write_sent([old_entry(1, 5000), old_entry(2, 100), old_entry(3, 3000)])
        with FakeSmtpServer() as server:
            code, _, _ = self.gap(server, [item(1)])
        self.assertEqual((code, self.sleeps), (0, [500]))

    def test_the_wait_comes_before_the_first_send_and_only_once_per_pass(self):
        self.write_sent([old_entry(1, 100)])
        with FakeSmtpServer() as server:
            code, out, _ = self.gap(server, [item(1), item(2)])
        self.assertEqual((code, self.sleeps, statuses(json.loads(out))), (0, [500, 600], ['sent', 'sent']))

    def test_a_future_stamped_record_waits_the_full_gap(self):
        self.write_sent([{'thread': 't', 'message_id': '<f@example.org>', 'to': ['x@example.net'],
                          'sent_at': format_sent_at(NOW + timedelta(hours=2))}])
        with FakeSmtpServer() as server:
            self.gap(server, [item(1)])
        self.assertEqual(self.sleeps, [600])

    def test_nothing_is_slept_when_no_message_reaches_delivery(self):
        self.write_sent([old_entry(1, 100)])
        with FakeSmtpServer() as server:
            code, out, _ = self.gap(server, [item(1, approved=False)])
            code2, out2, _ = self.gap(server, [item(1)], '--limit', '0')
            count = received(server)
        self.assertEqual((code, code2, count, self.sleeps), (0, 0, 0, []))

    def test_a_dry_run_reads_the_file_sleeps_nothing_and_says_how_long_a_real_pass_would_wait(self):
        self.write_sent([old_entry(1, 100)])
        with open(self.sent_out, encoding='utf-8') as handle:
            before = handle.read()
        with mock.patch.object(socket, 'socket', side_effect=_no_network):
            code, out, err = self.run_cli(
                ['send', '-', '--sent-out', self.sent_out, '--min-gap-seconds', '600', '--gap-across-passes'], [item(1)]
            )
        self.assertEqual((code, self.sleeps, statuses(json.loads(out))), (0, [], ['dry_run']))
        self.assertEqual(err, 'scout_mail send: would wait 500 seconds before the first send\n')
        with open(self.sent_out, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), before)

    def test_without_the_flag_a_pass_never_waits_before_its_first_send(self):
        self.write_sent([old_entry(1, 10)])
        with FakeSmtpServer() as server:
            code, _, _ = self.send(server, [item(1)], '--min-gap-seconds', '600')
        self.assertEqual((code, self.sleeps), (0, []))

    def test_the_flag_needs_sent_out_and_a_gap_above_zero(self):
        for argv in (
            ['send', '-', '--send', '--min-gap-seconds', '600', '--gap-across-passes'],
            ['send', '-', '--sent-out', self.sent_out, '--gap-across-passes'],
            ['send', '-', '--sent-out', self.sent_out, '--min-gap-seconds', '0', '--gap-across-passes'],
        ):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv, [item(1)])
                self.assertEqual((code, out, self.sleeps), (2, '', []))
                self.assertIn('--gap-across-passes needs', err)
                self.assertIn('usage:', err)

    def test_an_undated_record_exits_three_and_nothing_is_sent_or_slept(self):
        legacy = [old_entry(1, 30), old_entry(2)]
        self.write_sent(legacy)
        for send in (True, False):
            with self.subTest(send=send), FakeSmtpServer() as server:
                if send:
                    code, out, err = self.gap(server, [item(1)])
                else:
                    code, out, err = self.run_cli(
                        ['send', '-', '--sent-out', self.sent_out, '--min-gap-seconds', '600', '--gap-across-passes'], [item(1)]
                    )
                sessions = len(server.sessions)
            self.assertEqual((code, out, sessions, self.sleeps), (3, '', 0, []))
            self.assertIn('--gap-across-passes: 1 record', err)
            self.assertIn('no parseable sent_at', err)
            self.assertIn('move that file aside', err)
            self.assertEqual(self.read_sent(), legacy)

    def test_it_works_together_with_a_quota(self):
        self.write_sent([old_entry(1, 100)])
        with FakeSmtpServer() as server:
            code, out, _ = self.gap(server, [item(1), item(2)], '--quota', '2')
        results = json.loads(out)
        self.assertEqual((code, self.sleeps, statuses(results)), (0, [500], ['sent', 'deferred']))
        self.assertIn('quota of 2', results[1]['detail'])


class RampCliTest(QuotaCliTest):
    """`send --quota N --ramp-days D` through the CLI (reuses QuotaCliTest's helpers; its own tests are skipped here)."""

    def day_two_file(self):
        # The oldest record is 25 hours old (day 2 of the ramp, outside the 24-hour window); 3 are in the window.
        self.write_sent([old_entry(1, 25 * 3600), old_entry(2, 3600), old_entry(3, 1800), old_entry(4, 60)])

    def test_a_day_two_file_defers_beyond_the_ramped_quota_minus_the_window_count(self):
        self.day_two_file()
        items = [item(n) for n in range(10, 22)]
        with FakeSmtpServer() as server:
            code, out, err = self.send(server, items, '--quota', '30', '--ramp-days', '5')
            count = received(server)
        results = json.loads(out)
        # ramped quota 12 on day 2, 3 already sent in the window: 9 go, 3 wait.
        self.assertEqual((code, err, count), (0, '', 9))
        self.assertEqual(statuses(results), ['sent'] * 9 + ['deferred'] * 3)
        self.assertEqual(
            results[9]['detail'],
            'over the ramped quota of 12 (day 2 of 5, ceiling 30) per 86400 seconds (3 already sent in that window)',
        )

    def test_a_dry_run_predicts_the_real_pass_and_writes_nothing(self):
        self.day_two_file()
        items = [item(n) for n in range(10, 22)]
        with open(self.sent_out, encoding='utf-8') as handle:
            before = handle.read()
        with mock.patch.object(socket, 'socket', side_effect=_no_network):
            code, out, err = self.run_cli(
                ['send', '-', '--sent-out', self.sent_out, '--quota', '30', '--ramp-days', '5'], items
            )
        results = json.loads(out)
        self.assertEqual((code, err), (0, ''))
        self.assertEqual(statuses(results), ['dry_run'] * 9 + ['deferred'] * 3)
        self.assertIn('ramped quota of 12 (day 2 of 5, ceiling 30)', results[9]['detail'])
        with open(self.sent_out, encoding='utf-8') as handle:
            self.assertEqual(handle.read(), before)

    def test_no_record_is_day_one_and_the_first_pass_sends_the_first_step_only(self):
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(n) for n in range(1, 10)], '--quota', '30', '--ramp-days', '5')
            count = received(server)
        results = json.loads(out)
        self.assertEqual((code, count), (0, 6))
        self.assertEqual(statuses(results), ['sent'] * 6 + ['deferred'] * 3)
        self.assertIn('ramped quota of 6 (day 1 of 5, ceiling 30)', results[6]['detail'])
        self.assertIn('(0 already sent in that window)', results[6]['detail'])

    def test_after_the_ramp_the_whole_quota_is_in_force_with_the_plain_wording(self):
        self.write_sent([old_entry(1, 9 * 86400)] + [old_entry(n, 600) for n in range(2, 32)])
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(100)], '--quota', '30', '--ramp-days', '5')
            count = received(server)
        self.assertEqual((code, count, statuses(json.loads(out))), (0, 0, ['deferred']))
        self.assertIn('over the ramped quota of 30 (day 5 of 5, ceiling 30)', json.loads(out)[0]['detail'])

    def test_a_per_pass_limit_below_the_ramped_balance_keeps_its_own_wording(self):
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(1), item(2), item(3)], '--limit', '1', '--quota', '30', '--ramp-days', '5')
        self.assertEqual(json.loads(out)[1]['detail'], 'over the per-pass limit of 1')

    def test_ramp_days_without_quota_is_a_usage_error(self):
        for argv in (['send', '-', '--sent-out', self.sent_out, '--ramp-days', '5'],
                     ['send', '-', '--send', '--sent-out', self.sent_out, '--ramp-days', '5']):
            with self.subTest(argv=argv):
                code, out, err = self.run_cli(argv, [item(1)])
                self.assertEqual((code, out), (2, ''))
                self.assertIn('--ramp-days needs --quota', err)
                self.assertIn('usage:', err)

    def test_bad_ramp_days_values_are_usage_errors(self):
        for value in ('0', 'abc', '-1', '2.5', '', '1e1'):
            with self.subTest(value=value):
                code, out, err = self.run_cli(
                    ['send', '-', '--sent-out', self.sent_out, '--quota', '5', '--ramp-days', value], [item(1)]
                )
                self.assertEqual((code, out), (2, ''))
                self.assertIn('--ramp-days needs a whole number, 1 or more', err)
                self.assertIn('usage:', err)
        code, out, err = self.run_cli(['send', '-', '--sent-out', self.sent_out, '--quota', '5', '--ramp-days'], [item(1)])
        self.assertEqual((code, out), (2, ''))

    def test_an_undated_record_still_exits_three_with_a_ramp(self):
        self.write_sent([old_entry(1, 100), old_entry(2)])
        with FakeSmtpServer() as server:
            code, out, err = self.send(server, [item(1)], '--quota', '5', '--ramp-days', '3')
            sessions = len(server.sessions)
        self.assertEqual((code, out, sessions), (3, '', 0))
        self.assertIn('no parseable sent_at', err)

    def test_the_ramp_step_is_24_hours_whatever_the_quota_window_is(self):
        # Oldest record 25 h old = day 2 even with a 1-hour window; nothing in that window, so 12 may go.
        self.write_sent([old_entry(1, 25 * 3600)])
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(n) for n in range(1, 15)], '--quota', '30', '--ramp-days', '5',
                                     '--quota-window-seconds', '3600')
            count = received(server)
        self.assertEqual((code, count), (0, 12))
        self.assertIn('day 2 of 5', json.loads(out)[12]['detail'])

    def test_without_ramp_days_the_pass_is_unchanged(self):
        self.day_two_file()
        with FakeSmtpServer() as server:
            code, out, _ = self.send(server, [item(n) for n in range(10, 40)], '--quota', '30')
            count = received(server)
        results = json.loads(out)
        self.assertEqual((code, count), (0, 27))
        self.assertEqual(results[27]['detail'], 'over the quota of 30 per 86400 seconds (3 already sent in that window)')


# The inherited QuotaCliTest cases are not repeated for the ramp.
for _name in [n for n in dir(QuotaCliTest) if n.startswith('test_')]:
    if _name not in RampCliTest.__dict__:
        setattr(RampCliTest, _name, None)


class RampModuleTest(unittest.TestCase):
    def test_a_quota_of_30_over_5_days_steps_6_12_18_24_30_and_stays_30(self):
        earliest = NOW
        values = [ramped_quota(30, 5, NOW + timedelta(days=d, hours=23), earliest) for d in range(8)]
        self.assertEqual(values, [6, 12, 18, 24, 30, 30, 30, 30])

    def test_the_step_changes_exactly_at_24_hours(self):
        self.assertEqual(ramped_quota(30, 5, NOW + timedelta(seconds=86399), NOW), 6)
        self.assertEqual(ramped_quota(30, 5, NOW + timedelta(seconds=86400), NOW), 12)

    def test_a_quota_of_zero_stays_zero(self):
        self.assertEqual([ramped_quota(0, 5, NOW + timedelta(days=d), NOW) for d in range(7)], [0] * 7)

    def test_no_record_is_day_one(self):
        self.assertEqual(ramp_day(NOW, None), 1)
        self.assertEqual(ramped_quota(30, 5, NOW, None), 6)

    def test_a_future_stamped_earliest_is_day_one(self):
        future = NOW + timedelta(days=3)
        self.assertEqual(ramp_day(NOW, future), 1)
        self.assertEqual(ramped_quota(30, 5, NOW, future), 6)

    def test_rounding_is_up(self):
        self.assertEqual([ramped_quota(10, 3, NOW + timedelta(days=d), NOW) for d in range(4)], [4, 7, 10, 10])

    def test_a_ramp_of_one_day_is_the_whole_quota(self):
        self.assertEqual([ramped_quota(7, 1, NOW + timedelta(days=d), NOW) for d in range(3)], [7, 7, 7])

    def test_earliest_sent_at_is_the_oldest_parseable_stamp_and_ignores_the_rest(self):
        entries = [old_entry(1, 900), None, {'sent_at': 'yesterday'}, old_entry(2, 30), old_entry(3, 4000), {}]
        self.assertEqual(earliest_sent_at(entries), NOW - timedelta(seconds=4000))
        self.assertIsNone(earliest_sent_at([None, {'sent_at': 'x'}, old_entry(1)]))
        self.assertIsNone(earliest_sent_at([]))


class QuotaModuleTest(unittest.TestCase):
    def test_sent_in_window_counts_only_entries_newer_than_the_window(self):
        entries = [old_entry(1, 0), old_entry(2, 99), old_entry(3, 100), old_entry(4, 101)]
        self.assertEqual(sent_in_window(entries, NOW, 100), 2)

    def test_odd_entries_never_raise_and_are_not_counted(self):
        entries = [old_entry(1, 5), None, 'text', 7, [], {'sent_at': 5}, {'sent_at': '2026-12-13 11:59:00'},
                   {'sent_at': '2026-12-13T11:59:00+00:00'}, {'sent_at': '2026-13-45T99:99:99Z'}, {}]
        self.assertEqual(sent_in_window(entries, NOW, 3600), 1)
        self.assertEqual(undated(entries), 9)

    def test_a_record_stamped_in_the_future_counts(self):
        self.assertEqual(sent_in_window([{'sent_at': format_sent_at(NOW + timedelta(hours=1))}], NOW, 60), 1)

    def test_remaining_never_goes_negative(self):
        self.assertEqual([remaining(3, 0), remaining(3, 3), remaining(3, 9), remaining(0, 0)], [3, 0, 0, 0])

    def test_sent_at_round_trips_in_utc(self):
        local = datetime(2026, 12, 13, 14, 0, 0, tzinfo=timezone(timedelta(hours=2)))
        self.assertEqual(format_sent_at(local), '2026-12-13T12:00:00Z')
        self.assertEqual(parse_sent_at('2026-12-13T12:00:00Z'), NOW)


class GapWaitTest(unittest.TestCase):
    def test_nothing_recorded_means_no_wait(self):
        self.assertEqual([gap_wait([], NOW, 600), gap_wait([old_entry(1)], NOW, 600), gap_wait([None, 'x'], NOW, 600)], [0, 0, 0])

    def test_the_wait_is_what_is_left_of_the_gap_since_the_newest_send(self):
        self.assertEqual(gap_wait([old_entry(1, 100)], NOW, 600), 500)
        self.assertEqual(gap_wait([old_entry(1, 5000), old_entry(2, 100), old_entry(3, 3000)], NOW, 600), 500)

    def test_a_send_older_than_the_gap_or_exactly_a_gap_old_waits_nothing(self):
        self.assertEqual([gap_wait([old_entry(1, age)], NOW, 600) for age in (600, 601, 86400)], [0, 0, 0])

    def test_a_send_stamped_after_now_waits_the_full_gap_not_more(self):
        future = {'sent_at': format_sent_at(NOW + timedelta(hours=1))}
        self.assertEqual(gap_wait([future], NOW, 600), 600)
        self.assertEqual(gap_wait([old_entry(1, 5000), future], NOW, 600), 600)

    def test_latest_sent_at_is_the_newest_parseable_stamp_and_ignores_the_rest(self):
        entries = [old_entry(1, 900), None, {'sent_at': 'yesterday'}, old_entry(2, 30), old_entry(3, 400), {}]
        self.assertEqual(latest_sent_at(entries), NOW - timedelta(seconds=30))
        self.assertIsNone(latest_sent_at([None, {'sent_at': 'x'}, old_entry(1)]))
        self.assertIsNone(latest_sent_at([]))
