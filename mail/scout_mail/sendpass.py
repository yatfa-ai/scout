"""A send pass over a batch of approved items (stdlib only, no database).

Slice 7 of the email channel. `run_send_pass` composes `build_message`, the suppression check and
`transport.deliver` into one pass over a list of items and returns a per-item report. It is a DRY
RUN unless `send=True`: without it no socket is opened and `config` is not needed.

Item contract (a dict, normally loaded from JSON):

    {"id": str | int, "approved": true, "spec": <build_message spec>, "thread": str | int,
     "ledger": {"network": str, "person": str, "draft": str, "url": str}}

or, to build many messages from one template (slice 10):

    {"id": ..., "approved": true, "template": <spec with {{field}} placeholders>,
     "fields": {"first_name": "Ann"}, "to": "ann@example.test" | [...], "thread": ...}

An item carries EITHER `spec` OR `template`, never both and never neither. `fields` is optional
(default `{}`): a JSON object whose keys match `[a-z][a-z0-9_]*` and whose values are strings.
`to` (a string or a list) is the recipient and is then not allowed in the template itself. The
template is filled by `template.fill_spec`, and the result goes through the same `build_message`
and suppression path as a `spec`. A missing field or a malformed placeholder refuses that item
only; the detail names field names or the malformed token, never a field value. `approved` stays
the literal `true` per item and is the CALLER'S attestation that the template was approved: this
package reads no ledger and cannot check it.

`id` is required, a non-empty string or an integer (not a boolean), and unique in the batch.
`approved` must be the literal JSON `true`: missing, "true" and 1 are refused and nothing is built.
`thread` is optional, the caller's thread key for `on_sent` (same scalar rule as `id`; default: the
item's `id`). A bad `thread` refuses the item; the detail names the key, never its content.
`ledger` is optional (slice 20): an object of strings, keys limited to `network` (required when
`ledger` is present), `person`, `draft` and `url`, none empty. Any other key, a non-string value or an
empty one refuses the item (`threads.check_ledger`; the detail names the key, never the value). It
is copied unchanged into the `on_sent` record, which is how `sync --replies-out` later knows which
ledger network, person and draft a reply belongs to. This package never judges the values.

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
injectable `sleep`. `initial_wait_seconds` (slice 15, the caller's number: what is left of a minimum gap
since an earlier pass) is slept once through the same `sleep`, immediately before the first
`deliver_fn` call, so it is never slept in a dry run or when no item reaches delivery; a first item
that `deliver_fn` itself refuses as suppressed has already cost the wait, and the next item does not
pay it again. The first `DeliveryError` stops the pass and defers every later vetted item.
Suppression is `check_recipients` (the dry-run and pre-send check) and `deliver(suppressed=)`.

`on_sent(record)` is an optional callback, called as soon as `deliver_fn` returns for a sent item
(before the next item is touched and before the min-gap sleep) with `{"thread", "message_id",
"to"}` (plus `"ledger"` when the item carried one), `to` being the To and Cc addresses (`suppress.recipient_addresses`). That is the record
`python3 -m scout_mail sync --sent` reads. It is never called for a dry run, a refused, failed or
deferred item. The result list is unchanged. If `on_sent` raises, the exception propagates and the
pass stops: the message already left, so the caller must treat that as "sent, not recorded".

`on_delivered(message)` is an optional second callback (CLI: `send --append-sent`, which files the
Sent copy). It is called for each real send AFTER `on_sent` (the sent record is saved first) and
BEFORE the min-gap sleep, with the exact `EmailMessage` that was delivered, and never for a dry
run, a refused, failed or deferred item. A failure of `on_delivered` never un-sends and never stops
the pass: the pass catches it, the item stays `sent`, and the result gains `sent_copy`, `"filed"`
or `"failed: <text>"`. The `sent_copy` key exists ONLY when `on_delivered` was supplied, so a pass
without it returns exactly `{id, status, message_id, detail}`. The callback must not put message
content in its exception text.

`config_for_attempt(attempt)` is an optional callback (CLI: `SCOUT_SMTP_TOKEN_COMMAND`, `send --chunk N`) that
returns the config the next `chunk` delivery attempts use. It is called before the first real delivery
attempt of each chunk of `chunk` attempts (the attempts 1, 1 + chunk, 1 + 2 * chunk, ..., the argument being the
1-based attempt number), AFTER the `min_gap_seconds` sleep and the initial wait, so the value it returns is as fresh
as the moment the message leaves. The config it returns is what `deliver_fn` gets for that chunk. An attempt a
suppression refused before any connection does not use up a place in its chunk. When it raises
`DeliveryError` nothing is attempted from that item on: that item and every later vetted item are `deferred`
with the error's text as the detail (so the text must not hold a secret), and the earlier sends stand
(they were already passed to `on_sent`). Without it (the default) the pass is exactly what it was.
"""

import time

