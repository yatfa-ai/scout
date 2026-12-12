"""A send pass over a batch of approved items (stdlib only, no database).

Slice 7 of the email channel. `run_send_pass` composes `build_message`, the suppression check and
`transport.deliver` into one pass over a list of items and returns a per-item report. It is a DRY
RUN unless `send=True`: without it no socket is opened and `config` is not needed.

Item contract (a dict, normally loaded from JSON):

    {"id": str | int, "approved": true, "spec": <build_message spec>}

`id` is required, a non-empty string or an integer (not a boolean), and unique in the batch.
`approved` must be the literal JSON `true`: missing, "true" and 1 are refused and nothing is built.

Each result is `{id, status, message_id, detail}`:

    refused   not approved, bad or duplicate id, a spec `build_message` refuses, or a suppressed
              recipient. Nothing is sent. `detail` names addresses only, never message content.
    dry_run   built and checked, nothing sent (`send=False`).
    sent      accepted by the server. `detail` lists any recipients the server refused while
              accepting the rest ('' when none).
    failed    `DeliveryError` (its text is already password-scrubbed). The pass stops here.
    deferred  not attempted: over `limit`, or after a failed send.

Every item is vetted first, so a refused item is `refused` wherever it sits and never aborts the
others. `limit` bounds the real sends in a pass (the caller supplies the balance it read from the
campaign pace; this module knows no campaign rules). A dry run applies the same `limit`, so its
report predicts the real pass. `min_gap_seconds` sleeps between consecutive real sends through the
injectable `sleep`. The first `DeliveryError` stops the pass and defers every later vetted item.
Suppression is `check_recipients` (the dry-run and pre-send check) and `deliver(suppressed=)`.
"""

import time

from .message import MessageError, build_message
from .suppress import SuppressedRecipient, check_recipients
from .transport import ConfigError, DeliveryError, deliver

STATUSES = ('refused', 'dry_run', 'sent', 'failed', 'deferred')


def _result(item_id, status, message_id=None, detail=''):
    return {'id': item_id, 'status': status, 'message_id': message_id, 'detail': detail}


def _scalar_id(value):
    """The id as given when it is a usable scalar, else None (keeps the report JSON-safe)."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int) or (isinstance(value, str) and value):
        return value
    return None


def _vet(item, suppressed):
    """Return (id, message, None) for a sendable item, or (id, None, refusal detail)."""
    if not isinstance(item, dict):
        return None, None, 'the item must be a JSON object'
    item_id = _scalar_id(item.get('id'))
    if item_id is None:
        return None, None, 'the item needs an id that is a non-empty string or an integer'
    if item.get('approved') is not True:
        return item_id, None, 'not approved: approved must be the literal true'
    if 'spec' not in item:
        return item_id, None, 'the item needs a spec'
    try:
        message = build_message(item['spec'])
        check_recipients(message, suppressed)
    except SuppressedRecipient as error:
        return item_id, None, str(error)
    except MessageError as error:
        return item_id, None, 'message refused: %s' % error
    return item_id, message, None


def _refused_detail(refused):
    if not refused:
        return ''
    return 'recipients refused by the server: %s' % ', '.join(sorted(str(a) for a in refused))


def run_send_pass(
    items,
    config=None,
    *,
    send=False,
    suppressed=(),
    limit=None,
    min_gap_seconds=0,
    deliver_fn=deliver,
    sleep=time.sleep,
):
    """Run one pass over `items` and return a list of result dicts, one per item, in order.

    Raises `ConfigError` before any item is touched when `send` is true and `config` is None, and
    `ValueError` for a negative or non-integer `limit` or a negative `min_gap_seconds`.
    """
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ValueError('limit must be a non-negative integer')
    if isinstance(min_gap_seconds, bool) or not isinstance(min_gap_seconds, (int, float)) or min_gap_seconds < 0:
        raise ValueError('min_gap_seconds must be a non-negative number')
    if send and config is None:
        raise ConfigError('send=True needs an SMTP config')
    items = list(items)

    counts = {}
    for item in items:
        if isinstance(item, dict):
            key = _scalar_id(item.get('id'))
            if key is not None:
                counts[key] = counts.get(key, 0) + 1

    vetted = []
    for item in items:
        item_id, message, refusal = _vet(item, suppressed)
        if item_id is not None and counts.get(item_id, 0) > 1:
            message, refusal = None, 'duplicate id in the batch'
        vetted.append((item_id, message, refusal))

    results = []
    attempts = 0
    stopped = False
    for item_id, message, refusal in vetted:
        if refusal is not None:
            results.append(_result(item_id, 'refused', detail=refusal))
            continue
        if stopped:
            results.append(_result(item_id, 'deferred', detail='not attempted after a failed send'))
            continue
        if limit is not None and attempts >= limit:
            results.append(_result(item_id, 'deferred', detail='over the per-pass limit of %d' % limit))
            continue
        message_id = str(message['Message-ID'])
        attempts += 1
        if not send:
            results.append(_result(item_id, 'dry_run', message_id, 'built, not sent'))
            continue
        if attempts > 1 and min_gap_seconds > 0:
            sleep(min_gap_seconds)
        try:
            refused = deliver_fn(message, config, suppressed=suppressed)
        except SuppressedRecipient as error:
            attempts -= 1
            results.append(_result(item_id, 'refused', detail=str(error)))
        except DeliveryError as error:
            stopped = True
            results.append(_result(item_id, 'failed', message_id, str(error)))
        else:
            results.append(_result(item_id, 'sent', message_id, _refused_detail(refused)))
    return results
