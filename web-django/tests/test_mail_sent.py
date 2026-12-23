"""The scheduled Sent-folder pass (`mailflow.sent` + the `scout.mail.sent` task) against a scratch database.

Pinned here:

  1. a hand-sent reply whose In-Reply-To names a sent draft becomes one out interaction (campaign NULL,
     addon NULL, no draft, the `mailout-` id); a rerun, or a rerun with the cursor wound back, stores
     nothing twice;
  2. Scout's own sends (a sent draft's `mid:` url, a `mail_outbox` row of any state) are neither filed
     nor flagged;
  3. an unmatched hand-sent message is flagged in `unrecorded_sends`, with the rules of
     `soc unrecorded --file`: a free-mail recipient matches the full address, another domain matches by
     domain, one person is the candidate, several leave it NULL, none is not stored, a known id or
     Message-ID is skipped;
  4. a hand line that cannot be filed (no contact point, no such person) is held in `mail_held` with kind
     `sent`, never fails the batch, and the cursor still advances;
  5. the cursor: no start date means no fetch, a failed write leaves it where it was, UIDVALIDITY change
     stops the pass, a Sent folder equal to the inbound folder is a `config_error` and is never read
     (and does not overwrite the inbox pass's status row);
  6. `FREE_MAIL_DOMAINS` equals `lib/free-mail.mjs`;
  7. the task is periodic and locked on its own key, and `jobs_worker --once` runs it to `succeeded`.

Database examples use a scratch database from `tests/_db.py` and skip honestly without Postgres; the IMAP
server is `mail/tests/fake_imap.py`, serving the Sent folder as its primary mailbox.
"""

import datetime
import os
import re
import subprocess
import sys
import unittest
from unittest import mock

from . import _db
from . import test_mail_inbox as base
from ._probe import DUMMY_SECRET, PROJECT_DIR, probe_env, run_probe

from mailflow import sent as sent_pass  # noqa: E402  (also puts mail/ on sys.path)
from scout_mail.sentpass import hand_id  # noqa: E402

SCRATCH_DB = f'scout_django_mailflow_sent_test_{os.getpid()}'

SENT_ID = base.SENT_ID
mail = base.mail


def hand_reply(message_id='<h1@scout.example>', in_reply_to=SENT_ID, to='alice@example.net', body='Sure, Tuesday works.'):
    """A message the owner wrote by hand, as it sits in the Sent folder."""
    headers = [
        ('From', 'Scout Owner <scout@example.org>'),
        ('To', to),
        ('Subject', 'Re: Hello'),
        ('Date', 'Tue, 01 Dec 2026 10:15:00 +0000'),
        ('Message-ID', message_id),
    ]
    if in_reply_to:
        headers.append(('In-Reply-To', in_reply_to))
    return mail(headers, body)


def cold_mail(message_id='<c1@scout.example>', to='carol@gmail.com', body='Hi Carol, a note.', date='Tue, 01 Dec 2026 11:30:00 +0000'):
    """A hand-sent message that answers nothing Scout sent."""
    headers = [
        ('From', 'Scout Owner <scout@example.org>'),
        ('To', to),
        ('Subject', 'Hello'),
        ('Message-ID', message_id),
    ]
    if date:
        headers.append(('Date', date))
    return mail(headers, body)


class SentTestCase(base.DatabaseTestCase):
    """The inbox pass's fixtures, with the fake server serving the Sent folder."""

    def server(self, messages, dates=None, **kwargs):
        dates = dates or {uid: datetime.date(2026, 12, 2) for uid in messages}
        server = base.FakeImapServer(messages=messages, dates=dates, mailbox='Sent', **kwargs)
        server.__enter__()
        self.addCleanup(server.__exit__, None, None, None)
        return server

    def run_pass(self, server, **kwargs):
        return sent_pass.run_sent_pass_for_base(self.conn, self.environ(server, **kwargs.pop('env', {})), **kwargs)

    def cursor_row(self, folder='Sent'):
        rows = self.rows('select * from mail_cursors where folder = %s', (folder,))
        return rows[0] if rows else None

    def out(self):
        return self.rows("select * from interactions where direction = 'out' and left(id, 8) = 'mailout-' order by id")

    def unrecorded(self):
        return self.rows('select * from unrecorded_sends order by id')

    def person(self, person_id, name=None):
        self.conn.execute(
            "insert into people (id, name, network) values (%s, %s, 'email') on conflict do nothing",
            (person_id, name or person_id),
        )

    def contact(self, person_id, address, status='active'):
        self.person(person_id)
        self.conn.execute(
            "insert into contact_points (person, channel, address, status) values (%s, 'email', %s, %s)",
            (person_id, address, status),
        )

    def seed_outbox(self, message_id='<ob-1@scout.example>', state='sending'):
        draft = self.conn.execute(
            "insert into drafts (network, kind, status, body) values ('email', 'dm', 'approved', 'x') returning id"
        ).fetchone()['id']
        self.conn.execute(
            'insert into mail_outbox (draft_id, message_id, state) values (%s, %s, %s)', (draft, message_id, state)
        )
        return draft


