"""A sync pass over the mailbox: fetch, classify, match to a thread (stdlib only, no database).

Slice 8 of the email channel. `run_sync_pass` composes `imap.fetch_new`, `inbound.classify`,
`threads.match_thread` and `suppress.suppressed_from` into one read-only pass and returns a plain
report dict, so a caller can read replies, auto-replies and bounces without wiring four modules.
It knows no ledger: the caller supplies the sent messages (`SentRecord`s) and holds the cursor.
It never calls `append_sent` and never writes a flag, a file or a database row.

Report (JSON-safe when the caller's thread keys are):

    {
      "uidvalidity": int,        # what the server reported for the mailbox
      "after_uid": int,          # the highest UID actually returned; the caller's value when nothing
                                 # new came back. fetch_new drops messages expunged between its
                                 # search and fetch, so this is never inferred from the range asked.
      "messages": [{uid, kind, reason, message_id, from_addr, subject, text, date,
                    thread, how, candidates, bounced, permanent}],
      "suppress": [addresses]    # sorted, newly suppressed: permanent bounces only, minus
                                 # `already_suppressed`. A delayed bounce adds nothing.
    }

`text` is the first `text/plain` part, decoded, with line endings as LF, and stripped (None when the message has none) and `date`
the Date header as UTC `YYYY-MM-DD HH:MM` (None when absent or unparseable), both read from the raw
bytes (slice 20; `sync --replies-out` is what uses them).

`bounced` and `permanent` are only meaningful for a `bounce` (`[]` and `None` otherwise). `thread`
is None when nothing matched or the match was ambiguous (`candidates` lists the keys then).

UIDVALIDITY: when the caller passes the value it stored and the server reports another, the stored
UIDs mean nothing. Nothing is fetched, and `UidValidityMismatch` is raised carrying the new value
(`.uidvalidity`) so the caller can restart from UID 0 deliberately.
"""

from datetime import timezone
from email import policy
from email.parser import BytesParser
from email.utils import parsedate_to_datetime

from .imap import FetchError, UidValidityChanged, fetch_new
from .inbound import classify
from .suppress import suppressed_from
from .threads import SentRecord, check_ledger, match_thread


class UidValidityMismatch(Exception):
    """The server's UIDVALIDITY differs from the caller's. `uidvalidity` is the new value."""

    def __init__(self, uidvalidity, expected):
        self.uidvalidity = uidvalidity
        self.expected = expected
        super().__init__(
            'UIDVALIDITY changed from %d to %d: the stored UID cursor is void; nothing was fetched'
            % (expected, uidvalidity)
        )


def parse_sent(items):
    """Build `SentRecord`s from a JSON-style list of {"thread", "message_id", "to": [...], "ledger": {...}}.

`ledger` is optional and checked by `threads.check_ledger`.

    Raises `ValueError` naming the first bad entry.
    """
    if not isinstance(items, list):
        raise ValueError('the sent records must be a JSON list')
    records = []
    for index, item in enumerate(items):
        where = 'sent record %d' % index
        if not isinstance(item, dict):
            raise ValueError('%s must be a JSON object' % where)
        if 'thread' not in item or item['thread'] is None:
            raise ValueError('%s needs a thread' % where)
        message_id = item.get('message_id')
        if not isinstance(message_id, str) or not message_id.strip():
            raise ValueError('%s needs a message_id string' % where)
        recipients = item.get('to', [])
        if not isinstance(recipients, list) or not all(isinstance(a, str) for a in recipients):
            raise ValueError('%s: to must be a list of address strings' % where)
        ledger = None
        if 'ledger' in item:
            try:
                ledger = check_ledger(item['ledger'])
            except ValueError as error:
                raise ValueError('%s: %s' % (where, error))
        records.append(SentRecord(thread=item['thread'], message_id=message_id, to=list(recipients), ledger=ledger))
    return records


def _text_of(raw):
    """The first text/plain part of `raw`, decoded, CRLF turned into LF and stripped; None when there is none or it is unreadable."""
    try:
        msg = BytesParser(policy=policy.compat32).parsebytes(bytes(raw))
        for part in msg.walk():
            if part.get_content_type() != 'text/plain':
                continue
            if (part.get('Content-Disposition') or '').strip().lower().startswith('attachment'):
                continue
            payload = part.get_payload(decode=True)
            if payload is None:
                continue
            charset = part.get_content_charset() or 'utf-8'
            try:
                text = payload.decode(charset, errors='replace')
            except LookupError:
                text = payload.decode('utf-8', errors='replace')
            return text.replace('\r\n', '\n').replace('\r', '\n').strip()
    except Exception:
        return None
    return None


def _date_of(raw):
    """The Date header of `raw` as UTC `YYYY-MM-DD HH:MM`; None when absent or unparseable."""
    try:
        msg = BytesParser(policy=policy.compat32).parsebytes(bytes(raw), headersonly=True)
        value = msg.get('Date')
        if value is None:
            return None
        moment = parsedate_to_datetime(str(value))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).strftime('%Y-%m-%d %H:%M')
    except Exception:
        return None


def _entry(uid, inbound, match, raw=b''):
    return {
        'uid': uid,
        'kind': inbound.kind,
        'reason': inbound.reason,
        'message_id': inbound.message_id,
        'from_addr': inbound.from_addr,
        'subject': inbound.subject,
        'text': _text_of(raw),
        'date': _date_of(raw),
        'thread': match.thread,
        'how': match.how,
        'candidates': list(match.candidates),
        'bounced': list(inbound.bounced),
        'permanent': inbound.permanent,
    }


def run_sync_pass(
    config,
    sent,
    after_uid=0,
    uidvalidity=None,
    limit=100,
    *,
    fetch_fn=fetch_new,
    already_suppressed=(),
    since=None,
):
    """Fetch messages above `after_uid`, classify and thread-match each, and return the report.

    Raises `UidValidityMismatch` (before anything is fetched) when `uidvalidity` is given and the
    server reports another, `FetchError` (password or token scrubbed) when the fetch fails, and
    `ValueError` for a bad `after_uid`, `limit` or `uidvalidity`.

    `since` (a `datetime.date`, only with `after_uid` 0) lets `fetch_new` resolve the start (see there);
    the report's `after_uid` is then never below the UID it resolved, so a `since` that matches nothing
    still moves the cursor to the mailbox's highest UID.
    """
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
        # A fetch function that does not check for us: refuse rather than process stale UIDs.
        raise UidValidityMismatch(result.uidvalidity, uidvalidity)

    inbounds = []
    messages = []
    for uid, raw in result.messages:
        inbound = classify(raw)
        inbounds.append(inbound)
        messages.append(_entry(uid, inbound, match_thread(inbound, sent), raw))
    start = after_uid if result.start_after_uid is None else result.start_after_uid
    new_cursor = max([start] + [uid for uid, _ in result.messages])
    newly = suppressed_from(inbounds) - suppressed_from((), already_suppressed)
    return {
        'uidvalidity': result.uidvalidity,
        'after_uid': new_cursor,
        'messages': messages,
        'suppress': sorted(newly),
    }
