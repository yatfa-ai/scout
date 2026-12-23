"""The owner's decisions on mail the native passes left waiting: five guarded transitions.

`mailflow.sent` flags a hand-sent message no draft accounts for in `unrecorded_sends`, and
`mailflow.inbox` / `mailflow.sent` keep what they could not file in `mail_held`. These functions
are the web twins of `soc unrecorded confirm|dismiss` in `bin/soc.mjs`, which remain the
behavioural reference, plus the held-mail dismissal that has no CLI verb. The tables are the passes'
own bookkeeping and deliberately not Django models (`tests/test_models_unmanaged.py` pins the model
set), so everything here is raw SQL.

Each function returns `None` when it wrote, or the sentence the view shows the owner when it
refused (and then nothing was written):

* `confirm_unrecorded` runs in ONE transaction: it locks the row (`for update`), refuses unless it is
  `flagged`, resolves the person (the posted one, else `candidate_person`; never a guess, so with
  several matching persons, where the candidate is NULL, the owner must name one), refuses an
  unknown person, files ONE out-interaction carrying the row's own id with the
  `mailflow.sent.OUTBOUND_INSERT` statement (so the pass's own `on conflict (id) do nothing` and this
  insert never produce two rows), and marks the row `filed`.
* `dismiss_unrecorded` is one UPDATE guarded by `status = 'flagged'`; it stamps `decided_at`.
* `dismiss_held` is one UPDATE guarded by `status = 'held'`. `mail_held` has no `decided_at`. The row
  stays, so the passes' `on conflict (id) do nothing` never holds the same message again.
* `outbox_confirm_sent` ("it went out") settles a `sending` / `failed` `mail_outbox` row of the
  send pass (`mailflow.send`) the owner has seen in the Sent folder. ONE transaction: it locks the
  outbox row (`for update`), refuses unless it is `sending` or `failed` (and, for `sending`, older
  than `OUTBOX_SENDING_MIN_AGE_MINUTES`), locks the draft, refuses unless it is still `approved`,
  then does what `mailflow.send.record_sent` does with the row's own Message-ID: the draft `sent`
  (`sent_url = mid:<id>`), the `ledger` row, the out-interaction (`on conflict (id) do nothing`) and
  `mail_outbox.state = 'sent'`, `error = NULL`. The SQL is copied, not imported (`mailflow.send`
  pulls `scout_mail` into the web process); `tests/test_queue_mail.py` runs both writers over
  identical drafts and compares every column they wrote.
* `outbox_release` ("it did not go out") is one DELETE of the row, guarded by `state in
  ('sending','failed')` and, for `sending`, by the age below. The draft stays `approved`, so the next
  send pass offers it again and sends it under a NEW Message-ID: if the first letter did leave, the
  recipient gets two. The owner checks the Sent folder first.

Young `sending` rows. A `sending` row is legitimately live while a pass has an SMTP call in flight
(`scout_mail.transport.DEFAULT_TIMEOUT` of 30 s, plus the SMTP token command up to 30 s, for up to 25
sends of one pass), and that pass will record the send itself. Settling it from here would make the
pass record it a second time (a second ledger row) or re-send it. So both doors refuse a `sending`
row whose `updated_at` is younger than `OUTBOX_SENDING_MIN_AGE_MINUTES` (30: well beyond one slow
send, short enough for the owner to act the same hour). A `failed` row is settled at once: the pass
that wrote it has finished. Ages are measured on the DATABASE clock.
"""

import re
from datetime import datetime, timezone

from django.db import connection, transaction

from .queue import NO_CHANGE

# A `sending` outbox row younger than this may belong to a live send pass (see the module docstring).
OUTBOX_SENDING_MIN_AGE_MINUTES = 30
# The SQL predicate both doors and `social.mail_figures` use, with the row's alias spelled `o`.
# `%s` is not used: the constant is an int, formatted in.
OUTBOX_SETTLEABLE_SQL = (
    f"(o.state = 'failed' or (o.state = 'sending' and "
    f"o.updated_at <= now() - make_interval(mins => {OUTBOX_SENDING_MIN_AGE_MINUTES})))"
)

# The row `mailflow.sent.OUTBOUND_INSERT` writes, repeated here because importing `mailflow.sent`
# pulls the IMAP reader (`scout_mail`) into the web process. `tests/test_queue_mail.py` pins the two
# strings equal.
OUTBOUND_INSERT = """
insert into interactions (id, ts, network, direction, kind, person, post_url, text, note, addon, campaign_id)
values (%s, %s, %s, 'out', 'dm', %s, NULL, %s, NULL, NULL, NULL)
on conflict (id) do nothing
"""


