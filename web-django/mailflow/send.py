"""One send pass: mail the approved email drafts the hand-out serves, each at most once.

`run_mail_send_pass(conn)` is what the scheduled `scout.mail.send` task runs. It is OFF unless
`SCOUT_MAIL_SEND_ENABLED=true`: with the switch off the pass reports `disabled` and reads no SMTP
configuration (nor the database). With it on, the owner's pause switch is read next (below), and
`SCOUT_MAIL_FROM` and `SCOUT_MAIL_SUBJECT` (one sender
and one subject for every send, the interim form of `soc mail-batch --from/--subject`) and the SMTP
settings of `scout_mail.load_config` (`SCOUT_SMTP_*`, including `SCOUT_SMTP_TOKEN_COMMAND`) are
required; a missing one is a `config_error` and nothing is sent.

Pause. `SCOUT_MAIL_SEND_ENABLED` is the install-level master switch, off by default; on top of it
the owner has a runtime lever on `/queue/mail/` (Pause / Resume, `social.mail_queue`), stored in the
one-row table `mail_send_pause` (no row = not paused). The pass reads it right after the `enabled`
check (so `disabled` still reads no database) and before any SMTP configuration is loaded; while
paused it returns `{'status': 'paused'}` and sends nothing. It reads it again before every hand-out,
so a pause pressed while a pass runs stops the sends that remain (that pass then reports `paused`
with the counts it had reached). A message already claimed in `mail_outbox` is untouched: the pause
stops the NEXT send, it does not recall one in flight. It does not stop the inbox pass or the Sent pass.

Hand-out. `HANDOUT_SQL` is `handoutSql("r.network = 'email'")` of `bin/soc.mjs` ported to one
statement: an `approved` draft of an active campaign (or of none), inside the campaign's send
window (`social.send_window.SEND_WINDOW_OPEN_SQL`, not retyped), while its place in the campaign's
queue (`row_number() over (partition by campaign_id order by approved_at, id)`) is within the
effective daily cap (`campaign_cap.cap_now`'s ramp, in SQL) minus the sends of the last 24 hours,
and the campaign's minimum gap since its last send has passed. Elapsed time is the DATABASE clock.
`tests/test_mail_send.py` runs `soc approved` and `soc mail-batch` over the same rows and compares.
It adds one exclusion on the outer select, like the `network` filter (so it never changes what the
cap counts): a draft that has a `mail_outbox` row is not offered again. The hand-out is read again
before every send, so the cap and the gap hold inside one pass too.

Recipient. Exactly one active `email` contact point of the draft's `target_person`. No target
person, a `post` or `thread` draft, no address or several addresses: the draft is skipped, counted
with its reason, and never guessed at. An address that is bounced or opted out is refused by
`scout_mail` (`SuppressedRecipient`) and skipped too, without an outbox row.

Once only. Before the SMTP call a transaction locks the draft `for update`, checks it is still
`approved` with the body that was read, and inserts the `mail_outbox` row (`sending`, with the
Message-ID) `on conflict do nothing`; it commits. Then `scout_mail.run_send_pass` delivers, and a
second transaction records the send exactly as `recordSent` of `bin/soc.mjs` does (the draft
`sent` with `sent_url = mid:<Message-ID without brackets>`, the `ledger` row, the out-interaction
`on conflict (id) do nothing`) together with `mail_outbox.state = 'sent'`. A crash between the two
leaves an approved draft that is never offered again and a `sending` row that the next pass
reports as `stuck`. A `DeliveryError` with `refused` set (every recipient refused, nothing
accepted) deletes the row so the draft can be tried again; any other `DeliveryError` is ambiguous:
the row becomes `failed` with the scrubbed text, is held for the owner and is not retried, and the
pass stops (the transport is not working).

Result: `{'status', 'sent', 'skipped': {reason: n}, 'failed', 'stuck'}`. Logs carry counts and
reasons only: never a body, an address, a password or a token.

Settling a `sending` or `failed` row is the owner's, on `/queue/mail/` (`social.mail_queue`:
"it went out" repeats `record_sent`, "it did not go out" deletes the row so the draft is offered again).

Not here (later slices): the subject and the sender taken from the draft, the campaign or a template.
"""

import dataclasses
import logging
import os
from datetime import datetime, timezone

from . import pathsetup  # noqa: F401  (scout_mail must be importable first)

from psycopg.rows import tuple_row
from social.send_window import SEND_WINDOW_OPEN_SQL

from scout_mail import (
    ConfigError,
    DeliveryError,
    deliver,
    load_config,
    run_send_pass,
)
from scout_mail.transport import fetch_token, read_settings

log = logging.getLogger('mailflow')

