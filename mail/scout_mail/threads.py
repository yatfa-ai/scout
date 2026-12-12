"""Match one classified inbound message to a thread of ours (pure, stdlib only).

Slice 5 of the email channel. `match_thread(inbound, sent)` takes the `Inbound` that
`inbound.classify` returned and the sent messages the caller knows about (`SentRecord`s, read by
the caller from wherever it keeps them) and says which thread the message belongs to. It opens no
socket, reads no file and touches no database, and it never raises: empty `sent`, or an `Inbound`
with missing fields, is `none`.

Rules, first match wins:

    in_reply_to       `inbound.in_reply_to` equals a record's `message_id`.
    references        an entry of `inbound.references`, scanned from the last (nearest) to the
                      first, equals a record's `message_id`.
    bounce_original   for a `bounce`, `inbound.original_message_id` equals a record's `message_id`.
    address           the fallback, only when no header matched. For `reply`, `auto_reply` and
                      `unrelated` the address is `from_addr`; for a `bounce` it is each of
                      `bounced`. Records whose `to` contains the address (case-insensitive) are
                      candidates: exactly one distinct thread is `address`.
    ambiguous         several distinct threads fit (by address, or one Message-ID recorded under
                      several threads). `thread` is None and `candidates` lists the keys: this
                      module never guesses.
    none              nothing fits.

A header match wins even when the address points at another thread. Message-IDs compare after
stripping surrounding whitespace and are otherwise exact (the local part is case-sensitive).
`thread` is whatever opaque key the caller put in `SentRecord.thread`.
"""

from dataclasses import dataclass, field
from typing import Any, Iterable, List, Optional

IN_REPLY_TO = 'in_reply_to'
REFERENCES = 'references'
BOUNCE_ORIGINAL = 'bounce_original'
ADDRESS = 'address'
AMBIGUOUS = 'ambiguous'
NONE = 'none'


@dataclass(frozen=True)
class SentRecord:
    thread: Any
    message_id: str
    to: List[str] = field(default_factory=list)


@dataclass(frozen=True)
class ThreadMatch:
    thread: Any = None
    how: str = NONE
    candidates: List[Any] = field(default_factory=list)


def _id(value):
    if not isinstance(value, str):
        return None
    return value.strip() or None


def _addr(value):
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


def _distinct(keys):
    out = []
    for key in keys:
        if key not in out:
            out.append(key)
    return out


def _ordered(keys):
    try:
        return sorted(keys)
    except TypeError:
        return sorted(keys, key=lambda key: (type(key).__name__, str(key)))


def _verdict(keys, how):
    keys = _distinct(keys)
    if not keys:
        return None
    if len(keys) == 1:
        return ThreadMatch(thread=keys[0], how=how)
    return ThreadMatch(thread=None, how=AMBIGUOUS, candidates=_ordered(keys))


def _by_message_id(records, message_id):
    wanted = _id(message_id)
    if wanted is None:
        return []
    return [rec.thread for rec in records if _id(rec.message_id) == wanted]


def _by_address(records, addresses):
    wanted = {a for a in (_addr(x) for x in addresses) if a}
    if not wanted:
        return []
    keys = []
    for rec in records:
        recipients = rec.to if isinstance(rec.to, (list, tuple, set, frozenset)) else [rec.to]
        if wanted & {a for a in (_addr(x) for x in recipients) if a}:
            keys.append(rec.thread)
    return keys


def _match(inbound, sent):
    records = list(sent)
    kind = getattr(inbound, 'kind', None)

    verdict = _verdict(_by_message_id(records, getattr(inbound, 'in_reply_to', None)), IN_REPLY_TO)
    if verdict:
        return verdict

    references = getattr(inbound, 'references', None) or []
    for reference in reversed(list(references)):
        verdict = _verdict(_by_message_id(records, reference), REFERENCES)
        if verdict:
            return verdict

    if kind == 'bounce':
        verdict = _verdict(
            _by_message_id(records, getattr(inbound, 'original_message_id', None)), BOUNCE_ORIGINAL
        )
        if verdict:
            return verdict
        addresses = list(getattr(inbound, 'bounced', None) or [])
    else:
        addresses = [getattr(inbound, 'from_addr', None)]

    return _verdict(_by_address(records, addresses), ADDRESS) or ThreadMatch()


def match_thread(inbound, sent: Iterable[SentRecord]) -> ThreadMatch:
    """Match `inbound` to a thread among `sent`. Never raises: anything unreadable is `none`."""
    try:
        return _match(inbound, sent)
    except Exception:
        return ThreadMatch()