def confirm_unrecorded(row_id, person=None):
    """File the flagged unrecorded send `row_id` as an out-interaction with `person`."""
    person = (person or '').strip() or None
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            'select status, candidate_person, ts, text from unrecorded_sends where id = %s for update',
            (row_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return f'no unrecorded send {row_id}'
        status, candidate, ts, text = row
        if status != 'flagged':
            return f'unrecorded send {row_id} is {status}, not flagged: nothing was written'
        person = person or candidate
        if person is None:
            return 'this send has no candidate person: name the person (nothing was written)'
        cursor.execute('select 1 from people where id = %s', (person,))
        if cursor.fetchone() is None:
            return f'no such person {person} (nothing was written)'
        cursor.execute(OUTBOUND_INSERT, (row_id, ts, 'email', person, text or ''))
        cursor.execute(
            "update unrecorded_sends set status = 'filed', decided_at = now() where id = %s",
            (row_id,),
        )
    return None


def _guarded(sql, row_id):
    with connection.cursor() as cursor:
        cursor.execute(sql, (row_id,))
        return None if cursor.rowcount == 1 else NO_CHANGE


def dismiss_unrecorded(row_id):
    """Dismiss the flagged unrecorded send `row_id`; refuse a row that is not `flagged`."""
    return _guarded(
        """update unrecorded_sends set status = 'dismissed', decided_at = now()
            where id = %s and status = 'flagged'""",
        row_id,
    )


def dismiss_held(row_id):
    """Dismiss the held message `row_id`; refuse a row that is not `held`."""
    return _guarded(
        "update mail_held set status = 'dismissed' where id = %s and status = 'held'",
        row_id,
    )


_DRAFT_KEY = re.compile(r'^[0-9]{1,18}$')


def _draft_key(draft_id):
    text = str(draft_id).strip()
    return int(text) if _DRAFT_KEY.match(text) else None


def _unsettleable(cursor, draft_id, what):
    """The sentence for a row the guarded statement did not touch (read only: nothing is written)."""
    cursor.execute(
        f"""select o.state, o.state = 'sending' and not {OUTBOX_SETTLEABLE_SQL}
              from mail_outbox o where o.draft_id = %s""",
        (draft_id,),
    )
    row = cursor.fetchone()
    if row is None:
        return f'no outbox row for draft {draft_id}: nothing was written'
    state, young = row
    if young:
        return (
            f'the send of draft {draft_id} started less than {OUTBOX_SENDING_MIN_AGE_MINUTES} minutes '
            f'ago and may still be in flight: {what} later (nothing was written)'
        )
    return f'the outbox row of draft {draft_id} is {state}, not sending or failed: nothing was written'


def outbox_confirm_sent(draft_id, now=None):
    """Record the send of draft `draft_id` that went out but was not recorded: `record_sent` by hand.

    `now` is the process clock that stamps the ledger row and the out-interaction (and its id),
    as in `mailflow.send.record_sent`; tests pass a fixed one.
    """
    key = _draft_key(draft_id)
    if key is None:
        return f'no outbox row for draft {draft_id}: nothing was written'
    now = now or datetime.now(timezone.utc)
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"""select o.message_id from mail_outbox o
                 where o.draft_id = %s and {OUTBOX_SETTLEABLE_SQL} for update""",
            (key,),
        )
        row = cursor.fetchone()
        if row is None:
            return _unsettleable(cursor, key, 'confirm it')
        message_id = row[0]
        cursor.execute(
            """select status, network, kind, target_person, target_url, target_note, body, campaign_id
                 from drafts where id = %s for update""",
            (key,),
        )
        draft = cursor.fetchone()
        if draft is None or draft[0] != 'approved':
            status = 'missing' if draft is None else draft[0]
            return f'draft {key} is {status}, not approved: nothing was written'
        _, network, kind, person, target_url, target_note, body, campaign_id = draft
        url = _sent_url(message_id)
        stamp = now.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')
        interaction_id = '%s-%s-d%s' % (network[:2], stamp[:10].replace('-', ''), key)
        cursor.execute(
            "update drafts set status = 'sent', sent_at = now(), sent_url = %s where id = %s",
            (url, key),
        )
        cursor.execute(
            'insert into ledger (at, network, topic, url, outcome, addon) values (%s, %s, %s, %s, NULL, NULL)',
            (stamp, network, (target_note or body)[:140], url),
        )
        cursor.execute(
            """
            insert into interactions (id, ts, network, direction, kind, person, post_url, parent_url, text, draft_id, addon, campaign_id)
            values (%s, %s, %s, 'out', %s, %s, %s, %s, %s, %s, NULL, %s) on conflict (id) do nothing
            """,
            (interaction_id, stamp, network, kind, person, url, target_url, body, key, campaign_id),
        )
        cursor.execute(
            "update mail_outbox set state = 'sent', updated_at = now(), error = NULL where draft_id = %s",
            (key,),
        )
    return None


def _sent_url(message_id):
    """`mailflow.send.mail_sent_url`: `mid:` + the Message-ID without its angle brackets."""
    text = message_id.strip()
    if text.startswith('<'):
        text = text[1:]
    if text.endswith('>'):
        text = text[:-1]
    return 'mid:' + text


def outbox_release(draft_id):
    """Delete the `sending` / `failed` outbox row of `draft_id` so the next pass offers the draft again."""
    key = _draft_key(draft_id)
    if key is None:
        return f'no outbox row for draft {draft_id}: nothing was written'
    with connection.cursor() as cursor:
        cursor.execute(f'delete from mail_outbox o where o.draft_id = %s and {OUTBOX_SETTLEABLE_SQL}', (key,))
        if cursor.rowcount == 1:
            return None
        return _unsettleable(cursor, key, 'release it')