class HandSentTest(SentTestCase):
    def test_a_header_matched_hand_sent_reply_is_filed_as_one_out_interaction(self):
        self.seed_sent_draft()
        result = self.run_pass(self.server({1: hand_reply()}))
        self.assertEqual((result['status'], result['filed'], result['held'], result['flagged']), ('ok', 1, 0, 0))
        rows = self.out()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['id'], hand_id('<h1@scout.example>'))
        self.assertEqual((row['direction'], row['kind'], row['network']), ('out', 'dm', 'email'))
        self.assertEqual((row['person'], row['ts'], row['text']), ('p-alice', '2026-12-01 10:15', 'Sure, Tuesday works.'))
        self.assertIsNone(row['campaign_id'])
        self.assertIsNone(row['addon'])
        self.assertIsNone(row['draft_id'])
        self.assertIsNone(row['in_reply_to'])
        self.assertEqual(self.unrecorded(), [])
        self.assertEqual(self.held(), [])
        cursor = self.cursor_row()
        self.assertEqual((cursor['after_uid'], cursor['last_status']), (1, 'ok'))

    def test_a_rerun_and_a_rerun_with_the_cursor_wound_back_store_nothing_twice(self):
        self.seed_sent_draft()
        server = self.server({1: hand_reply(), 2: cold_mail(to='carol@gmail.com')})
        self.contact('p-carol', 'carol@gmail.com')
        first = self.run_pass(server)
        self.assertEqual((first['filed'], first['flagged']), (1, 1))
        again = self.run_pass(server)
        self.assertEqual((again['filed'], again['flagged']), (0, 0))
        self.conn.execute('update mail_cursors set after_uid = 0')
        rerun = self.run_pass(server)
        self.assertEqual((rerun['status'], rerun['filed'], rerun['flagged'], rerun['already_flagged']), ('ok', 0, 0, 1))
        self.assertEqual((len(self.out()), len(self.unrecorded())), (1, 1))
        self.assertEqual(self.cursor_row()['after_uid'], 2)

    def test_a_reply_that_only_lists_the_message_id_in_references_is_filed(self):
        self.seed_sent_draft()
        raw = mail(
            [
                ('From', 'scout@example.org'), ('To', 'alice@example.net'), ('Subject', 'Re: Hello'),
                ('Date', 'Tue, 01 Dec 2026 10:15:00 +0000'), ('Message-ID', '<h2@scout.example>'),
                ('References', '<root@x.example> %s' % SENT_ID),
            ],
            'Via references.',
        )
        self.assertEqual(self.run_pass(self.server({1: raw}))['filed'], 1)

    def test_a_draft_without_a_person_files_the_line_by_the_recipient_contact_point(self):
        self.seed_sent_draft()
        self.conn.execute('update drafts set target_person = NULL')
        self.contact('p-dora', 'dora@example.net')
        result = self.run_pass(self.server({1: hand_reply(to='Dora <DORA@example.net>')}))
        self.assertEqual((result['filed'], result['held']), (1, 0))
        self.assertEqual(self.out()[0]['person'], 'p-dora')


