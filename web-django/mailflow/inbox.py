"""One pass over the mailbox: read it with `scout_mail`, file the replies, hold the rest.

`run_inbox_pass(conn)` is what the scheduled `scout.mail.inbox` task runs. It reads the mailbox
read-only (`scout_mail.run_sync_pass`), matches each reply to a sent email draft by the Message-ID
headers (`In-Reply-To` / `References` against `drafts.sent_url`, never by address), files the
matched replies as inbound interactions with the same INSERT `soc inbound` runs, and keeps every
other reply, auto-reply and bounce in `mail_held` for a person to look at. Unrelated mail is not
kept. The tables are `schema.sql`'s (`mail_cursors`, `mail_held`, `interactions`).

The cursor: a pass starts from the `(uidvalidity, after_uid)` stored in `mail_cursors`. With no
cursor it reads nothing until the operator names a start date (`SCOUT_MAIL_START_SINCE`,
`YYYY-MM-DD`): the first real pass never starts at UID 0, which would read the whole history. A
changed UIDVALIDITY stops the pass and records the error; it never restarts from 0.

Transactions: the fetch is read-only and happens outside any transaction. What it returned is
written in ONE transaction (the filed replies, the held messages and the cursor), so a failed write
leaves the cursor where it was, and a rerun stores nothing twice (`on conflict (id) do nothing`
on both tables, ids derived from the Message-ID). A message is never passed over: the cursor moves
beyond it only together with the row that filed or held it.

Suppression: a permanent bounce (`report['suppress']`: only `permanent` bounces) also sets the
matching `email` contact point from `active` to `bounced`, in the same transaction as the held row
and the cursor, with the reason `soc bounced` uses. A delayed bounce does not. `bounced` and
`opted_out` contact points are left as they are, and an address with no contact point is not
created. The bounce is still held (`status = 'held'`): it is not marked filed.

The Sent folder is read by its own pass (`mailflow.sent`, the `scout.mail.sent` task). Held mail is
dismissed by the owner on `/queue/mail/` (`social.mail_queue`), and a held reply is filed there onto a
chosen person (`confirm_held_reply`: the `INBOUND_INSERT` below under the held row's own id, the row
then `filed`).
"""

import hashlib
import logging
import os
from datetime import datetime, timezone

from . import pathsetup  # noqa: F401  (scout_mail must be importable first)

from psycopg.rows import tuple_row

from scout_mail import (
    ConfigError,
    FetchError,
    SentRecord,
    UidValidityMismatch,
    fetch_new,
    load_imap_config,
    run_sync_pass,
)
from scout_mail.__main__ import _parse_since
from scout_mail.replies import reply_id, reply_lines
from scout_mail.transport import read_settings

log = logging.getLogger('mailflow')

START_SINCE_ENV = 'SCOUT_MAIL_START_SINCE'
BATCH_LIMIT = 100
# A pass keeps fetching while a whole batch came back, so a backlog drains in one pass; this bounds
# one pass (a worker slot) however large the mailbox is. The cursor is saved after every batch.
MAX_BATCHES = 20

OK = 'ok'
NOT_CONFIGURED = 'not_configured'
NEEDS_START = 'needs_start'
CONFIG_ERROR = 'config_error'
UIDVALIDITY_CHANGED = 'uidvalidity_changed'
FETCH_ERROR = 'fetch_error'
ERROR = 'error'

# `interactions` insert of an inbound reply: the shape of INBOUND_INSERT in bin/soc.mjs
# (addon NULL, campaign copied from the interaction replied to, in_reply_to the out-interaction).
INBOUND_INSERT = """
insert into interactions (id, ts, network, direction, kind, person, post_url, in_reply_to, text, note, addon, campaign_id)
values (%s, %s, %s, 'in', %s, %s, %s, %s, %s, %s, NULL, (select p.campaign_id from interactions p where p.id = %s::text))
on conflict (id) do nothing
"""

# The earliest (ts, id) out-interaction of a draft, as `resolveDraftReplies` in bin/soc.mjs picks it.
OUT_INTERACTION = """
select i.id from interactions i
 where i.draft_id = %s and i.direction = 'out'
 order by i.ts, i.id limit 1
"""


def _dicts(cursor):
    """Every remaining row of `cursor` as a dict, whatever row factory the caller's cursor has."""
    names = [column[0] for column in cursor.description]
    return [row if isinstance(row, dict) else dict(zip(names, row)) for row in cursor.fetchall()]


def message_id_of(sent_url):
    """The Message-ID header form (angle brackets) of a stored `drafts.sent_url`, `mid:<id without brackets>`.

    `soc mail-sent` stores the Message-ID without its brackets (`mailSentUrl` in bin/soc.mjs), while
    `inbound.classify` keeps the brackets of `In-Reply-To` / `References` as written, and
    `threads.match_thread` compares them exactly (after trimming whitespace). So the stored form is
    wrapped back here. None for a url that is not a `mid:` url or carries no id.
    """
    if not isinstance(sent_url, str) or not sent_url.startswith('mid:'):
        return None
    bare = sent_url[4:].strip().lstrip('<').rstrip('>').strip()
    return '<%s>' % bare if bare else None