from .message import MessageError, build_message
from .suppress import SuppressedRecipient, check_recipients, recipient_addresses
from .template import FIELD_NAME, TemplateError, fill_spec
from .threads import check_ledger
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
    """Return (id, message, None, thread, ledger) for a sendable item, or (id, None, refusal detail, None, None)."""
    if not isinstance(item, dict):
        return None, None, 'the item must be a JSON object', None, None
    item_id = _scalar_id(item.get('id'))
    if item_id is None:
        return None, None, 'the item needs an id that is a non-empty string or an integer', None, None
    if item.get('approved') is not True:
        return item_id, None, 'not approved: approved must be the literal true', None, None
    thread = item_id
    if 'thread' in item:
        thread = _scalar_id(item['thread'])
        if thread is None:
            return item_id, None, 'thread must be a non-empty string or an integer', None, None
    ledger = None
    if 'ledger' in item:
        try:
            ledger = check_ledger(item['ledger'])
        except ValueError as error:
            return item_id, None, str(error), None, None
    if 'spec' in item and 'template' in item:
        return item_id, None, 'give a spec or a template, not both', None, None
    if 'spec' not in item and 'template' not in item:
        return item_id, None, 'the item needs a spec or a template', None, None
    try:
        spec = item['spec'] if 'spec' in item else _template_spec(item)
        message = build_message(spec)
        check_recipients(message, suppressed)
    except SuppressedRecipient as error:
        return item_id, None, str(error), None, None
    except TemplateError as error:
        return item_id, None, 'template refused: %s' % error, None, None
    except MessageError as error:
        return item_id, None, 'message refused: %s' % error, None, None
    return item_id, message, None, thread, ledger


def _template_spec(item):
    """The spec of a template item: its template filled from `fields`, with the item's `to`."""
    template = item['template']
    if not isinstance(template, dict):
        raise TemplateError('the template must be a JSON object')
    fields = item.get('fields', {})
    if not isinstance(fields, dict):
        raise TemplateError('fields must be a JSON object')
    if not all(isinstance(k, str) and FIELD_NAME.fullmatch(k) for k in fields):
        raise TemplateError('fields keys must match [a-z][a-z0-9_]*')
    if not all(isinstance(v, str) for v in fields.values()):
        raise TemplateError('fields values must be strings')
    if 'to' in item:
        if 'to' in template:
            raise TemplateError('to is given by both the item and the template: ambiguous')
        template = dict(template, to=item['to'])
    return fill_spec(template, fields)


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
    initial_wait_seconds=0,
    deliver_fn=deliver,
    sleep=time.sleep,
    on_sent=None,
    on_delivered=None,
    limit_detail=None,
    config_for_attempt=None,
    chunk=1,
):
    """Run one pass over `items` and return a list of result dicts, one per item, in order.

    `limit_detail` (a string) replaces the default 'over the per-pass limit of N' detail of an item
    deferred by `limit`, for a caller whose `limit` is a quota balance rather than a per-pass number.

    Raises `ConfigError` before any item is touched when `send` is true and `config` is None, and
    `ValueError` for a negative or non-integer `limit` or a negative `min_gap_seconds` or `initial_wait_seconds`,
    or a `chunk` that is not a positive integer.
    """
    if isinstance(chunk, bool) or not isinstance(chunk, int) or chunk < 1:
        raise ValueError('chunk must be a positive integer')
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ValueError('limit must be a non-negative integer')
    if isinstance(min_gap_seconds, bool) or not isinstance(min_gap_seconds, (int, float)) or min_gap_seconds < 0:
        raise ValueError('min_gap_seconds must be a non-negative number')
    if (
        isinstance(initial_wait_seconds, bool)
        or not isinstance(initial_wait_seconds, (int, float))
        or not initial_wait_seconds >= 0
    ):
        raise ValueError('initial_wait_seconds must be a non-negative number')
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
        item_id, message, refusal, thread, ledger = _vet(item, suppressed)
        if item_id is not None and counts.get(item_id, 0) > 1:
            message, refusal = None, 'duplicate id in the batch'
        vetted.append((item_id, message, refusal, thread, ledger))

    results = []
    attempts = 0
    stopped = False
    waited = False
    stop_detail = 'not attempted after a failed send'
    chunk_index = -1
    send_config = config
    for item_id, message, refusal, thread, ledger in vetted:
        if refusal is not None:
            results.append(_result(item_id, 'refused', detail=refusal))
            continue
        if stopped:
            results.append(_result(item_id, 'deferred', detail=stop_detail))
            continue
        if limit is not None and attempts >= limit:
            results.append(_result(item_id, 'deferred', detail=limit_detail or 'over the per-pass limit of %d' % limit))
            continue
        message_id = str(message['Message-ID'])
        attempts += 1
        if not send:
            results.append(_result(item_id, 'dry_run', message_id, 'built, not sent'))
            continue
        if attempts > 1 and min_gap_seconds > 0:
            sleep(min_gap_seconds)
        if not waited:
            waited = True
            if initial_wait_seconds > 0:
                sleep(initial_wait_seconds)
        if config_for_attempt is not None and (attempts - 1) // chunk != chunk_index:
            try:
                send_config = config_for_attempt(attempts)
            except DeliveryError as error:
                attempts -= 1
                stopped = True
                stop_detail = 'not attempted: %s' % error
                results.append(_result(item_id, 'deferred', detail=stop_detail))
                continue
            chunk_index = (attempts - 1) // chunk
        try:
            refused = deliver_fn(message, send_config, suppressed=suppressed)
        except SuppressedRecipient as error:
            attempts -= 1
            results.append(_result(item_id, 'refused', detail=str(error)))
        except DeliveryError as error:
            stopped = True
            results.append(_result(item_id, 'failed', message_id, str(error)))
        else:
            result = _result(item_id, 'sent', message_id, _refused_detail(refused))
            results.append(result)
            if on_sent is not None:
                record = {'thread': thread, 'message_id': message_id, 'to': recipient_addresses(message)}
                if ledger is not None:
                    record['ledger'] = ledger
                on_sent(record)
            if on_delivered is not None:
                try:
                    on_delivered(message)
                except Exception as error:
                    result['sent_copy'] = 'failed: %s' % ' '.join(str(error).split())
                else:
                    result['sent_copy'] = 'filed'
    return results