class OwnSendTest(SentTestCase):
    def test_a_message_scout_sent_is_not_stored_or_flagged(self):
        self.seed_sent_draft()
        self.contact('p-alice', 'alice@example.net')
        # Scout's own copy of the sent draft: its Message-ID is the draft's `mid:` url.
        own = hand_reply(message_id=SENT_ID, in_reply_to=None)
        result = self.run_pass(self.server({1: own}))
        self.assertEqual((result['filed'], result['held'], result['flagged'], result['own_sends']), (0, 0, 0, 1))
        self.assertEqual((self.out(), self.unrecorded(), self.held()), ([], [], []))
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_a_sending_or_failed_outbox_row_that_really_left_reads_as_an_own_send(self):
        self.contact('p-alice', 'alice@example.net')
        self.seed_outbox('<ob-1@scout.example>', 'sending')
        self.seed_outbox('<ob-2@scout.example>', 'failed')
        self.seed_outbox('<ob-3@scout.example>', 'sent')
        raws = {
            n: cold_mail(message_id='<ob-%d@scout.example>' % n, to='alice@example.net') for n in (1, 2, 3)
        }
        result = self.run_pass(self.server(raws))
        self.assertEqual((result['filed'], result['flagged'], result['own_sends']), (0, 0, 3))
        self.assertEqual((self.out(), self.unrecorded(), self.held()), ([], [], []))

    def test_the_same_message_without_the_outbox_row_is_flagged(self):
        self.contact('p-alice', 'alice@example.net')
        result = self.run_pass(self.server({1: cold_mail(message_id='<ob-1@scout.example>', to='alice@example.net')}))
        self.assertEqual((result['flagged'], result['own_sends']), (1, 0))

    def test_a_reply_to_a_message_only_the_outbox_knows_is_flagged_not_filed_and_not_ambiguous(self):
        self.contact('p-alice', 'alice@example.net')
        self.seed_outbox('<ob-1@scout.example>', 'sending')
        raw = hand_reply(message_id='<h9@scout.example>', in_reply_to='<ob-1@scout.example>')
        result = self.run_pass(self.server({1: raw}))
        # The outbox row names no person or network, so the line has no ledger: flagged for the owner.
        self.assertEqual((result['filed'], result['held'], result['flagged']), (0, 0, 1))

    def test_an_outbox_row_and_the_sent_draft_of_one_message_do_not_make_a_reply_ambiguous(self):
        seeded = self.seed_sent_draft()
        self.conn.execute(
            'insert into mail_outbox (draft_id, message_id, state) values (%s, %s, %s)', (seeded['draft'], SENT_ID, 'sent')
        )
        result = self.run_pass(self.server({1: hand_reply()}))
        self.assertEqual((result['filed'], result['flagged']), (1, 0))


