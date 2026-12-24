"""The figures of `/queue/mail/`: what the native mail passes left in their own tables.

`mail_cursors`, `mail_outbox`, `mail_held`, `unrecorded_sends` and `mail_send_pause` are the passes' bookkeeping
(`mailflow.inbox`, `mailflow.send`, `mailflow.sent`), not records, so none of them is a Django
model (`tests/test_models_unmanaged.py` pins the exact set of `social` models, and
`mail_cursors` has a composite key Django cannot model). This module reads them with plain SQL
and writes nothing; the owner's decisions on those rows live in `social.mail_queue`.

Six statements however many rows there are: the cursors, the outbox counts by state, the
`sending` / `failed` outbox rows (each with `settleable`: whether the owner may confirm or release
it now, decided on the database clock in the same statement, see `social.mail_queue`), the held mail
(each with `eligible`: whether it is a reply the owner may file onto a person, and `candidates`: the
persons whose `email` contact point address equals the sender's exactly, a hint only) and the
flagged unrecorded sends (each with `candidate_drafts`: up to `CANDIDATE_DRAFT_LIMIT` approved email drafts of
the candidate person with no outbox row, a hint for the draft field of Confirm, read in the same statement) and the send pass's pause (`mail_send_pause`, one row at most: `send_pause` is
`{paused, reason, paused_at}` while sending is paused, else None, which covers both no row and a resumed
one). The held,
outbox and unrecorded lists are capped at `LIST_LIMIT` rows each, and `count(*) over ()` rides the
same statement so the page can say how many more there are without a second query.

Everything is returned raw: truncation and escaping belong to the view and the template
(`social.admin._preview` truncates; Django's autoescape escapes), so nothing here is marked safe.
"""

from django.db import connection

from .mail_queue import (
    CANDIDATE_DRAFTS_SQL,
    HELD_CANDIDATES_SQL,
    HELD_REPLY_ELIGIBLE_SQL,
    OUTBOX_SENDING_MIN_AGE_MINUTES,
    OUTBOX_SETTLEABLE_SQL,
)

LIST_LIMIT = 50

# One sentence per outbox state on what it means for the owner, from the `mailflow.send` docstring.
OUTBOX_STATE_MEANING = {
    'sending': (
        'The row was written before the SMTP call. A row that stays here means the message may or '
        'may not have left (the pass died between the call and recording it). It is held for you '
        'and never retried: check the Sent folder before doing anything with that draft.'
    ),
    'failed': (
        'The delivery ended ambiguously and the message may have been accepted. It is held for '
        'you and never retried: check the Sent folder first.'
    ),
    'sent': 'Delivered and recorded; only counted here.',
}
OUTBOX_STATES = ('sending', 'failed', 'sent')


def _rows(cursor, sql):
    cursor.execute(sql)
    names = [column.name for column in cursor.description]
    return [dict(zip(names, row)) for row in cursor.fetchall()]


def mail_figures():
    with connection.cursor() as cursor:
        passes = _rows(
            cursor,
            """select mailbox, folder, uidvalidity, after_uid, last_pass_at, last_status, last_error
                 from mail_cursors order by mailbox, folder""",
        )
        counts = {row['state']: row['n'] for row in _rows(
            cursor, 'select state, count(*) as n from mail_outbox group by state'
        )}
        outbox = _rows(
            cursor,
            f"""select o.draft_id, o.message_id, o.state, o.updated_at, o.error,
                        {OUTBOX_SETTLEABLE_SQL} as settleable,
                        o.updated_at + make_interval(mins => {OUTBOX_SENDING_MIN_AGE_MINUTES}) as settleable_at
                  from mail_outbox o where o.state in ('sending', 'failed')
                 order by o.updated_at desc, o.draft_id limit {LIST_LIMIT}""",
        )
        held = _rows(
            cursor,
            f"""select h.id, h.kind, h.from_addr, h.subject, h.reason, h.bounced, h.permanent, h.ts,
                        {HELD_REPLY_ELIGIBLE_SQL} as eligible,
                        array({HELD_CANDIDATES_SQL}) as candidates,
                        count(*) over () as total
                  from mail_held h where h.status = 'held'
                 order by h.created_at desc, h.id limit {LIST_LIMIT}""",
        )
        unrecorded = _rows(
            cursor,
            f"""select u.id, u.to_addrs, u.subject, u.ts, u.candidate_person,
                        array({CANDIDATE_DRAFTS_SQL}) as candidate_drafts,
                        count(*) over () as total
                  from unrecorded_sends u where u.status = 'flagged'
                 order by u.created_at desc, u.id limit {LIST_LIMIT}""",
        )
        pause = _rows(cursor, 'select paused, reason, paused_at from mail_send_pause where paused')
    return {
        'send_pause': pause[0] if pause else None,
        'passes': passes,
        'outbox_counts': [(state, counts.get(state, 0)) for state in OUTBOX_STATES],
        'outbox_meaning': [(state, OUTBOX_STATE_MEANING[state]) for state in ('sending', 'failed')],
        'outbox': outbox,
        'outbox_min_age_minutes': OUTBOX_SENDING_MIN_AGE_MINUTES,
        'outbox_more': max(counts.get('sending', 0) + counts.get('failed', 0) - len(outbox), 0),
        'held': held,
        'held_more': max((held[0]['total'] if held else 0) - len(held), 0),
        'unrecorded': unrecorded,
        'unrecorded_more': max((unrecorded[0]['total'] if unrecorded else 0) - len(unrecorded), 0),
    }
