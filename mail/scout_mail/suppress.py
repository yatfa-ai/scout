"""Suppress sends to addresses that bounced permanently (pure, stdlib only).

Slice 6 of the email channel. `suppressed_from` folds classified inbound messages into the set of
addresses that must not be written to again; `check_recipients` refuses a built message that is
addressed to any of them. Neither opens a socket, reads a file or touches a database: the caller
keeps the set (persistence is a later slice) and hands it to `transport.deliver(suppressed=...)`.

Only a permanent bounce suppresses: `kind == 'bounce'` and `permanent is True`. A delayed or mixed
notice, an auto reply, a reply and unrelated mail add nothing. Addresses are compared stripped and
lowercase.
"""

from email import utils


class SuppressedRecipient(Exception):
    """The message is addressed to a suppressed address.

    `addresses` is the sorted list of offending addresses (lowercase). The message names addresses
    only, never message content.
    """

    def __init__(self, addresses):
        self.addresses = sorted(addresses)
        super().__init__('suppressed recipient(s): %s' % ', '.join(self.addresses))


def _addr(value):
    if not isinstance(value, str):
        return None
    return value.strip().lower() or None


def _normalised(values):
    if isinstance(values, str):
        values = [values]
    return {a for a in (_addr(v) for v in (values or ())) if a}


def suppressed_from(inbounds, already=()):
    """Return a frozenset of addresses to stop sending to.

    The union of `already` (normalised) and `bounced` of every `Inbound` that is a permanent
    bounce. Never raises on missing fields.
    """
    found = _normalised(already)
    for inbound in inbounds or ():
        if getattr(inbound, 'kind', None) != 'bounce' or getattr(inbound, 'permanent', None) is not True:
            continue
        bounced = getattr(inbound, 'bounced', None)
        if isinstance(bounced, (list, tuple, set, frozenset)):
            found |= _normalised(bounced)
    return frozenset(found)


def recipient_addresses(message):
    """The To and Cc addresses of `message`, as written (the transport's envelope recipients)."""
    fields = [str(value) for name in ('To', 'Cc') for value in message.get_all(name, [])]
    return [addr for _, addr in utils.getaddresses(fields) if addr]


def check_recipients(message, suppressed):
    """Raise `SuppressedRecipient` when any To/Cc address of `message` is in `suppressed`.

    Case-insensitive. The whole message is refused; no recipient is silently dropped.
    """
    blocked = _normalised(suppressed)
    if not blocked:
        return
    hits = {a for a in (_addr(x) for x in recipient_addresses(message)) if a in blocked}
    if hits:
        raise SuppressedRecipient(hits)