class UnrecordedTest(SentTestCase):
    def test_an_unmatched_free_mail_address_with_one_person_is_flagged_with_the_candidate(self):
        self.contact('p-carol', 'Carol@Gmail.com')
        self.contact('p-other', 'someone.else@gmail.com')  # same domain, another person: not a candidate
        result = self.run_pass(self.server({1: cold_mail(to='carol@gmail.com')}))
        self.assertEqual((result['status'], result['flagged'], result['filed']), ('ok', 1, 0))
        row = self.unrecorded()[0]
        self.assertEqual(row['id'], hand_id('<c1@scout.example>'))
        self.assertEqual((row['status'], row['candidate_person']), ('flagged', 'p-carol'))
        self.assertEqual((row['message_id'], row['to_addrs'], row['subject']), ('<c1@scout.example>', ['carol@gmail.com'], 'Hello'))
        self.assertEqual((row['text'], row['ts']), ('Hi Carol, a note.', '2026-12-01 11:30'))
        self.assertEqual(self.out(), [])

    def test_a_free_mail_domain_never_matches_by_domain(self):
        self.contact('p-other', 'someone.else@gmail.com')
        result = self.run_pass(self.server({1: cold_mail(to='carol@gmail.com')}))
        self.assertEqual((result['flagged'], result['no_contact_point']), (0, 1))
        self.assertEqual(self.unrecorded(), [])

    def test_a_business_domain_with_two_persons_is_flagged_without_a_candidate(self):
        self.contact('p-ann', 'ann@corp.example')
        self.contact('p-ben', 'ben@corp.example')
        result = self.run_pass(self.server({1: cold_mail(to='cleo@corp.example')}))
        self.assertEqual(result['flagged'], 1)
        row = self.unrecorded()[0]
        self.assertEqual((row['status'], row['candidate_person']), ('flagged', None))

    def test_a_business_domain_with_one_person_names_that_candidate_whatever_the_status(self):
        self.contact('p-ann', 'ann@corp.example', status='bounced')
        self.run_pass(self.server({1: cold_mail(to='cleo@CORP.example')}))
        self.assertEqual(self.unrecorded()[0]['candidate_person'], 'p-ann')

    def test_no_contact_point_means_nothing_is_stored(self):
        result = self.run_pass(self.server({1: cold_mail(to='nobody@nowhere.example')}))
        self.assertEqual((result['flagged'], result['no_contact_point']), (0, 1))
        self.assertEqual((self.unrecorded(), self.out(), self.held()), ([], [], []))
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_a_known_interaction_id_is_skipped(self):
        self.contact('p-carol', 'carol@gmail.com')
        self.conn.execute(
            "insert into interactions (id, ts, network, direction, kind, person, text) "
            "values (%s, '2026-12-01 11:30', 'email', 'out', 'dm', 'p-carol', 'filed by hand')",
            (hand_id('<c1@scout.example>'),),
        )
        result = self.run_pass(self.server({1: cold_mail()}))
        self.assertEqual((result['flagged'], result['already_known']), (0, 1))
        self.assertEqual(self.unrecorded(), [])

    def test_a_message_id_recorded_as_a_draft_sent_url_is_skipped(self):
        self.contact('p-carol', 'carol@gmail.com')
        self.conn.execute(
            "insert into drafts (network, kind, status, body, sent_url) values ('email', 'dm', 'approved', 'x', 'mid:c1@scout.example')"
        )
        result = self.run_pass(self.server({1: cold_mail()}))
        self.assertEqual((result['flagged'], result['already_known']), (0, 1))

    def test_a_message_without_a_date_or_a_message_id_is_counted_as_omitted(self):
        self.contact('p-carol', 'carol@gmail.com')
        no_id = mail([('From', 'scout@example.org'), ('To', 'carol@gmail.com'), ('Subject', 'x'), ('Date', 'Tue, 01 Dec 2026 11:30:00 +0000')], 'hi')
        result = self.run_pass(self.server({1: cold_mail(date=None), 2: no_id}))
        self.assertEqual((result['flagged'], result['filed'], result['omitted']), (0, 0, 2))
        self.assertEqual(self.unrecorded(), [])

    def test_a_message_with_no_to_address_is_omitted(self):
        raw = mail([('From', 'scout@example.org'), ('Subject', 'x'), ('Message-ID', '<n1@scout.example>'), ('Date', 'Tue, 01 Dec 2026 11:30:00 +0000')], 'hi')
        result = self.run_pass(self.server({1: raw}))
        self.assertEqual((result['flagged'], result['omitted']), (0, 1))

    def test_a_message_to_a_free_mail_and_a_business_recipient_matches_each_by_its_own_rule(self):
        self.contact('p-carol', 'carol@gmail.com')
        self.contact('p-ann', 'ann@corp.example')
        raw = cold_mail(to='carol@gmail.com, bob@corp.example')
        self.run_pass(self.server({1: raw}))
        row = self.unrecorded()[0]
        self.assertEqual(row['to_addrs'], ['carol@gmail.com', 'bob@corp.example'])
        self.assertIsNone(row['candidate_person'])


