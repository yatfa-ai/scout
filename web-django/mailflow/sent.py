"""One pass over the Sent folder: read it with `scout_mail`, file what the owner sent by hand.

`run_sent_pass_for_base(conn)` is what the scheduled `scout.mail.sent` task runs, the twin of
`mailflow.inbox.run_inbox_pass` over `config.sent_mailbox`. It reads the Sent folder read-only
(`scout_mail.run_sent_pass`; nothing here appends, flags or deletes) and files three things, with the
semantics of `soc outbound --file` and `soc unrecorded --file` in `bin/soc.mjs`:

* a message the owner wrote by hand as a reply to something Scout sent (its `In-Reply-To` /
  `References` name a sent draft's Message-ID, `drafts.sent_url = mid:<Message-ID>`) becomes an
  OUT interaction (`soc outbound`'s row: campaign NULL, addon NULL, no draft), id `mailout-<hash of
  the Message-ID>`, so a rerun stores nothing twice (`on conflict (id) do nothing`);
* any other hand-sent message with a Message-ID, a To address and a Date is flagged in
  `unrecorded_sends` for the owner to confirm or dismiss. Nothing is filed on a guess: the recipients
  are mapped to people by contact point (a free-mail domain matches the full address, any other domain
  matches every contact point on it), exactly one person becomes `candidate_person`, several are
  flagged with a NULL candidate, none are not stored at all;
* a hand line that cannot be filed (its person does not exist, its address has no contact point, its
  network is not a channel) is NEVER passed over and never fails the batch: it is kept in `mail_held`
  (kind `sent`, id the `mailout-` id, the reason naming the cause) in the same transaction that
  moves the cursor.

Own sends are skipped. A message Scout itself sent (`scout.mail.send`, `soc mail-sent`) is in the
Sent folder too; the pass knows its Message-IDs from `drafts.sent_url` of sent email drafts AND from
every `mail_outbox` row of any state, so a `sending` or `failed` row whose message really left reads as
an own send and is not flagged as unrecorded.

The cursor, the explicit start date (`SCOUT_MAIL_START_SINCE`, shared with the inbox pass), the
UIDVALIDITY rule and the transaction rule are the inbox pass's: the fetch is read-only and outside any
transaction, one batch is written in ONE transaction together with its cursor, and a failed write leaves
the cursor where it was. The cursor row is `(user@host, config.sent_mailbox)`. A Sent folder that is the
inbound folder is a recorded `config_error` and nothing is read.

The owner confirms or dismisses a flagged `unrecorded_sends` row, and dismisses or files (a reply, onto a chosen person) a `mail_held` row, on
`/queue/mail/` (`social.mail_queue`). The owner's Pause switch on that page stops the send pass only
(`mailflow.send`); this pass keeps running while sending is paused. Not here (later slices): appending
the copy of a native send.
"""

import logging
import os
import re

from . import pathsetup  # noqa: F401  (scout_mail must be importable first)

from psycopg.rows import tuple_row

from scout_mail import (
    ConfigError,
    FetchError,
    SentRecord,
    UidValidityMismatch,
    fetch_new,
    load_imap_config,
)
from scout_mail.__main__ import _parse_since
from scout_mail.sentpass import (
    SentMailboxRefused,
    hand_id,
    hand_lines,
    run_sent_pass,
    sent_config,
    unrecorded_lines,
)
from scout_mail.transport import read_settings

from .inbox import (
    BATCH_LIMIT,
    CONFIG_ERROR,
    ERROR,
    FETCH_ERROR,
    MAX_BATCHES,
    NEEDS_START,
    NOT_CONFIGURED,
    OK,
    START_SINCE_ENV,
    UIDVALIDITY_CHANGED,
    _dicts,
    _read_cursor,
    _record_status,
    mailbox_key,
    sent_records,
)
from .send import mail_sent_url

log = logging.getLogger('mailflow')

# Where a refused Sent folder is recorded. The folder cannot be the cursor's own row: when the Sent
# folder IS the inbound one, that row is the inbox pass's, and its status must stay the inbox pass's.
REFUSED_FOLDER = '(sent folder is the inbound folder)'

