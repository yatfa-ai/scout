"""The owner's decisions on mail the native passes left waiting: six guarded transitions, and the send switch.

`mailflow.sent` flags a hand-sent message no draft accounts for in `unrecorded_sends`, and
`mailflow.inbox` / `mailflow.sent` keep what they could not file in `mail_held`. These functions
are the web twins of `soc unrecorded confirm|dismiss` in `bin/soc.mjs`, which remain the
behavioural reference, plus the two held-mail decisions (dismiss, and filing a held reply onto a
person, the web twin of what `soc inbound` does with a reply line). The tables are the passes'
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
  With a `draft` (the message IS the send of an approved draft that nobody marked sent) it instead
  locks that draft (`for update`) in the same transaction and refuses (nothing written) unless it is
  `approved`, an `email` draft, targeted at the resolved person and without a `mail_outbox` row (that
  is the "it went out" door below). It then does what `mailflow.send.record_sent` does, with the
  message's own facts: the draft `sent` (`sent_url = mid:<Message-ID>`, `sent_at` the row's `ts`, which
  the Sent pass stores as UTC `YYYY-MM-DD HH:MM`), the `ledger` row (`at` = `ts`) and the out-interaction
  `em-<YYYYMMDD of ts>-d<draft>` carrying `draft_id`, and NOT the loose out-interaction above; then the
  row is `filed`. Because `sent_url` is set, the Sent pass's `already_known` check holds on later passes
  and the send pass's hand-out no longer offers the draft.
* `dismiss_unrecorded` is one UPDATE guarded by `status = 'flagged'`; it stamps `decided_at`.
* `dismiss_held` is one UPDATE guarded by `status = 'held'`. `mail_held` has no `decided_at`. The row
  stays, so the passes' `on conflict (id) do nothing` never holds the same message again.
* `confirm_held_reply` files a held REPLY onto a person the owner names. ONE transaction: it locks the
  row (`for update`), refuses unless it is `held`, and unless it is a `reply` with a Message-ID and
  a non-empty text (an auto-reply, a bounce, an empty reply and a message without a Message-ID stay
  dismiss-only). The person is the posted one, else the single person whose `email` contact point
  address equals the sender's address exactly (a hint only: the inbox pass itself never matches by
  address), else the owner must name one; an unknown person is refused. An optional draft id
  resolves to that draft's earliest out-interaction (`mailflow.inbox.OUT_INTERACTION`), which
  becomes `in_reply_to` and whose campaign the reply inherits, exactly as the pass files a matched
  reply; without a draft both stay NULL. It then inserts ONE in-interaction with the
  `mailflow.inbox.INBOUND_INSERT` statement under the held row's own id (so the pass's own
  `on conflict (id) do nothing` and this insert never produce two rows) and marks the row `filed`.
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

* `pause_mail_send` / `resume_mail_send` are the owner's runtime stop for the send pass
  (`mailflow.send`), stored in the one-row table `mail_send_pause` (no row = not paused;
  `SCOUT_MAIL_SEND_ENABLED` stays the install-level master and is not read here). `pause_mail_send`
  is ONE upsert that writes only when the row is absent or not paused: it stores the stripped
  reason (blank is NULL) and the database's now(); pausing when already paused is a refusal that
  keeps the first reason and stamp (the rule of `social.queue.pause_addon`). `resume_mail_send` is
  ONE UPDATE guarded by `paused = true` that clears the reason and the stamp; resuming when not
  paused is a refusal. A message the pass already claimed in `mail_outbox` is untouched by either.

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

# The row `mailflow.inbox.INBOUND_INSERT` writes and the lookup `mailflow.inbox.OUT_INTERACTION`
# makes, repeated here for the same reason (the pass lives in `mailflow.inbox`, which pulls the IMAP
# reader into the web process). `tests/test_queue_mail.py` pins both strings equal.
INBOUND_INSERT = """
insert into interactions (id, ts, network, direction, kind, person, post_url, in_reply_to, text, note, addon, campaign_id)
values (%s, %s, %s, 'in', %s, %s, %s, %s, %s, %s, NULL, (select p.campaign_id from interactions p where p.id = %s::text))
on conflict (id) do nothing
"""

OUT_INTERACTION = """
select i.id from interactions i
 where i.draft_id = %s and i.direction = 'out'
 order by i.ts, i.id limit 1