class HeldTest(SentTestCase):
    def test_a_hand_line_whose_address_has_no_contact_point_is_held_and_the_cursor_advances(self):
        self.seed_sent_draft()
        self.conn.execute('update drafts set target_person = NULL')
        result = self.run_pass(self.server({1: hand_reply(to='ghost@nowhere.example')}))
        self.assertEqual((result['status'], result['filed'], result['held']), ('ok', 0, 1))
        held = self.held()[0]
        self.assertEqual(held['id'], hand_id('<h1@scout.example>'))
        self.assertEqual((held['kind'], held['status']), ('sent', 'held'))
        self.assertEqual(held['message_id'], '<h1@scout.example>')
        self.assertEqual((held['subject'], held['text'], held['ts']), ('Re: Hello', 'Sure, Tuesday works.', '2026-12-01 10:15'))
        self.assertIn('no contact point', held['reason'])
        self.assertIn('ghost@nowhere.example', held['reason'])
        self.assertEqual((self.out(), self.unrecorded()), ([], []))
        self.assertEqual(self.cursor_row()['after_uid'], 1)

    def test_a_held_line_is_not_flagged_as_well_and_a_rerun_holds_it_once(self):
        self.seed_sent_draft()
        self.conn.execute('update drafts set target_person = NULL')
        self.contact('p-ghost', 'ghost@corp.example')  # a domain match would flag it, if it were unrecorded
        server = self.server({1: hand_reply(to='x@nowhere.example')})
        self.run_pass(server)
        self.conn.execute('update mail_cursors set after_uid = 0')
        again = self.run_pass(server)
        self.assertEqual((len(self.held()), again['held'], again['flagged']), (1, 0, 0))
        self.assertEqual(self.unrecorded(), [])

    def test_a_line_whose_person_does_not_exist_is_held_not_failed_and_the_rest_of_the_batch_is_filed(self):
        self.person('p-alice')
        lines = [
            {'id': 'mailout-aaaa', 'network': 'email', 'person': 'p-ghost', 'text': 'x', 'ts': '2026-12-01 10:15'},
            {'id': 'mailout-bbbb', 'network': 'email', 'person': 'p-alice', 'text': 'y', 'ts': '2026-12-01 10:16'},
        ]
        messages = {'mailout-aaaa': {'message_id': '<a@x>', 'subject': 'S'}}
        with self.conn.transaction():
            cursor = self.conn.cursor()
            filed, held = sent_pass.file_hand_lines(cursor, lines, messages)
        self.assertEqual((filed, held), (1, 1))
        self.assertEqual([r['id'] for r in self.out()], ['mailout-bbbb'])
        row = self.held()[0]
        self.assertEqual((row['id'], row['kind'], row['reason']), ('mailout-aaaa', 'sent', 'no such person p-ghost'))

    def test_a_line_for_a_network_that_is_not_a_channel_is_held(self):
        self.person('p-alice')
        line = {'id': 'mailout-cccc', 'network': 'fax', 'person': 'p-alice', 'text': 'x', 'ts': '2026-12-01 10:15'}
        with self.conn.transaction():
            filed, held = sent_pass.file_hand_lines(self.conn.cursor(), [line], {})
        self.assertEqual((filed, held), (0, 1))
        self.assertEqual(self.held()[0]['reason'], 'no such network fax')