# The domains whose mailboxes belong to many unrelated people (`FREE_MAIL_DOMAINS` of
# lib/free-mail.mjs, which this list must equal: tests/test_mail_sent.py parses that file). A
# recipient there is matched by the FULL address only; on any other domain, by the domain.
FREE_MAIL_DOMAINS = frozenset((
    'gmail.com', 'googlemail.com',
    'outlook.com', 'hotmail.com', 'live.com', 'msn.com',
    'yahoo.com', 'yahoo.co.uk', 'yahoo.de', 'yahoo.fr', 'ymail.com',
    'icloud.com', 'me.com', 'mac.com',
    'proton.me', 'protonmail.com', 'pm.me',
    'gmx.com', 'gmx.de', 'gmx.net', 'gmx.at', 'gmx.ch',
    'web.de', 't-online.de',
    'mail.ru', 'bk.ru', 'inbox.ru', 'list.ru', 'yandex.ru', 'yandex.com', 'ya.ru', 'rambler.ru',
    'aol.com', 'mail.com', 'zoho.com', 'hey.com', 'tutanota.com', 'tuta.io',
    'qq.com', '163.com', '126.com',
))

_DOMAIN = re.compile(r'@([^@\s]+)\s*$')

# `interactions` insert of a hand-sent message: the row `soc outbound --file` writes (kind `dm`, no
# campaign, no draft, addon NULL).
OUTBOUND_INSERT = """
insert into interactions (id, ts, network, direction, kind, person, post_url, text, note, addon, campaign_id)
values (%s, %s, %s, 'out', 'dm', %s, NULL, %s, NULL, NULL, NULL)
on conflict (id) do nothing
"""


def domain_of(address):
    """The domain of an address (the text after its last @), lowercase; None when there is none."""
    found = _DOMAIN.search(str(address).strip().lower())
    return found.group(1) if found else None


def is_free_mail_domain(domain):
    return str(domain).lower() in FREE_MAIL_DOMAINS


def outbox_records(cursor):
    """A ledger-less `SentRecord` per `mail_outbox` row, whatever its state.

    The row is committed before the SMTP call, so one in `sending` or `failed` may well have left: its
    Message-ID must read as an own send. `thread` is the draft id, the thread of the `sent_records`
    entry of the same draft, so the two never make a header match ambiguous.
    """
    cursor.execute('select draft_id, message_id from mail_outbox order by draft_id')
    records = []
    for row in _dicts(cursor):
        message_id = (row['message_id'] or '').strip()
        if message_id:
            records.append(SentRecord(thread=row['draft_id'], message_id=message_id, to=[]))
    return records


def own_and_sent_records(conn):
    with conn.cursor(row_factory=tuple_row) as reading:
        return sent_records(reading) + outbox_records(reading)


def recipient_persons(cursor, addresses):
    """The people whose `email` contact points match the recipients of one message, as a set of ids.

    `recipientPersons` of bin/soc.mjs: a free-mail recipient matches on the full address, any other on
    its domain (every contact point there). Any contact point status counts.
    """
    full = []
    domains = []
    for address in addresses:
        domain = domain_of(address)
        if domain is not None and not is_free_mail_domain(domain):
            domains.append(domain)
        else:
            full.append(address)
    cursor.execute(
        """
        select distinct cp.person from contact_points cp
         where cp.channel = 'email'
           and (lower(cp.address) = any(%s::text[])
                or lower(substring(cp.address from '@([^@]*)$')) = any(%s::text[]))
        """,
        (full, domains),
    )
    return {row['person'] for row in _dicts(cursor)}


def _hold_reason(cursor, line):
    """Why a hand line cannot be filed, or None when it can. Resolves a `address` line to `line['person']`."""
    cursor.execute('select 1 as found from channels where name = %s', (line['network'],))
    if not cursor.fetchall():
        return 'no such network %s' % line['network']
    if 'person' in line:
        cursor.execute('select 1 as found from people where id = %s', (line['person'],))
        if not cursor.fetchall():
            return 'no such person %s' % line['person']
        return None
    cursor.execute(
        'select person from contact_points where channel = %s and lower(address) = lower(%s)',
        (line['network'], line['address']),
    )
    rows = _dicts(cursor)
    if not rows:
        return 'no contact point for %s address %s' % (line['network'], line['address'])
    line['person'] = rows[0]['person']
    return None