ENABLED_ENV = 'SCOUT_MAIL_SEND_ENABLED'
FROM_ENV = 'SCOUT_MAIL_FROM'
SUBJECT_ENV = 'SCOUT_MAIL_SUBJECT'
# One pass sends at most this many messages (a worker slot is bounded however large the queue is);
# the next pass continues.
MAX_SENDS_PER_PASS = 25
ERROR_LIMIT = 500

OK = 'ok'
DISABLED = 'disabled'
PAUSED = 'paused'
CONFIG_ERROR = 'config_error'
TOKEN_ERROR = 'token_error'
ERROR = 'error'

# `bin/soc.mjs#CAMPAIGN_PACE_SQL`, `CAMPAIGN_EFFECTIVE_CAP_SQL` and `handoutSql` (see there for the
# reasons of each predicate). The send window is `social.send_window.SEND_WINDOW_OPEN_SQL`.
_PACE_SQL = """select campaign_id,
         count(*) filter (where sent_at > now() - interval '24 hours')::int as sent_24h,
         max(sent_at) as last_sent_at,
         min(sent_at) as first_sent_at,
         floor(extract(epoch from (now() - max(sent_at))) / 60)::int as mins_since_last
    from drafts
   where status = 'sent' and campaign_id is not null
   group by campaign_id"""

_EFFECTIVE_CAP_SQL = """case when c.ramp_days is null then c.daily_cap
                                     else (c.daily_cap::bigint
                                           * least(greatest(1, coalesce(floor(extract(epoch from (now() - p.first_sent_at)) / 86400)::int + 1, 1)),
                                                   c.ramp_days)
                                           + c.ramp_days - 1) / c.ramp_days
                                end"""

_SEND_WINDOW_SQL = SEND_WINDOW_OPEN_SQL.format(
    tz='c.send_tz', from_hour='c.send_from_hour', until_hour='c.send_until_hour', days='c.send_days'
)

HANDOUT_KEYS = ('id', 'network', 'kind', 'target_person', 'target_url', 'target_note', 'body', 'campaign_id')

# `%s`: the draft ids this pass already took up (a bigint[]), so a skipped draft is not offered
# again within the pass.
HANDOUT_SQL = """
select {outer_keys}
  from (select {inner_keys},
               d.approved_at, c.daily_cap, c.min_gap_min, p.sent_24h, p.mins_since_last,
               {effective_cap} as effective_cap,
               row_number() over (partition by d.campaign_id order by d.approved_at, d.id) as rn
          from drafts d left join campaigns c on c.id = d.campaign_id
          left join ({pace}) p on p.campaign_id = d.campaign_id
         where d.status = 'approved' and (c.id is null or c.status = 'active')
           and {send_window}) r
 where (r.daily_cap is null or r.rn <= r.effective_cap - coalesce(r.sent_24h, 0))
   and (r.min_gap_min is null or r.mins_since_last is null or r.mins_since_last >= r.min_gap_min)
   and r.network = 'email'
   and not exists (select 1 from mail_outbox o where o.draft_id = r.id)
   and r.id <> all(%s::bigint[])
 order by r.approved_at, r.id
""".format(
    outer_keys=', '.join('r.' + key for key in HANDOUT_KEYS),
    inner_keys=', '.join('d.' + key for key in HANDOUT_KEYS),
    effective_cap=_EFFECTIVE_CAP_SQL,
    pace=_PACE_SQL,
    send_window=_SEND_WINDOW_SQL,
)

CONTACTS_SQL = (
    "select address from contact_points where channel = 'email' and status = 'active' and person = %s order by id"
)
SUPPRESSED_SQL = (
    "select lower(address) from contact_points where channel = 'email' and status in ('bounced', 'opted_out')"
)

SKIP_NO_TARGET = 'no_target_person'
SKIP_NOT_A_MESSAGE = 'not_a_message'
SKIP_NO_ADDRESS = 'no_email_contact'
SKIP_SEVERAL_ADDRESSES = 'several_email_contacts'
SKIP_SUPPRESSED = 'suppressed'
SKIP_REFUSED = 'refused'
SKIP_REFUSED_BY_SERVER = 'refused_by_server'
SKIP_CHANGED = 'changed'
SKIP_CLAIMED = 'already_taken'


class _Skip(Exception):
    """Raised inside the delivery step, before any socket is opened: the draft is not sent."""

    def __init__(self, reason):
        self.reason = reason
        super().__init__(reason)


def mail_sent_url(message_id):
    """`mid:` + the Message-ID without its angle brackets: `mailSentUrl` of `bin/soc.mjs`."""
    text = message_id.strip()
    if text.startswith('<'):
        text = text[1:]
    if text.endswith('>'):
        text = text[:-1]
    return 'mid:' + text


def _error_text(text):
    return ' '.join(str(text).split())[:ERROR_LIMIT]