class CursorTest(SentTestCase):
    def test_no_cursor_and_no_start_date_fetches_nothing(self):
        self.seed_sent_draft()
        server = self.server({1: hand_reply()})
        result = self.run_pass(server, env={'SCOUT_MAIL_START_SINCE': ''})
        self.assertEqual(result['status'], 'needs_start')
        self.assertEqual(server.sessions, [], 'the server must not have seen a connection')
        row = self.cursor_row()
        self.assertEqual((row['last_status'], row['uidvalidity'], row['after_uid']), ('needs_start', None, None))
        self.assertIn('SCOUT_MAIL_START_SINCE', row['last_error'])
        self.assertEqual((self.out(), self.unrecorded(), self.held()), ([], [], []))

    def test_the_first_pass_with_the_start_date_reads_the_sent_folder_read_only_from_that_day(self):
        self.seed_sent_draft()
        old = datetime.date(2026, 11, 1)
        server = self.server(
            {1: hand_reply(message_id='<old@scout.example>'), 2: hand_reply()},
            dates={1: old, 2: datetime.date(2026, 12, 2)},
        )
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['filed']), ('ok', 1))
        self.assertEqual([r['id'] for r in self.out()], [hand_id('<h1@scout.example>')])
        self.assertEqual(server.sessions[0]['selected'], ('EXAMINE', 'Sent'))
        row = self.cursor_row()
        self.assertEqual((row['mailbox'], row['uidvalidity'], row['after_uid'], row['last_status']), ('scout@127.0.0.1', 7, 2, 'ok'))

    def test_the_sent_cursor_is_its_own_row_beside_the_inbox_cursor(self):
        self.conn.execute(
            "insert into mail_cursors (mailbox, folder, uidvalidity, after_uid, last_status) "
            "values ('scout@127.0.0.1', 'INBOX', 7, 40, 'ok')"
        )
        self.run_pass(self.server({1: cold_mail(to='nobody@nowhere.example')}))
        self.assertEqual(self.cursor_row('INBOX')['after_uid'], 40)
        self.assertEqual(self.cursor_row('Sent')['after_uid'], 1)

    def test_a_changed_uidvalidity_records_an_error_and_touches_nothing(self):
        self.seed_sent_draft()
        server = self.server({1: hand_reply()})
        self.run_pass(server)
        before = self.cursor_row()
        server.uidvalidity = 99
        server.messages[2] = cold_mail(to='carol@gmail.com')
        self.contact('p-carol', 'carol@gmail.com')
        result = self.run_pass(server)
        after = self.cursor_row()
        self.assertEqual(result['status'], 'uidvalidity_changed')
        self.assertEqual((after['uidvalidity'], after['after_uid']), (before['uidvalidity'], before['after_uid']))
        self.assertEqual(after['last_status'], 'uidvalidity_changed')
        self.assertEqual((len(self.out()), self.unrecorded()), (1, []))

    def test_a_failed_login_is_a_fetch_error_with_the_password_scrubbed(self):
        server = self.server({1: hand_reply()}, echo_password=True)
        result = self.run_pass(server, env={'SCOUT_IMAP_PASSWORD': 'wrong-secret-9'})
        self.assertEqual(result['status'], 'fetch_error')
        row = self.cursor_row()
        self.assertEqual((row['last_status'], row['after_uid']), ('fetch_error', None))
        self.assertNotIn('wrong-secret-9', row['last_error'])

    def test_a_failure_inside_the_write_transaction_leaves_the_cursor_unchanged_and_nothing_stored(self):
        self.seed_sent_draft()
        self.contact('p-carol', 'carol@gmail.com')
        server = self.server({1: hand_reply(), 2: cold_mail(to='carol@gmail.com')})
        with mock.patch.object(sent_pass, 'flag_unrecorded', side_effect=RuntimeError('disk on fire')):
            with self.assertRaises(RuntimeError):
                self.run_pass(server)
        row = self.cursor_row()
        self.assertEqual((row['after_uid'], row['last_status']), (None, 'error'))
        self.assertIn('disk on fire', row['last_error'])
        # the out interaction written before the failure was rolled back with the cursor
        self.assertEqual((self.out(), self.unrecorded(), self.held()), ([], [], []))
        result = self.run_pass(server)
        self.assertEqual((result['status'], result['filed'], result['flagged']), ('ok', 1, 1))
        self.assertEqual(self.cursor_row()['after_uid'], 2)

    def test_a_backlog_larger_than_one_batch_is_read_in_one_pass(self):
        server = self.server({n: cold_mail(message_id='<c%d@scout.example>' % n, to='nobody@nowhere.example') for n in range(1, 6)})
        result = self.run_pass(server, limit=2)
        self.assertEqual((result['status'], result['batches'], result['no_contact_point']), ('ok', 3, 5))
        self.assertEqual(self.cursor_row()['after_uid'], 5)

    def test_without_an_imap_host_the_pass_is_quiet(self):
        result = sent_pass.run_sent_pass_for_base(self.conn, {'SCOUT_ENV_FILE': self.env_file})
        self.assertEqual(result['status'], 'not_configured')
        row = self.rows('select * from mail_cursors')[0]
        self.assertEqual((row['mailbox'], row['folder'], row['last_status']), ('', '', 'not_configured'))


class SentIsInboxTest(SentTestCase):
    def test_a_sent_folder_equal_to_the_inbound_folder_is_a_config_error_and_nothing_is_read(self):
        self.seed_sent_draft()
        server = self.server({1: hand_reply()})
        result = self.run_pass(server, env={'SCOUT_IMAP_SENT_MAILBOX': 'INBOX'})
        self.assertEqual(result['status'], 'config_error')
        self.assertIn('SCOUT_IMAP_SENT_MAILBOX', result['error'])
        self.assertEqual(server.sessions, [], 'the server must not have seen a connection')
        self.assertEqual((self.out(), self.unrecorded(), self.held()), ([], [], []))
        row = self.rows('select * from mail_cursors')[0]
        self.assertEqual((row['last_status'], row['after_uid']), ('config_error', None))

    def test_the_refusal_is_case_insensitive_for_inbox_and_does_not_overwrite_the_inbox_status(self):
        self.conn.execute(
            "insert into mail_cursors (mailbox, folder, uidvalidity, after_uid, last_status) "
            "values ('scout@127.0.0.1', 'INBOX', 7, 40, 'ok')"
        )
        server = self.server({})
        result = self.run_pass(server, env={'SCOUT_IMAP_SENT_MAILBOX': 'inbox'})
        self.assertEqual(result['status'], 'config_error')
        inbox_row = self.cursor_row('INBOX')
        self.assertEqual((inbox_row['last_status'], inbox_row['after_uid']), ('ok', 40))