def file_hand_lines(cursor, lines, messages):
    """File each `hand_lines` line as an out interaction, or hold it; return `(filed, held)` counts.

    `filed` counts rows newly stored (a line already stored is not counted). A line that cannot be
    filed goes to `mail_held` (kind `sent`, reason naming the cause), never dropped and never a
    failure; `messages` maps a line id to the report message it came from.
    """
    filed = 0
    held = 0
    for line in lines:
        reason = _hold_reason(cursor, line)
        if reason is not None:
            message = messages.get(line['id']) or {}
            cursor.execute(
                """
                insert into mail_held (id, kind, message_id, from_addr, subject, text, ts, reason, bounced, permanent)
                values (%s, 'sent', %s, NULL, %s, %s, %s, %s, NULL, NULL)
                on conflict (id) do nothing
                """,
                (line['id'], message.get('message_id'), message.get('subject'), line['text'], line['ts'], reason),
            )
            held += cursor.rowcount
            continue
        cursor.execute(
            OUTBOUND_INSERT,
            (line['id'], line['ts'], line['network'], line['person'], line['text']),
        )
        filed += cursor.rowcount
    return filed, held


def flag_unrecorded(cursor, lines):
    """Flag each `unrecorded_lines` line as `soc unrecorded --file` does; return a dict of counts.

    `already_known`: the id is an interaction, or the Message-ID is a draft's `sent_url`.
    `no_contact_point`: no recipient matches a person, so nothing is stored. Otherwise one row in
    `unrecorded_sends`, `candidate_person` set only when exactly one person matches.
    """
    counts = {'flagged': 0, 'already_known': 0, 'already_flagged': 0, 'no_contact_point': 0}
    for line in lines:
        cursor.execute(
            'select 1 as found from interactions where id = %s '
            'union all select 1 from drafts where sent_url = %s limit 1',
            (line['id'], mail_sent_url(line['message_id'])),
        )
        if cursor.fetchall():
            counts['already_known'] += 1
            continue
        persons = recipient_persons(cursor, line['to'])
        if not persons:
            counts['no_contact_point'] += 1
            continue
        candidate = next(iter(persons)) if len(persons) == 1 else None
        cursor.execute(
            """
            insert into unrecorded_sends (id, message_id, to_addrs, subject, text, ts, candidate_person)
            values (%s, %s, %s, %s, %s, %s, %s)
            on conflict (id) do nothing
            """,
            (line['id'], line['message_id'], list(line['to']), line['subject'], line['text'], line['ts'], candidate),
        )
        counts['flagged' if cursor.rowcount else 'already_flagged'] += 1
    return counts


def _write_batch(conn, report, sent, mailbox, folder):
    """File, hold, flag and advance the cursor, in one transaction. Returns a dict of counts."""
    lines, _skipped = hand_lines(report, sent)
    flagged_lines = unrecorded_lines(report, sent)
    by_id = {}
    for message in report['messages']:
        if message['message_id']:
            by_id.setdefault(hand_id(message['message_id']), message)
    with conn.transaction():
        cursor = conn.cursor(row_factory=tuple_row)
        filed, held = file_hand_lines(cursor, lines, by_id)
        counts = flag_unrecorded(cursor, flagged_lines)
        cursor.execute(
            """
            insert into mail_cursors (mailbox, folder, uidvalidity, after_uid, last_pass_at, last_status, last_error)
            values (%s, %s, %s, %s, now(), 'ok', NULL)
            on conflict (mailbox, folder) do update
              set uidvalidity = excluded.uidvalidity, after_uid = excluded.after_uid,
                  last_pass_at = now(), last_status = 'ok', last_error = NULL
            """,
            (mailbox, folder, report['uidvalidity'], report['after_uid']),
        )
    considered = {line['id'] for line in lines} | {line['id'] for line in flagged_lines}
    own_sends = sum(1 for message in report['messages'] if message['own_send'])
    omitted = sum(
        1 for message in report['messages']
        if not message['own_send']
        and not (message['message_id'] and hand_id(message['message_id']) in considered)
    )
    counts.update(filed=filed, held=held, own_sends=own_sends, omitted=omitted)
    return counts


