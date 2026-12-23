"""The owner's decisions on mail the native passes left waiting: three guarded transitions.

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
"""

from django.db import connection, transaction

from .queue import NO_CHANGE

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
