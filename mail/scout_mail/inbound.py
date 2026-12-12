"""Classify one inbound message from its raw RFC 5322 bytes (pure, stdlib only).

Slice 2 of the email channel. `classify(raw)` reads a single message and returns an `Inbound`
saying what kind of message it is. It opens no socket, reads no file and touches no database,
and it never raises on malformed input: empty, header-less or garbage bytes are `unrelated`.

Kinds, first match wins (a delivery status notification carries `Auto-Submitted: auto-replied`,
so the bounce rule must run before the auto-reply rule):

    bounce       a top-level multipart/report with report-type=delivery-status, or any
                 message/delivery-status part. `bounced` lists the lowercased recipient
                 addresses (Final-Recipient, else Original-Recipient, per recipient block).
                 `permanent` is True only when there is at least one recipient block and every
                 block has Action: failed with a Status starting with 5; a delayed (Action:
                 delayed, 4.x.x) or mixed notice is False, so a later suppression rule never
                 acts on a recipient that merely was delayed. `original_message_id` comes from
                 an embedded message/rfc822 or text/rfc822-headers part, else None. A
                 MAILER-DAEMON or postmaster sender without a delivery-status part is NOT
                 guessed into a bounce.
    auto_reply   RFC 3834 and legacy signals: Auto-Submitted present and not `no`; Precedence
                 bulk, junk or auto_reply; X-Autoreply or X-Autorespond present.
                 X-Auto-Response-Suppress is a request to others, not a signal.
    reply        has In-Reply-To or References.
    unrelated    everything else.

Classification is header-only. Whether a `reply` belongs to one of our threads is decided by
`threads.match_thread`, against the Message-IDs and addresses of the messages the caller sent. A
reply without threading headers therefore lands as `unrelated`: `unrelated` means "no signal in
this message's headers", not "proven not ours" (`match_thread` may still place it by address).

`message_id`, `in_reply_to` and each entry of `references` keep their angle brackets as written,
so they compare equal to the Message-ID that `build_message` emits.
"""

import re
from dataclasses import dataclass, field
from email import policy, utils
from email.parser import BytesParser, Parser
from typing import List, Optional

BOUNCE = 'bounce'
AUTO_REPLY = 'auto_reply'
REPLY = 'reply'
UNRELATED = 'unrelated'

_AUTO_PRECEDENCE = frozenset({'bulk', 'junk', 'auto_reply'})
_MSGID = re.compile(r'<[^<>\s]*>')


@dataclass(frozen=True)
class Inbound:
    kind: str
    reason: str
    message_id: Optional[str] = None
    in_reply_to: Optional[str] = None
    references: List[str] = field(default_factory=list)
    from_addr: Optional[str] = None
    subject: Optional[str] = None
    bounced: List[str] = field(default_factory=list)
    permanent: Optional[bool] = None
    original_message_id: Optional[str] = None


def _header(msg, name):
    """The decoded text of the first `name` header, or None when absent or unreadable."""
    try:
        value = msg.get(name)
        if value is None:
            return None
        return str(value).strip()
    except Exception:
        return None


def _present(msg, name):
    try:
        return name in msg
    except Exception:
        return False


def _first_msgid(value):
    if not value:
        return None
    found = _MSGID.search(value)
    return found.group(0) if found else value.strip() or None


def _msgids(value):
    if not value:
        return []
    found = _MSGID.findall(value)
    return found if found else value.split()


def _bare_address(value):
    if not value:
        return None
    _, addr = utils.parseaddr(value)
    addr = addr.strip().lower()
    return addr or None


def _recipient(value):
    """`rfc822; Bob@Y.com` -> `bob@y.com` (any `type;` prefix is dropped)."""
    if not value:
        return None
    if ';' in value:
        value = value.split(';', 1)[1]
    return _bare_address(value.strip())


def _status_class(value):
    return (value or '').strip()[:1]


def _walk(msg):
    try:
        return list(msg.walk())
    except Exception:
        return [msg]


