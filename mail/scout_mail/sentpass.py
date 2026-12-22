"""A pass over the Sent folder: fetch, match to a thread by header, emit `soc outbound --file` lines (stdlib only, no database).

Slice 6 of the email channel roadmap (the mailbox-to-base pair for what the owner sent BY HAND).
`syncpass.run_sync_pass` reads the inbound mailbox; this is its twin over `config.sent_mailbox`.
`sent.append_sent` stays the only writer of that folder: nothing here appends, flags or deletes. The
pass calls the existing `imap.fetch_new` on `dataclasses.replace(config, mailbox=config.sent_mailbox)`,
which selects it read-only (EXAMINE, BODY.PEEK).

`run_sent_pass` returns a plain report dict, the shape `syncpass` returns minus the bounce fields:

    {
      "uidvalidity": int,        # of the Sent folder
      "after_uid": int,          # the highest UID actually returned (the caller's value when nothing new)
      "messages": [{uid, kind, reason, message_id, to_addr, to_addrs, subject, text, date,
                    thread, how, candidates, own_send}],
    }

`to_addr` is the first To address, lowercased (None when the message has none); `to_addrs` is every To
address, lowercased, without repeats ([] when none). `own_send` is True
when the message's Message-ID equals a `--sent` journal entry's: a message `scout_mail send` sent
(copied into the folder by `--append-sent`, or filed there by the provider), which `soc mail-sent`
already recorded. Everything else about an entry reads as in `syncpass`.

`hand_lines(report, sent)` turns the report into `soc outbound --file` lines, one per message that is
filed, in the key set that door reads (docs/add-ons.md):

    network, person | address, text, ts, id

Only a message matched by HEADER (`In-Reply-To` or `References` equals a journal Message-ID) is
filed. An `address`, `bounce_original`, ambiguous or unmatched message is counted and never filed: on
a SENT message the address fallback would compare the owner's own From address, which is not the
contract (matching a hand-sent message by recipient address is a later slice's decision, owner
confirmed). `network` and `person` come from the LAST ledgered journal record of the matched thread
(`threads.LEDGER_KEYS`); a ledger without a person gives `address`, the message's first To address,
and `soc outbound --file` resolves it through contact points (it never invents a person). `ts` is the
Date header as UTC `YYYY-MM-DD HH:MM`: a message without a parseable Date is counted, never filed,
because the funnel's stage boundary reads that stamp and a default would misfile the touch. `id` is
`mailout-` and the first 16 hex digits of the sha256 of the Message-ID: the same message is the same
row on every run, and the prefix keeps these ids apart from the inbound `mail-` ids.
"""

import dataclasses
import hashlib
from email import policy
from email.parser import BytesParser
from email.utils import getaddresses

from .imap import UidValidityChanged, fetch_new
from .inbound import classify
from .sent import _same_mailbox
from .syncpass import UidValidityMismatch, _date_of, _text_of
from .threads import AMBIGUOUS, IN_REPLY_TO, REFERENCES, match_thread

SKIP_REASONS = (
    ('own send', 'own_send'),
    ('not a reply (no In-Reply-To or References, or automatic)', 'not_a_reply'),
    ('ambiguous thread', 'ambiguous'),
    ('no threading header match', 'no_thread'),
    ('matched by address only', 'address_only'),
    ('no ledger', 'no_ledger'),
    ('no recipient', 'no_recipient'),
    ('empty text', 'empty_text'),
    ('no date', 'no_date'),
    ('no message id', 'no_message_id'),
)

HEADER_MATCHES = (IN_REPLY_TO, REFERENCES)


class SentMailboxRefused(ValueError):
    """The Sent folder cannot be read as the Sent folder (it is the inbound mailbox)."""


def hand_id(message_id):
    """The stable row id of a sent message: `mailout-` and the first 16 hex digits of sha256(message_id)."""
    return 'mailout-' + hashlib.sha256(message_id.encode('utf-8')).hexdigest()[:16]


def _to_addr(raw):
    """The first To address of `raw`, lowercased; None when absent or unreadable."""
    try:
        msg = BytesParser(policy=policy.compat32).parsebytes(bytes(raw), headersonly=True)
        for _, address in getaddresses([str(value) for value in msg.get_all('To', [])]):
            address = address.strip().lower()
            if address:
                return address
    except Exception:
        return None
    return None


def _to_addrs(raw):
    """Every To address of `raw`, lowercased, in header order, without repeats; [] when absent or unreadable."""
    found = []
    try:
        msg = BytesParser(policy=policy.compat32).parsebytes(bytes(raw), headersonly=True)
        for _, address in getaddresses([str(value) for value in msg.get_all('To', [])]):
            address = address.strip().lower()
            if address and address not in found:
                found.append(address)
    except Exception:
        return []
    return found


def _entry(uid, inbound, match, own_send, raw):
    return {
        'uid': uid,
        'kind': inbound.kind,
        'reason': inbound.reason,
        'message_id': inbound.message_id,
        'to_addr': _to_addr(raw),
        'to_addrs': _to_addrs(raw),
        'subject': inbound.subject,
        'text': _text_of(raw),
        'date': _date_of(raw),
        'thread': match.thread,
        'how': match.how,
        'candidates': list(match.candidates),
        'own_send': own_send,
    }


def sent_config(config):
    """`config` pointed at the Sent folder. Raises `SentMailboxRefused` when that is the inbound mailbox."""
    if _same_mailbox(config.sent_mailbox, config.mailbox):
        raise SentMailboxRefused(
            'SCOUT_IMAP_SENT_MAILBOX %r is the mailbox sync reads for inbound mail: set a different Sent folder'
            % config.sent_mailbox
        )
    return dataclasses.replace(config, mailbox=config.sent_mailbox)