"""

# Which held rows the owner may file onto a person, with the row's alias spelled `h`: only a reply
# that carries a Message-ID and a text (the pass's own `no thread` / `ambiguous thread` /
# `no out-interaction` holds). `social.mail_figures` and `confirm_held_reply` share it.
HELD_REPLY_ELIGIBLE_SQL = (
    "(h.kind = 'reply' and coalesce(btrim(h.message_id), '') <> '' and coalesce(h.text, '') <> '')"
)
# The persons whose `email` contact point address equals the sender's exactly (any contact point
# status). `(channel, lower(address))` is unique, so there is at most one.
HELD_CANDIDATES_SQL = (
    "select distinct cp.person from contact_points cp "
    "where cp.channel = 'email' and lower(cp.address) = lower(h.from_addr) order by cp.person"
)


# The approved email drafts that may be the send behind an unrecorded row of `candidate_person`
# (with the row's alias spelled `u`): approved, an email draft, targeted at that person and without a
# `mail_outbox` row. `social.mail_figures` uses it for the hint, capped at `CANDIDATE_DRAFT_LIMIT` per
# row; `_confirm_as_draft` applies the same conditions to the draft the owner names.
CANDIDATE_DRAFT_LIMIT = 5
CANDIDATE_DRAFTS_SQL = (
    "select d.id from drafts d "
    "where d.status = 'approved' and d.network = 'email' and d.target_person = u.candidate_person "
    "and not exists (select 1 from mail_outbox o where o.draft_id = d.id) "
    f"order by d.approved_at, d.id limit {CANDIDATE_DRAFT_LIMIT}"
)

# `unrecorded_sends.ts` as `mailflow.sent` stores it: the Date header in UTC, minute resolution.
_UNRECORDED_TS = '%Y-%m-%d %H:%M'


def _confirm_as_draft(cursor, draft_text, person, row_id, ts, message_id):
    """The `draft` arm of `confirm_unrecorded`: `record_sent` with the message's own facts.

    Runs inside the caller's transaction; returns the refusal sentence, or None when it wrote.
    """
    key = _draft_key(draft_text)
    if key is None:
        return f'no such draft {draft_text} (nothing was written)'
    try:
        sent_at = datetime.strptime(ts, _UNRECORDED_TS).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return f'unrecorded send {row_id} has no usable date: nothing was written'
    cursor.execute(
        """select status, network, kind, target_person, target_url, target_note, body, campaign_id
             from drafts where id = %s for update""",
        (key,),
    )
    draft = cursor.fetchone()
    if draft is None:
        return f'no such draft {draft_text} (nothing was written)'
    status, network, kind, target_person, target_url, target_note, body, campaign_id = draft
    if status != 'approved':
        return f'draft {key} is {status}, not approved: nothing was written'
    if network != 'email':
        return f'draft {key} is a {network} draft, not an email: nothing was written'
    if target_person != person:
        return f'draft {key} is not addressed to {person}: nothing was written'
    cursor.execute('select 1 from mail_outbox where draft_id = %s', (key,))
    if cursor.fetchone() is not None:
        return (
            f'draft {key} has an outbox row: settle it in the outbox card with "It went out" '
            f'(nothing was written)'
        )
    url = _sent_url(message_id)
    interaction_id = '%s-%s-d%s' % (network[:2], ts[:10].replace('-', ''), key)
    cursor.execute(
        "update drafts set status = 'sent', sent_at = %s, sent_url = %s where id = %s",
        (sent_at, url, key),
    )
    cursor.execute(
        'insert into ledger (at, network, topic, url, outcome, addon) values (%s, %s, %s, %s, NULL, NULL)',
        (ts, network, (target_note or body)[:140], url),
    )
    cursor.execute(
        """
        insert into interactions (id, ts, network, direction, kind, person, post_url, parent_url, text, draft_id, addon, campaign_id)
        values (%s, %s, %s, 'out', %s, %s, %s, %s, %s, %s, NULL, %s) on conflict (id) do nothing
        """,
        (interaction_id, ts, network, kind, person, url, target_url, body, key, campaign_id),
    )
    return None


def confirm_unrecorded(row_id, person=None, draft=None):
    """File the flagged unrecorded send `row_id` as an out-interaction with `person`.

    With `draft` (an id), record the send against that approved draft instead (see the module docstring).
    """
    person = (person or '').strip() or None
    draft_text = str(draft or '').strip()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            'select status, candidate_person, ts, text, message_id from unrecorded_sends where id = %s for update',
            (row_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return f'no unrecorded send {row_id}'
        status, candidate, ts, text, message_id = row
        if status != 'flagged':
            return f'unrecorded send {row_id} is {status}, not flagged: nothing was written'
        person = person or candidate
        if person is None:
            return 'this send has no candidate person: name the person (nothing was written)'
        cursor.execute('select 1 from people where id = %s', (person,))
        if cursor.fetchone() is None:
            return f'no such person {person} (nothing was written)'
        if draft_text:
            refusal = _confirm_as_draft(cursor, draft_text, person, row_id, ts, message_id)
            if refusal is not None:
                return refusal
        else:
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


def confirm_held_reply(row_id, person=None, draft=None, now=None):
    """File the held reply `row_id` as an in-interaction with `person`, optionally threaded on `draft`.

    `now` is the process clock that stamps `ts` when the held row has none (as the pass does); tests
    pass a fixed one.
    """
    person = (person or '').strip() or None
    draft_text = str(draft or '').strip()
    with transaction.atomic(), connection.cursor() as cursor:
        cursor.execute(
            f"""select h.status, {HELD_REPLY_ELIGIBLE_SQL}, h.message_id, h.text, h.ts,
                       array({HELD_CANDIDATES_SQL})
                  from mail_held h where h.id = %s for update""",
            (row_id,),
        )
        row = cursor.fetchone()
        if row is None:
            return f'no held message {row_id}'
        status, eligible, _message_id, text, ts, candidates = row
        if status != 'held':
            return f'held message {row_id} is {status}, not held: nothing was written'
        if not eligible:
            return f'held message {row_id} is not a reply with a Message-ID and a text: dismiss it (nothing was written)'
        if person is None and len(candidates) == 1:
            person = candidates[0]
        if person is None:
            return 'no single person has the sender address: name the person (nothing was written)'
        cursor.execute('select 1 from people where id = %s', (person,))
        if cursor.fetchone() is None:
            return f'no such person {person} (nothing was written)'
        out_id = None
        if draft_text:
            key = _draft_key(draft_text)
            if key is None:
                return f'no such draft {draft_text} (nothing was written)'
            cursor.execute('select 1 from drafts where id = %s', (key,))
            if cursor.fetchone() is None:
                return f'no such draft {draft_text} (nothing was written)'
            cursor.execute(OUT_INTERACTION, (key,))
            found = cursor.fetchone()
            if found is None:
                return f'draft {key} has no outgoing email filed yet: nothing was written'
            out_id = found[0]
        stamp = ts or (now or datetime.now(timezone.utc)).astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')
        cursor.execute(
            INBOUND_INSERT, (row_id, stamp, 'email', 'reply', person, None, out_id, text, None, out_id)
        )
        cursor.execute("update mail_held set status = 'filed' where id = %s", (row_id,))
    return None


def pause_mail_send(reason=None):
    """Pause the send pass, storing `reason` (blank is NULL) and the stamp; refuse when already paused."""
    with connection.cursor() as cursor:
        cursor.execute(
            """insert into mail_send_pause (id, paused, reason, paused_at)
               values (true, true, %s, now())
               on conflict (id) do update
                  set paused = true, reason = excluded.reason, paused_at = excluded.paused_at
                where mail_send_pause.paused = false""",
            ((reason or '').strip() or None,),
        )
        return None if cursor.rowcount == 1 else 'sending is already paused: nothing was written'


def resume_mail_send():
    """Resume the send pass, clearing the reason and the stamp; refuse when it is not paused."""
    with connection.cursor() as cursor:
        cursor.execute(
            """update mail_send_pause set paused = false, reason = NULL, paused_at = NULL
                where id and paused""",
        )
        return None if cursor.rowcount == 1 else 'sending is not paused: nothing was written'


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