def sent_records(cursor):
    """`SentRecord`s for the email drafts Scout sent: one per draft with `status = 'sent'` and a `mid:` sent_url.

    `to` is empty on purpose: a reply is matched by its Message-ID headers only, never by the
    sender's address (`threads.match_thread`'s address fallback needs a recipient to compare).
    `thread` is the draft id; `ledger` carries what `replies.reply_lines` turns into a filed
    reply: the network, the person the draft was for and the draft id.
    """
    cursor.execute(
        "select id, network, target_person, sent_url from drafts "
        "where status = 'sent' and network = 'email' and left(sent_url, 4) = 'mid:' order by id"
    )
    records = []
    for row in _dicts(cursor):
        message_id = message_id_of(row['sent_url'])
        if message_id is None:
            continue
        ledger = {'network': row['network'], 'draft': str(row['id'])}
        if row['target_person']:
            ledger['person'] = row['target_person']
        records.append(SentRecord(thread=row['id'], message_id=message_id, to=[], ledger=ledger))
    return records


def _minute(now):
    return now.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')


def file_replies(cursor, lines, now=None):
    """Store each `replies.reply_lines` line as an inbound interaction; return `(filed, unresolved)`.

    The out-interaction the reply answers is the earliest `(ts, id)` out row of the line's draft,
    and becomes the new row's `in_reply_to`; its campaign is copied. `person` comes from the line
    (the draft's target), `addon` stays NULL, and `draft_id` stays NULL on the in row: the draft is
    named only through `in_reply_to`, exactly as `soc inbound --draft` does. The id is the line's
    (`replies.reply_id`), so a rerun, or an add-on filing the same message through `soc inbound`,
    inserts nothing twice. `filed` lists the ids now stored (new or already there); `unresolved`
    lists the lines whose draft has no out-interaction, which are not stored.
    """
    now = now or datetime.now(timezone.utc)
    filed = []
    unresolved = []
    for line in lines:
        try:
            draft = int(line['draft'])
        except (KeyError, TypeError, ValueError):
            unresolved.append(line)
            continue
        cursor.execute(OUT_INTERACTION, (draft,))
        found = cursor.fetchone()
        out_id = None if found is None else (found['id'] if isinstance(found, dict) else found[0])
        if out_id is None:
            unresolved.append(line)
            continue
        cursor.execute(
            INBOUND_INSERT,
            (
                line['id'],
                line.get('ts') or _minute(now),
                line['network'],
                line.get('kind', 'reply'),
                line.get('person'),
                line.get('url'),
                out_id,
                line['text'],
                None,
                out_id,
            ),
        )
        filed.append(line['id'])
    return filed, unresolved


def mailbox_key(config):
    """`user@host`: the `mail_cursors.mailbox` of a configuration."""
    return '%s@%s' % (config.user, config.host)


def _record_status(conn, mailbox, folder, status, error=None):
    """Note how a pass ended without touching the cursor's `uidvalidity` / `after_uid`."""
    conn.execute(
        """
        insert into mail_cursors (mailbox, folder, last_pass_at, last_status, last_error)
        values (%s, %s, now(), %s, %s)
        on conflict (mailbox, folder) do update
          set last_pass_at = now(), last_status = excluded.last_status, last_error = excluded.last_error
        """,
        (mailbox, folder, status, error),
    )


def _read_cursor(conn, mailbox, folder):
    with conn.cursor(row_factory=tuple_row) as reading:
        reading.execute(
            'select uidvalidity, after_uid from mail_cursors where mailbox = %s and folder = %s',
            (mailbox, folder),
        )
        row = reading.fetchone()
    if row is None or row[0] is None or row[1] is None:
        return None
    return int(row[0]), int(row[1])


def _held_id(message, mailbox, folder, uidvalidity):
    if message['message_id']:
        return reply_id(message['message_id'])
    basis = '%s|%s|%s|%s' % (mailbox, folder, uidvalidity, message['uid'])
    return 'mail-nomid-' + hashlib.sha256(basis.encode('utf-8')).hexdigest()[:16]


def _held_reason(message):
    kind = message['kind']
    if kind == 'reply':
        if message['thread'] is None:
            return 'ambiguous thread' if message['how'] == 'ambiguous' else 'no thread'
        if not message['text']:
            return 'empty text'
        if not message['message_id']:
            return 'no message id'
        return 'no out-interaction'
    return '%s: %s' % (kind.replace('_', '-'), message['reason'])


SUPPRESS_REASON = 'permanent bounce recorded by scout_mail sync'


