"""File a copy of a sent message in the operator's Sent folder (IMAP APPEND).

Slice 4 of the email channel. SMTP delivery (`transport.deliver`) hands the message to a relay;
on most hosts that does not put anything in the sender's Sent folder, so mail Scout sends is
invisible in the operator's mailbox. `append_sent` closes that gap: it logs in with the same
`ImapConfig` the fetch uses and APPENDs the message bytes to the Sent folder, flagged `\\Seen`.

This is deliberately NOT in `imap.py`: `fetch_new` is read-only by construction and its docstring
and test say so. The commands sent here are exactly CAPABILITY, STARTTLS (starttls mode only),
LOGIN (password mode) or AUTHENTICATE XOAUTH2 (token mode), APPEND and LOGOUT; nothing is
selected, read, flagged or deleted.

The library never decides whether to call it. Some providers file SMTP-sent mail themselves and
an APPEND would duplicate it; the caller knows its provider (see the README, "Sent copy").

The target folder is `config.sent_mailbox` (SCOUT_IMAP_SENT_MAILBOX, default `Sent`) unless the
caller passes `mailbox`. Appending to the mailbox `fetch_new` reads (`config.mailbox`) is refused
before any network call, since a sent copy would come back as inbound mail. Neither the password
nor the token appears in a raised message: everything raised is scrubbed with the same scrubber as
`fetch_new`.
"""

import imaplib

from .imap import (
    FetchError,
    _connect,
    _expect_ok,
    _imap_scrubber,
    _login,
    _quote,
    fresh_config,
)
from .transport import DEFAULT_TIMEOUT

SENT_FLAG = '\\Seen'


def _same_mailbox(a, b):
    # INBOX is the one name IMAP defines as case-insensitive; every other name is exact.
    fold = lambda name: 'INBOX' if name.upper() == 'INBOX' else name
    return fold(a) == fold(b)


def append_sent(config, raw, mailbox=None, timeout=DEFAULT_TIMEOUT):
    """APPEND `raw` (the bytes `build_message(...).as_bytes()` returns) to the Sent folder.

    Returns None. Raises `FetchError` (password or token scrubbed) when the folder does not exist,
    the login is refused, the server fails, or the target is the mailbox `fetch_new` reads.
    `raw` is sent as given; the standard library only normalises bare CR or LF line endings to
    CRLF, which `as_bytes()` of a message built with `build_message` never contains.
    """
    if not isinstance(raw, (bytes, bytearray)) or not raw:
        raise ValueError('raw must be non-empty bytes')
    target = config.sent_mailbox if mailbox is None else mailbox
    if not isinstance(target, str) or not target:
        raise ValueError('mailbox must be a non-empty string')
    if not all(' ' <= c <= '~' for c in target):
        raise ValueError('mailbox must be printable ASCII')
    if _same_mailbox(target, config.mailbox):
        raise FetchError(
            'refusing to append to %r: it is the mailbox that is read for inbound mail' % target
        )
    config = fresh_config(config)
    scrub = _imap_scrubber(config)
    connection = None
    try:
        connection = _connect(config, timeout)
        _expect_ok(_login(connection, config), 'login')
        _expect_ok(
            connection.append(_quote(target), SENT_FLAG, None, bytes(raw)),
            'appending to %r' % target,
        )
        return None
    except FetchError as error:
        raise FetchError(scrub(str(error))) from None
    except (imaplib.IMAP4.error, OSError, ValueError) as error:
        raise FetchError(scrub('%s: %s' % (type(error).__name__, error))) from None
    finally:
        if connection is not None:
            try:
                connection.logout()
            except (imaplib.IMAP4.error, OSError):
                try:
                    connection.shutdown()
                except (imaplib.IMAP4.error, OSError):
                    pass