def _embedded_message_id(parts):
    for part in parts:
        ctype = part.get_content_type()
        embedded = None
        if ctype == 'message/rfc822':
            payload = part.get_payload()
            if isinstance(payload, list) and payload:
                embedded = payload[0]
        elif ctype == 'text/rfc822-headers':
            payload = part.get_payload()
            if isinstance(payload, list) and payload:
                payload = payload[0].as_string() if hasattr(payload[0], 'as_string') else ''
            if isinstance(payload, str):
                embedded = Parser(policy=policy.default).parsestr(payload, headersonly=True)
        if embedded is not None:
            found = _first_msgid(_header(embedded, 'Message-ID'))
            if found:
                return found
    return None


def _is_bounce(msg, parts):
    top = msg.get_content_type()
    if top == 'multipart/report' and (msg.get_param('report-type') or '').lower() == 'delivery-status':
        return 'multipart/report delivery-status'
    if any(part.get_content_type() == 'message/delivery-status' for part in parts):
        return 'message/delivery-status part'
    return None


def _bounce_details(parts):
    bounced = []
    blocks = 0
    permanent = True
    for part in parts:
        if part.get_content_type() != 'message/delivery-status':
            continue
        payload = part.get_payload()
        if not isinstance(payload, list):
            continue
        # payload[0] is the per-message block (Reporting-MTA); the rest are per-recipient blocks.
        for block in payload:
            address = _recipient(_header(block, 'Final-Recipient')) or _recipient(
                _header(block, 'Original-Recipient')
            )
            if not address:
                continue
            blocks += 1
            if address not in bounced:
                bounced.append(address)
            action = (_header(block, 'Action') or '').lower()
            if not (action == 'failed' and _status_class(_header(block, 'Status')) == '5'):
                permanent = False
    return bounced, bool(blocks) and permanent


def _auto_reason(msg):
    auto = _header(msg, 'Auto-Submitted')
    if _present(msg, 'Auto-Submitted') and (auto or '').split(';', 1)[0].strip().lower() != 'no':
        return 'Auto-Submitted: %s' % (auto or '')
    precedence = (_header(msg, 'Precedence') or '').lower()
    if precedence in _AUTO_PRECEDENCE:
        return 'Precedence: %s' % precedence
    for name in ('X-Autoreply', 'X-Autorespond'):
        if _present(msg, name):
            return '%s present' % name
    return None


def _classify(raw):
    msg = BytesParser(policy=policy.default).parsebytes(bytes(raw))
    if not msg.keys():
        return Inbound(kind=UNRELATED, reason='no headers')

    message_id = _first_msgid(_header(msg, 'Message-ID'))
    in_reply_to = _first_msgid(_header(msg, 'In-Reply-To'))
    references = _msgids(_header(msg, 'References'))
    common = dict(
        message_id=message_id,
        in_reply_to=in_reply_to,
        references=references,
        from_addr=_bare_address(_header(msg, 'From')),
        subject=_header(msg, 'Subject'),
    )

    parts = _walk(msg)
    bounce_reason = _is_bounce(msg, parts)
    if bounce_reason:
        bounced, permanent = _bounce_details(parts)
        return Inbound(
            kind=BOUNCE,
            reason=bounce_reason,
            bounced=bounced,
            permanent=permanent,
            original_message_id=_embedded_message_id(parts),
            **common,
        )

    auto = _auto_reason(msg)
    if auto:
        return Inbound(kind=AUTO_REPLY, reason=auto, **common)

    if in_reply_to or references:
        return Inbound(kind=REPLY, reason='In-Reply-To' if in_reply_to else 'References', **common)

    return Inbound(kind=UNRELATED, reason='no threading headers', **common)


def classify(raw: bytes) -> Inbound:
    """Classify raw RFC 5322 bytes. Never raises: input that cannot be read is `unrelated`."""
    try:
        return _classify(raw)
    except Exception:
        return Inbound(kind=UNRELATED, reason='unparseable')