COUNT_KEYS = ('filed', 'held', 'flagged', 'already_known', 'already_flagged', 'no_contact_point', 'own_sends', 'omitted')


def run_sent_pass_for_base(
    conn, environ=None, *, fetch_fn=fetch_new, now=None, limit=BATCH_LIMIT, max_batches=MAX_BATCHES
):
    """Run one Sent-folder pass on `conn` (an autocommit psycopg connection) and return a result dict.

    `{'status': ..., 'filed': n, 'held': n, 'flagged': n, 'already_known': n, 'already_flagged': n,
    'no_contact_point': n, 'own_sends': n, 'omitted': n, 'batches': n}` plus `'error'` when the pass
    stopped on one. `filed` counts hand-sent messages stored as out interactions, `held` those kept in
    `mail_held` because they could not be filed, `flagged` rows new in `unrecorded_sends`;
    `own_sends` are messages Scout sent itself and `omitted` the other messages neither a filed line
    nor a flagged one covers (no Date, no Message-ID, no text where one is needed, no To address).
    `now` is accepted for symmetry with `run_inbox_pass` and unused: a hand-sent row carries the message's own Date.
    `status` is also what lands in `mail_cursors.last_status`, with the statuses of the inbox pass
    (ok, not_configured, needs_start, config_error, uidvalidity_changed, fetch_error, error). An
    exception from the database write is recorded as `error` and raised, with the cursor where it was.
    """
    environ = os.environ if environ is None else environ
    result = {'status': OK, 'batches': 0}
    result.update({key: 0 for key in COUNT_KEYS})

    def finish(mailbox, folder, status, error=None):
        _record_status(conn, mailbox, folder, status, error)
        result['status'] = status
        if error:
            result['error'] = error
            log.warning('sent pass %s: %s', status, error)
        return result

    try:
        imap_settings = read_settings(environ, 'SCOUT_IMAP_')
        host = (imap_settings.get('SCOUT_IMAP_HOST') or '').strip()
        if not host:
            return finish('', '', NOT_CONFIGURED)
        config = load_imap_config(environ)
        start_settings = read_settings(environ, START_SINCE_ENV)
    except ConfigError as error:
        return finish('', '', CONFIG_ERROR, str(error))
    mailbox, folder = mailbox_key(config), config.sent_mailbox
    try:
        sent_config(config)
    except SentMailboxRefused as error:
        return finish(mailbox, REFUSED_FOLDER, CONFIG_ERROR, str(error))

    cursor_state = _read_cursor(conn, mailbox, folder)
    since = None
    if cursor_state is None:
        text = (start_settings.get(START_SINCE_ENV) or '').strip()
        if not text:
            return finish(
                mailbox, folder, NEEDS_START,
                '%s is not set: nothing is fetched until it names the first day to read (YYYY-MM-DD)' % START_SINCE_ENV,
            )
        since = _parse_since(text)
        if since is None:
            return finish(mailbox, folder, CONFIG_ERROR, '%s must be a date written YYYY-MM-DD (UTC)' % START_SINCE_ENV)

    for _ in range(max_batches):
        sent = own_and_sent_records(conn)
        uidvalidity, after_uid = cursor_state if cursor_state else (None, 0)
        try:
            report = run_sent_pass(
                config, sent, after_uid=after_uid, uidvalidity=uidvalidity, limit=limit,
                fetch_fn=fetch_fn, since=since,
            )
        except SentMailboxRefused as error:
            return finish(mailbox, REFUSED_FOLDER, CONFIG_ERROR, str(error))
        except UidValidityMismatch as error:
            return finish(mailbox, folder, UIDVALIDITY_CHANGED, str(error))
        except FetchError as error:
            return finish(mailbox, folder, FETCH_ERROR, str(error))
        try:
            counts = _write_batch(conn, report, sent, mailbox, folder)
        except Exception as error:
            _record_status(conn, mailbox, folder, ERROR, '%s: %s' % (type(error).__name__, str(error)[:500]))
            raise
        result['batches'] += 1
        for key in COUNT_KEYS:
            result[key] += counts[key]
        cursor_state = (report['uidvalidity'], report['after_uid'])
        since = None
        if len(report['messages']) < limit:
            break
    return result
