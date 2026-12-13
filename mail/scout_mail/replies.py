"""Turn a sync report into `soc inbound --file` lines (pure, stdlib only, no database).

Slice 20 of the email channel. `reply_lines(report, sent)` takes the report `run_sync_pass`
returned and the `SentRecord`s the pass ran against, and returns one JSON-safe dict per matched
reply that can be stored, in the key set `soc inbound --file` reads (docs/add-ons.md):

    network, text, ts, kind, person, draft, url, id

`network`, `person`, `draft` and `url` come from the `ledger` of the matched thread's sent
records: the LAST record, in `sent` order, with that thread and a `ledger` (a thread shared by two
sends takes the newer send's ledger). Mail never picks the network vocabulary: the operator's
`ledger.network` is passed through and `soc inbound` (the database) is the only judge. `ts` is the
message's `date`, left out when there is none. `kind` is always `reply`. `id` is `mail-` plus the
first 16 hex digits of the sha256 of the Message-ID, so the same message is the same row on every
run and `soc inbound` stores it once. The quoted original is kept as received.

Written: `kind == "reply"` messages with a matched thread, a Message-ID, non-empty `text` and a
ledger. Deliberately not written: `auto_reply` (a stored inbound row would make the person read as
awaiting a reply), `bounce` (slice 17) and `unrelated`. Everything else is counted in `skipped`.
"""

import hashlib
import json

SKIP_REASONS = (
    ('not a reply', 'not_a_reply'),
    ('no thread', 'no_thread'),
    ('ambiguous thread', 'ambiguous'),
    ('no ledger', 'no_ledger'),
    ('empty text', 'empty_text'),
    ('no message id', 'no_message_id'),
)


def reply_id(message_id):
    """The stable row id of a message: `mail-` and the first 16 hex digits of sha256(message_id)."""
    return 'mail-' + hashlib.sha256(message_id.encode('utf-8')).hexdigest()[:16]


def _ledger_of(sent, thread):
    found = None
    for record in sent:
        if record.ledger and record.thread == thread:
            found = record.ledger
    return found


def reply_lines(report, sent):
    """Return `(lines, skipped)`: the lines to write and a dict counting each reason a message was left out."""
    sent = list(sent)
    lines = []
    seen = set()
    skipped = {key: 0 for _, key in SKIP_REASONS}
    for message in report['messages']:
        if message['kind'] != 'reply':
            skipped['not_a_reply'] += 1
            continue
        if message['thread'] is None:
            skipped['ambiguous' if message['how'] == 'ambiguous' else 'no_thread'] += 1
            continue
        ledger = _ledger_of(sent, message['thread'])
        if ledger is None:
            skipped['no_ledger'] += 1
            continue
        if not message['text']:
            skipped['empty_text'] += 1
            continue
        if not message['message_id']:
            skipped['no_message_id'] += 1
            continue
        row_id = reply_id(message['message_id'])
        if row_id in seen:
            continue
        seen.add(row_id)
        line = {'network': ledger['network'], 'text': message['text']}
        if message['date']:
            line['ts'] = message['date']
        line['kind'] = 'reply'
        for key in ('person', 'draft', 'url'):
            if key in ledger:
                line[key] = ledger[key]
        line['id'] = row_id
        lines.append(line)
    return lines, skipped


def skipped_summary(skipped):
    """`reason N, reason N` for the reasons that happened, or '' when nothing was left out."""
    return ', '.join('%s %d' % (label, skipped[key]) for label, key in SKIP_REASONS if skipped[key])


def held_ids(text):
    """The `id` of every JSONL line of `text` that is a JSON object carrying a string id."""
    ids = set()
    for line in text.splitlines():
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, dict) and isinstance(value.get('id'), str):
            ids.add(value['id'])
    return ids


def merge_lines(text, lines):
    """Return `(new text, appended lines)`: `text` kept as it is, plus the `lines` whose id it lacks."""
    known = held_ids(text)
    new = [line for line in lines if line['id'] not in known]
    if not new:
        return text, []
    if text and not text.endswith('\n'):
        text += '\n'
    return text + ''.join(json.dumps(line, ensure_ascii=False) + '\n' for line in new), new