class FreeMailTest(unittest.TestCase):
    def test_the_python_list_equals_the_one_in_lib_free_mail_mjs(self):
        source = (_db.REPO_ROOT / 'lib' / 'free-mail.mjs').read_text(encoding='utf-8')
        block = re.search(r'FREE_MAIL_DOMAINS\s*=\s*Object\.freeze\(\[(.*?)\]\)', source, re.S)
        self.assertIsNotNone(block, 'lib/free-mail.mjs no longer defines FREE_MAIL_DOMAINS as Object.freeze([...])')
        text = re.sub(r'//[^\n]*', '', block.group(1))
        domains = re.findall(r"'([^']+)'", text)
        self.assertGreater(len(domains), 30)
        self.assertEqual(len(domains), len(set(domains)))
        self.assertEqual(set(domains), set(sent_pass.FREE_MAIL_DOMAINS))

    def test_domain_of_matches_the_javascript_helper(self):
        self.assertEqual(sent_pass.domain_of('  Carol@Gmail.COM '), 'gmail.com')
        self.assertIsNone(sent_pass.domain_of('no-at-sign'))
        self.assertTrue(sent_pass.is_free_mail_domain('GMAIL.com'))
        self.assertFalse(sent_pass.is_free_mail_domain('corp.example'))


class TaskTest(unittest.TestCase):
    def test_the_sent_task_is_periodic_every_fifteen_minutes_with_its_own_lock_and_queueing_lock(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'task = app.tasks["scout.mail.sent"]\n'
            'registered = {key: periodic.cron for key, periodic in app.periodic_registry.periodic_tasks.items()}\n'
            'locks = {app.tasks[n].lock for n in ("scout.mail.inbox", "scout.mail.send", "scout.mail.sent")}\n'
            'print(task.lock, task.queueing_lock, task.queue, registered[("scout.mail.sent", "")], len(locks))',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), 'scout.mail.sent scout.mail.sent default */15 * * * * 3')

    def test_one_env_var_moves_the_schedule(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'print(app.periodic_registry.periodic_tasks[("scout.mail.sent", "")].cron)',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
            SCOUT_MAIL_SENT_CRON='7 * * * *',
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '7 * * * *')


class WorkerTest(SentTestCase):
    def run_worker(self, server, **extra):
        env = probe_env(DATABASE_URL=self.database.url, SECRET_KEY=DUMMY_SECRET)
        env.update(self.environ(server, **extra))
        defer = (
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'with app.open():\n'
            '    jobs.tasks.sent_pass.defer(timestamp=1)\n'
        )
        deferred = subprocess.run([sys.executable, '-c', defer], cwd=str(PROJECT_DIR), env=env,
                                  capture_output=True, text=True, timeout=120)
        self.assertEqual(deferred.returncode, 0, deferred.stderr)
        return subprocess.run([sys.executable, 'manage.py', 'jobs_worker', '--once'], cwd=str(PROJECT_DIR),
                              env=env, capture_output=True, text=True, timeout=180)

    def job_states(self):
        return [(r['task_name'], r['status']) for r in
                self.rows('select task_name, status::text as status from procrastinate_jobs order by id')]

    def test_jobs_worker_once_runs_the_sent_pass_to_succeeded_against_the_fake_server(self):
        self.seed_sent_draft()
        worked = self.run_worker(self.server({1: hand_reply()}))
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.sent', 'succeeded'), self.job_states())
        self.assertEqual([r['id'] for r in self.out()], [hand_id('<h1@scout.example>')])
        self.assertEqual(self.cursor_row()['last_status'], 'ok')

    def test_an_unconfigured_mailbox_still_ends_the_job_succeeded(self):
        worked = self.run_worker(self.server({}), SCOUT_IMAP_HOST='')
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertIn(('scout.mail.sent', 'succeeded'), self.job_states())


if __name__ == '__main__':
    unittest.main()
