"""scout_mail: build, dry-run render, deliver and send-pass email for Scout (stdlib only).

Slices 1 to 20 of the email channel (and the Sent-folder read, `sent-sync`). This package builds an RFC 5322 message from a
plain spec (`message.build_message`), renders it without touching the network
(`render.render`, `python3 -m scout_mail render`) and holds an SMTP transport
(`transport.load_config`, `transport.deliver`). `inbound.classify` reads raw message bytes and says
whether they are a reply, an automatic reply, a delivery failure or unrelated (no network, no
database). `imap.fetch_new` is a read-only IMAP fetch (`imap.load_imap_config`, a UID
cursor held by the caller, EXAMINE and BODY.PEEK only) that returns the raw bytes `classify` reads.
`sent.append_sent` files a copy of a sent message in the operator's Sent folder (IMAP APPEND, kept
out of `imap` so the fetch stays read-only; nothing calls it unless asked: `send --append-sent`
does, after each real send, and a failed copy never un-sends).
`threads.match_thread` says which of the caller's sent threads an `Inbound` belongs to (pure: the
caller supplies `SentRecord`s; Message-ID headers first, then an unambiguous address).
`suppress.suppressed_from` folds permanent bounces into a set of addresses and
`suppress.check_recipients` (also `deliver(..., suppressed=...)`) refuses a message addressed to one
(pure; the caller holds the set).
`sendpass.run_send_pass` (`python3 -m scout_mail send`) composes build, suppression and `deliver`
over a batch of approved items: a dry run unless `send=True` / `--send`, with a per-pass limit, a gap
between sends and a per-item report; its `on_sent` callback (CLI: `send --sent-out FILE`) hands
the caller one `{thread, message_id, to}` record per real send (plus the item's `ledger` when it had one; the CLI adds `sent_at`), the list `sync --sent` reads.
`quota` (pure) counts the sends in a trailing window from those timestamped records, for `send --quota N`, and
says how much of a minimum gap since the newest one is left (`quota.gap_wait`), which `send --gap-across-passes`
hands to `run_send_pass(initial_wait_seconds=)` as one sleep before the first send.
`syncpass.run_sync_pass` (`python3 -m scout_mail sync`) composes `fetch_new`, `classify`,
`match_thread` and `suppressed_from` into one read-only pass and returns a report dict (messages with
their thread, the new UID cursor, newly suppressed addresses); the caller keeps the sent list, `sync --cursor-file PATH` keeps the
UID cursor in a JSON file between runs, and `sync --suppress-out PATH` appends the newly suppressed
addresses to the suppress file, and `sync --replies-out PATH` writes the matched replies as `soc inbound --file`
lines (`replies.reply_lines`, pure; the thread's last `ledger` from the sent list supplies network, person, draft
and url).
`sentpass.run_sent_pass` (`python3 -m scout_mail sent-sync`) is the same pass over the Sent folder (`config.sent_mailbox`,
read-only): it matches what the owner sent by hand to a journal thread by In-Reply-To or References and skips the
messages `send` sent itself; `sentpass.hand_lines` (pure) turns the report into `soc outbound --file` lines and `sentpass.unrecorded_lines` (pure) into the `soc unrecorded --file` lines for what no header matches.
`template.fill_spec` (pure) fills `{{field}}` placeholders in a spec from one target's fields; a send
item may carry `template` + `fields` instead of a ready `spec`.

The only importer outside this directory is `web-django/mailflow` (the scheduled inbox and send passes), which reaches the package by path.
"""

from .imap import FetchError, FetchResult, ImapConfig, UidValidityChanged, fetch_new, load_imap_config
from .inbound import Inbound, classify
from .message import MessageError, build_message
from .render import render
from .sendpass import run_send_pass
from .sent import append_sent
from .sentpass import SentMailboxRefused, hand_lines, run_sent_pass, unrecorded_lines
from .suppress import SuppressedRecipient, check_recipients, suppressed_from
from .syncpass import UidValidityMismatch, parse_sent, run_sync_pass
from .template import TemplateError, fill, fill_spec, placeholder_problem
from .threads import SentRecord, ThreadMatch, match_thread
from .transport import ConfigError, DeliveryError, SmtpConfig, TokenCommandError, deliver, fetch_token, load_config

__all__ = [
    'ConfigError',
    'DeliveryError',
    'FetchError',
    'FetchResult',
    'ImapConfig',
    'Inbound',
    'MessageError',
    'SentMailboxRefused',
    'SentRecord',
    'SmtpConfig',
    'SuppressedRecipient',
    'TemplateError',
    'ThreadMatch',
    'TokenCommandError',
    'UidValidityChanged',
    'UidValidityMismatch',
    'append_sent',
    'build_message',
    'check_recipients',
    'classify',
    'deliver',
    'fetch_new',
    'fetch_token',
    'fill',
    'fill_spec',
    'hand_lines',
    'unrecorded_lines',
    'load_config',
    'load_imap_config',
    'match_thread',
    'parse_sent',
    'placeholder_problem',
    'render',
    'run_send_pass',
    'run_sent_pass',
    'run_sync_pass',
    'suppressed_from',
]