def _dicts(cursor):
    names = [column[0] for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def handout(conn, exclude=()):
    """The approved email drafts the hand-out serves now, in hand-out order, as dicts of `HANDOUT_KEYS`."""
    with conn.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(HANDOUT_SQL, (list(exclude),))
        return _dicts(cursor)


def _settings(environ):
    """`(enabled, from, subject)` read from the environment and the env file, nothing else."""
    merged = read_settings(environ, 'SCOUT_MAIL_')

    def get(name):
        value = merged.get(name)
        return value.strip() if value and value.strip() else None

    return (get(ENABLED_ENV) or '').lower() == 'true', get(FROM_ENV), get(SUBJECT_ENV)


def is_paused(conn):
    """Whether the owner has paused sending (`mail_send_pause.paused`); no row means not paused."""
    with conn.cursor(row_factory=tuple_row) as cursor:
        cursor.execute('select paused from mail_send_pause')
        row = cursor.fetchone()
    return bool(row and row[0])


def _recipient(conn, draft):
    """`(address, None)` or `(None, skip reason)`: never a guess."""
    if draft['target_person'] is None:
        return None, SKIP_NO_TARGET
    if draft['kind'] in ('post', 'thread'):
        return None, SKIP_NOT_A_MESSAGE
    with conn.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(CONTACTS_SQL, (draft['target_person'],))
        addresses = [row[0] for row in cursor.fetchall()]
    if not addresses:
        return None, SKIP_NO_ADDRESS
    if len(addresses) > 1:
        return None, SKIP_SEVERAL_ADDRESSES
    return addresses[0], None


def _suppressed(conn):
    with conn.cursor(row_factory=tuple_row) as cursor:
        cursor.execute(SUPPRESSED_SQL)
        return frozenset(row[0] for row in cursor.fetchall())


def _claim(conn, draft, message_id):
    """Transaction 1: lock the draft, check it is still what was read, insert the `sending` row.

    Commits before the SMTP call. Raises `_Skip` when nothing was inserted.
    """
    with conn.transaction():
        with conn.cursor(row_factory=tuple_row) as cursor:
            cursor.execute('select status, body from drafts where id = %s for update', (draft['id'],))
            row = cursor.fetchone()
            if row is None or row[0] != 'approved' or row[1] != draft['body']:
                raise _Skip(SKIP_CHANGED)
            cursor.execute(
                "insert into mail_outbox (draft_id, message_id, state) values (%s, %s, 'sending') "
                'on conflict (draft_id) do nothing',
                (draft['id'], message_id),
            )
            if cursor.rowcount != 1:
                raise _Skip(SKIP_CLAIMED)


def record_sent(conn, draft, message_id, now=None):
    """Transaction 2: `recordSent` of `bin/soc.mjs` plus `mail_outbox.state = 'sent'`.

    `draft` is the hand-out row. The minute stamp of the ledger row and of the out-interaction (and
    of its id) is the process clock in UTC, as `soc sent` stamps it; `drafts.sent_at` is the
    database's now(). Returns the interaction id.
    """
    now = now or datetime.now(timezone.utc)
    url = mail_sent_url(message_id)
    stamp = now.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')
    interaction_id = '%s-%s-d%s' % (draft['network'][:2], stamp[:10].replace('-', ''), draft['id'])
    with conn.transaction():
        with conn.cursor(row_factory=tuple_row) as cursor:
            cursor.execute(
                "update drafts set status = 'sent', sent_at = now(), sent_url = %s where id = %s",
                (url, draft['id']),
            )
            cursor.execute(
                'insert into ledger (at, network, topic, url, outcome, addon) values (%s, %s, %s, %s, NULL, NULL)',
                (stamp, draft['network'], (draft['target_note'] or draft['body'])[:140], url),
            )
            cursor.execute(
                """
                insert into interactions (id, ts, network, direction, kind, person, post_url, parent_url, text, draft_id, addon, campaign_id)
                values (%s, %s, %s, 'out', %s, %s, %s, %s, %s, %s, NULL, %s) on conflict (id) do nothing
                """,
                (
                    interaction_id, stamp, draft['network'], draft['kind'], draft['target_person'], url,
                    draft['target_url'], draft['body'], draft['id'], draft['campaign_id'],
                ),
            )
            cursor.execute(
                "update mail_outbox set state = 'sent', updated_at = now(), error = NULL where draft_id = %s",
                (draft['id'],),
            )
    return interaction_id


def _release(conn, draft_id):
    """Delete the `sending` row of a draft the server refused outright, so it can be offered again."""
    conn.execute("delete from mail_outbox where draft_id = %s and state = 'sending'", (draft_id,))


def _mark_failed(conn, draft_id, text):
    conn.execute(
        "update mail_outbox set state = 'failed', updated_at = now(), error = %s where draft_id = %s",
        (_error_text(text), draft_id),
    )


def _stuck(conn):
    with conn.cursor(row_factory=tuple_row) as cursor:
        cursor.execute("select count(*) from mail_outbox where state = 'sending'")
        return int(cursor.fetchone()[0])


def run_mail_send_pass(
    conn, environ=None, *, deliver_fn=deliver, now=None, max_sends=MAX_SENDS_PER_PASS, sender=run_send_pass
):
    """Run one send pass on `conn` (an autocommit psycopg connection) and return a result dict.

    `{'status', 'sent', 'skipped': {reason: n}, 'failed', 'stuck'}`. `status` is `disabled` (the
    switch is off: only `status` is returned, nothing was read), `paused` (the owner's pause switch
    is on: nothing was sent; when it was pressed mid-pass, the counts so far are kept), `config_error` (plus `error`, a
    text that names variables only), `token_error` (SCOUT_SMTP_TOKEN_COMMAND failed before a send;
    plus `error`), `error` (the database failed after a message may have left; plus `error`, the
    exception class only) or `ok`. `stuck` counts the `sending` rows left by earlier passes, plus
    one for each send of this pass that was delivered and could not be recorded.
    """
    environ = os.environ if environ is None else environ
    try:
        enabled, from_address, subject = _settings(environ)
    except ConfigError as error:
        return {'status': CONFIG_ERROR, 'error': str(error)}
    if not enabled:
        return {'status': DISABLED}
    if is_paused(conn):
        log.info('send pass paused: sending is paused by the owner')
        return {'status': PAUSED}
    missing = [name for name, value in ((FROM_ENV, from_address), (SUBJECT_ENV, subject)) if not value]
    if missing:
        return {'status': CONFIG_ERROR, 'error': '%s must be set when %s is true' % (' and '.join(missing), ENABLED_ENV)}
    try:
        config = load_config(environ)
    except ConfigError as error:
        return {'status': CONFIG_ERROR, 'error': str(error)}

    config_for_attempt = None
    if config.token_command is not None:
        # Called by run_send_pass before the delivery attempt of each item: one fresh token per send.
        def config_for_attempt(attempt):
            return dataclasses.replace(config, token=fetch_token(config))

    result = {'status': OK, 'sent': 0, 'skipped': {}, 'failed': 0, 'stuck': _stuck(conn)}

    def skip(reason):
        result['skipped'][reason] = result['skipped'].get(reason, 0) + 1

    attempted = []
    while result['sent'] < max_sends:
        if is_paused(conn):
            result['status'] = PAUSED
            break
        rows = handout(conn, attempted)
        if not rows:
            break
        draft = rows[0]
        attempted.append(draft['id'])
        address, reason = _recipient(conn, draft)
        if reason:
            skip(reason)
            continue

        held = {'claimed': False, 'refused': None}

        def claiming_deliver(message, send_config, suppressed=()):
            _claim(conn, draft, str(message['Message-ID']))
            held['claimed'] = True
            try:
                return deliver_fn(message, send_config, suppressed=suppressed)
            except DeliveryError as error:
                held['refused'] = error.refused
                raise

        recorded = []

        def on_sent(record):
            recorded.append(record['message_id'])
            record_sent(conn, draft, record['message_id'], now)

        item = {
            'id': str(draft['id']), 'approved': True, 'thread': str(draft['id']),
            'spec': {'from': from_address, 'to': [address], 'subject': subject, 'body_text': draft['body']},
        }
        try:
            outcome = sender(
                [item], config, send=True, suppressed=_suppressed(conn), deliver_fn=claiming_deliver,
                on_sent=on_sent, config_for_attempt=config_for_attempt,
            )[0]
        except _Skip as stop:
            skip(stop.reason)
            continue
        except Exception as error:
            # Delivered or not, the database could not be written; a claimed draft stays `sending`.
            log.error('send pass stopped: %s', type(error).__name__)
            result['status'] = ERROR
            result['error'] = type(error).__name__
            if recorded:
                result['stuck'] += 1
            break
        status = outcome['status']
        if status == 'sent':
            result['sent'] += 1
        elif status == 'refused':
            if held['claimed']:
                _release(conn, draft['id'])
            skip(SKIP_SUPPRESSED if outcome['detail'].startswith('suppressed recipient') else SKIP_REFUSED)
        elif status == 'failed':
            if held['refused']:
                _release(conn, draft['id'])
                skip(SKIP_REFUSED_BY_SERVER)
            else:
                _mark_failed(conn, draft['id'], outcome['detail'])
                result['failed'] += 1
                break
        else:
            # deferred: SCOUT_SMTP_TOKEN_COMMAND could not give a token; nothing was attempted.
            result['status'] = TOKEN_ERROR
            result['error'] = outcome['detail']
            break
    log.info(
        'send pass %s: sent=%d skipped=%s failed=%d stuck=%d',
        result['status'], result['sent'], result['skipped'], result['failed'], result['stuck'],
    )
    return result