def suppress_bounced(cursor, addresses, reason=SUPPRESS_REASON):
    """Set the `email` contact points of `addresses` from `active` to `bounced`; return how many moved.

    The semantics of `soc bounced` (`commands.bounced` in bin/soc.mjs): the row is found on
    `(channel, lower(address))` and locked, an `active` one becomes `bounced` with `reason`, a
    `bounced` or `opted_out` one is untouched (its reason is not overwritten), and an address with
    no contact point is not created. Runs on the caller's cursor, so it is part of the caller's
    transaction.
    """
    moved = 0
    for address in sorted({(a or '').strip().lower() for a in addresses} - {''}):
        cursor.execute(
            "select id, status from contact_points where channel = 'email' and lower(address) = %s for update",
            (address,),
        )
        for row in _dicts(cursor):
            if row['status'] != 'active':
                continue
            cursor.execute(
                "update contact_points set status = 'bounced', status_reason = %s where id = %s",
                (reason, row['id']),
            )
            moved += cursor.rowcount
    return moved


def _write_batch(conn, report, sent, mailbox, folder, now):
    """File, hold, suppress and advance the cursor, in one transaction. Returns `(filed, held, suppressed)` counts."""
    lines, _skipped = reply_lines(report, sent)
    with conn.transaction():
        cursor = conn.cursor(row_factory=tuple_row)
        filed_ids, _unresolved = file_replies(cursor, lines, now)
        filed = set(filed_ids)
        held = 0
        for message in report['messages']:
            if message['kind'] == 'unrelated':
                continue
            message_id = message['message_id']
            if message['kind'] == 'reply' and message_id and reply_id(message_id) in filed:
                continue
            cursor.execute(
                """
                insert into mail_held (id, kind, message_id, from_addr, subject, text, ts, reason, bounced, permanent)
                values (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                on conflict (id) do nothing
                """,
                (
                    _held_id(message, mailbox, folder, report['uidvalidity']),
                    message['kind'],
                    message_id,
                    message['from_addr'],
                    message['subject'],
                    message['text'],
                    message['date'],
                    _held_reason(message),
                    list(message['bounced']),
                    message['permanent'],
                ),
            )
            held += cursor.rowcount
        suppressed = suppress_bounced(cursor, report['suppress'])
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
    return len(filed), held, suppressed


def run_inbox_pass(conn, environ=None, *, fetch_fn=fetch_new, now=None, limit=BATCH_LIMIT, max_batches=MAX_BATCHES):
    """Run one inbox pass on `conn` (an autocommit psycopg connection) and return a result dict.

    `{'status': ..., 'filed': n, 'held': n, 'suppressed': n, 'batches': n}` (`suppressed`: contact
    points moved to `bounced` by permanent bounces) plus `'error'` when the pass stopped on
    one. `status` is also what lands in `mail_cursors.last_status`: ok, not_configured (no
    SCOUT_IMAP_HOST: the pass is quiet and keeps the row `('', '')`), needs_start (no cursor and
    no SCOUT_MAIL_START_SINCE: nothing is fetched), config_error, uidvalidity_changed, fetch_error
    (message scrubbed of the password and token). An exception from the database write is recorded
    as `error` and raised, with the cursor where it was.
    """
    environ = os.environ if environ is None else environ
    now = now or datetime.now(timezone.utc)
    result = {'status': OK, 'filed': 0, 'held': 0, 'suppressed': 0, 'batches': 0}

    def finish(mailbox, folder, status, error=None):
        _record_status(conn, mailbox, folder, status, error)
        result['status'] = status
        if error:
            result['error'] = error
            log.warning('inbox pass %s: %s', status, error)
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
    mailbox, folder = mailbox_key(config), config.mailbox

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
        with conn.cursor(row_factory=tuple_row) as reading:
            sent = sent_records(reading)
        uidvalidity, after_uid = cursor_state if cursor_state else (None, 0)
        try:
            report = run_sync_pass(
                config, sent, after_uid=after_uid, uidvalidity=uidvalidity, limit=limit,
                fetch_fn=fetch_fn, since=since,
            )
        except UidValidityMismatch as error:
            return finish(mailbox, folder, UIDVALIDITY_CHANGED, str(error))
        except FetchError as error:
            return finish(mailbox, folder, FETCH_ERROR, str(error))
        try:
            filed, held, suppressed = _write_batch(conn, report, sent, mailbox, folder, now)
        except Exception as error:
            _record_status(conn, mailbox, folder, ERROR, '%s: %s' % (type(error).__name__, str(error)[:500]))
            raise
        result['batches'] += 1
        result['filed'] += filed
        result['held'] += held
        result['suppressed'] += suppressed
        cursor_state = (report['uidvalidity'], report['after_uid'])
        since = None
        if len(report['messages']) < limit:
            break
    return result
