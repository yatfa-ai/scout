"""scout_mail: build, dry-run render and deliver email for Scout (stdlib only).

Slices 1 to 6 of the email channel. This package builds an RFC 5322 message from a
plain spec (`message.build_message`), renders it without touching the network
(`render.render`, `python3 -m scout_mail render`) and holds an SMTP transport
(`transport.load_config`, `transport.deliver`) that is a library function only:
there is deliberately no command that sends. `inbound.classify` reads raw message bytes and says
whether they are a reply, an automatic reply, a delivery failure or unrelated (no network, no
database). `imap.fetch_new` is a read-only IMAP fetch (`imap.load_imap_config`, a UID
cursor held by the caller, EXAMINE and BODY.PEEK only) that returns the raw bytes `classify` reads.
`sent.append_sent` files a copy of a sent message in the operator's Sent folder (IMAP APPEND, kept
out of `imap` so the fetch stays read-only; whether to call it is the caller's choice).
`threads.match_thread` says which of the caller's sent threads an `Inbound` belongs to (pure: the
caller supplies `SentRecord`s; Message-ID headers first, then an unambiguous address).
`suppress.suppressed_from` folds permanent bounces into a set of addresses and
`suppress.check_recipients` (also `deliver(..., suppressed=...)`) refuses a message addressed to one
(pure; the caller holds the set).

The Django app in `web-django/` never imports this package.
"""

from .imap import FetchError, FetchResult, ImapConfig, fetch_new, load_imap_config
from .inbound import Inbound, classify
from .message import MessageError, build_message
from .render import render
from .sent import append_sent
from .suppress import SuppressedRecipient, check_recipients, suppressed_from
from .threads import SentRecord, ThreadMatch, match_thread
from .transport import ConfigError, DeliveryError, SmtpConfig, deliver, load_config

__all__ = [
    'ConfigError',
    'DeliveryError',
    'FetchError',
    'FetchResult',
    'ImapConfig',
    'Inbound',
    'MessageError',
    'SentRecord',
    'SmtpConfig',
    'SuppressedRecipient',
    'ThreadMatch',
    'append_sent',
    'build_message',
    'check_recipients',
    'classify',
    'deliver',
    'fetch_new',
    'load_config',
    'load_imap_config',
    'match_thread',
    'render',
    'suppressed_from',
]