def run_sent_pass(
    config,
    sent,
    after_uid=0,
    uidvalidity=None,
    limit=100,
    *,
    fetch_fn=fetch_new,
    since=None,
):
    """Fetch the Sent folder's messages above `after_uid`, thread-match each, and return the report.

    Raises `SentMailboxRefused` (before any network call) when the Sent folder is the inbound mailbox,
    `UidValidityMismatch` (before anything is fetched) when `uidvalidity` is given and the server
    reports another, `FetchError` (password or token scrubbed) when the fetch fails, and `ValueError`
    for a bad `after_uid`, `limit`, `uidvalidity` or `since` (as `run_sync_pass`).
    """
    config = sent_config(config)
    if uidvalidity is not None and (
        isinstance(uidvalidity, bool) or not isinstance(uidvalidity, int) or uidvalidity < 0
    ):
        raise ValueError('uidvalidity must be a non-negative integer')
    sent = list(sent)
    kwargs = {} if uidvalidity is None else {'expect_uidvalidity': uidvalidity}
    if since is not None:
        if after_uid:
            raise ValueError('since cannot be combined with an after_uid above 0')
        kwargs['since'] = since
    try:
        result = fetch_fn(config, after_uid, limit, **kwargs)
    except UidValidityChanged as error:
        raise UidValidityMismatch(error.uidvalidity, error.expected) from None
    if uidvalidity is not None and result.uidvalidity != uidvalidity:
        raise UidValidityMismatch(result.uidvalidity, uidvalidity)

    journal_ids = {record.message_id.strip() for record in sent if isinstance(record.message_id, str)}
    messages = []
    for uid, raw in result.messages:
        inbound = classify(raw)
        own = bool(inbound.message_id) and inbound.message_id.strip() in journal_ids
        messages.append(_entry(uid, inbound, match_thread(inbound, sent), own, raw))
    start = after_uid if result.start_after_uid is None else result.start_after_uid
    new_cursor = max([start] + [uid for uid, _ in result.messages])
    return {'uidvalidity': result.uidvalidity, 'after_uid': new_cursor, 'messages': messages}


def _ledger_of(sent, thread):
    found = None
    for record in sent:
        if record.ledger and record.thread == thread:
            found = record.ledger
    return found


def hand_lines(report, sent):
    """Return `(lines, skipped)`: the `soc outbound --file` lines to write and a dict counting each reason a message was left out."""
    sent = list(sent)
    lines = []
    seen = set()
    skipped = {key: 0 for _, key in SKIP_REASONS}
    for message in report['messages']:
        if message['own_send']:
            skipped['own_send'] += 1
            continue
        if message['kind'] != 'reply':
            skipped['not_a_reply'] += 1
            continue
        if message['how'] == AMBIGUOUS:
            skipped['ambiguous'] += 1
            continue
        if message['thread'] is None:
            skipped['no_thread'] += 1
            continue
        if message['how'] not in HEADER_MATCHES:
            skipped['address_only'] += 1
            continue
        ledger = _ledger_of(sent, message['thread'])
        if ledger is None:
            skipped['no_ledger'] += 1
            continue
        if 'person' not in ledger and not message['to_addr']:
            skipped['no_recipient'] += 1
            continue
        if not message['text']:
            skipped['empty_text'] += 1
            continue
        if not message['date']:
            skipped['no_date'] += 1
            continue
        if not message['message_id']:
            skipped['no_message_id'] += 1
            continue
        row_id = hand_id(message['message_id'])
        if row_id in seen:
            continue
        seen.add(row_id)
        line = {'network': ledger['network']}
        if 'person' in ledger:
            line['person'] = ledger['person']
        else:
            line['address'] = message['to_addr']
        line['text'] = message['text']
        line['ts'] = message['date']
        line['id'] = row_id
        lines.append(line)
    return lines, skipped


def unrecorded_lines(report, sent):
    """The `soc unrecorded --file` lines: one per message `hand_lines` did not file and nothing else recorded.

    A message is a line when it has a Message-ID, at least one To address and a parseable Date, and is
    neither an own send (`soc mail-sent` recorded it) nor one `hand_lines` files (a header match). It is
    what the owner sent BY HAND that no thread header ties to a journal message, so the base cannot say
    which person it went to: the console flags it and the owner confirms or dismisses it. Nothing here
    guesses a person. A message without a parseable Date is left out, because the line's `ts` is read as
    a funnel stage boundary and a default would misfile the touch. Keys: id (`hand_id`), message_id, to
    (every To address, lowercase), subject, text, ts (the Date as UTC `YYYY-MM-DD HH:MM`, as `hand_lines`).
    """
    filed = {line['id'] for line in hand_lines(report, sent)[0]}
    lines = []
    seen = set()
    for message in report['messages']:
        if message['own_send'] or not message['message_id'] or not message['to_addrs'] or not message['date']:
            continue
        row_id = hand_id(message['message_id'])
        if row_id in filed or row_id in seen:
            continue
        seen.add(row_id)
        lines.append({
            'id': row_id,
            'message_id': message['message_id'].strip(),
            'to': list(message['to_addrs']),
            'subject': message['subject'] or '',
            'text': message['text'] or '',
            'ts': message['date'],
        })
    return lines


def skipped_summary(skipped):
    """`reason N, reason N` for the reasons that happened, or '' when nothing was left out."""
    return ', '.join('%s %d' % (label, skipped[key]) for label, key in SKIP_REASONS if skipped[key])
