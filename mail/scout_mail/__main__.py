"""`python3 -m scout_mail render <spec.json|->`, `... send <batch.json|-> [--send] ...`, `... sync` and `... sent-sync`.

`render` is the dry run of one message. `send` runs a send pass over a batch of approved items and
is a dry run too unless `--send` is given (slices 1 to 7); `--append-sent` files a Sent copy of each
real send by IMAP APPEND (slice 11). `sync` reads the mailbox read-only and prints a report (slice 8);
`sync --suppress-out PATH` appends the newly bounced addresses to the file `send --suppress-file` reads
(slice 12). `sync --cursor-file PATH` keeps the UID cursor (uidvalidity and after_uid) in a small JSON
file between unattended runs (slice 13), and `sync --replies-out PATH` writes the matched replies as
`soc inbound --file` lines (slice 20). Those are the only files `sync` writes. `sent-sync` is its twin over
the Sent folder (slice 6 of the roadmap): it reads `SCOUT_IMAP_SENT_MAILBOX` read-only, keeps its own
`--sent-cursor-file`, and `--hand-out PATH` writes the hand-sent replies as `soc outbound --file` lines, and `--unrecorded-out PATH`
writes the hand-sent messages no thread header matches as `soc unrecorded --file` lines (slice 7).
`send --quota N` keeps a send quota across passes, counted from the `sent_at` of the `--sent-out` records
(slice 14), and
`send --gap-across-passes` waits out `--min-gap-seconds` since the newest of them (slice 15).
"""

import dataclasses
import json
import os
import stat
import sys
import tempfile
import time
from datetime import date, datetime, timezone

from .imap import FetchError, load_imap_config
from .message import MessageError, build_message
from .quota import (
    DEFAULT_WINDOW_SECONDS, earliest_sent_at, format_sent_at, gap_wait, ramp_day, ramped_quota, remaining,
    sent_in_window, undated,
)
from .render import render
from .replies import merge_lines, reply_lines, skipped_summary
from .sendpass import run_send_pass
from .sent import _same_mailbox, append_sent
from .sentpass import hand_lines, run_sent_pass, sent_config, unrecorded_lines
from .sentpass import skipped_summary as hand_skipped_summary
from .syncpass import UidValidityMismatch, parse_sent, run_sync_pass
from .transport import ConfigError, DeliveryError, fetch_token, load_config, token_command_setting

USAGE = (
    'usage: python3 -m scout_mail render <spec.json|->\n'
    '  Builds the message from the JSON spec ("-" reads stdin) and prints it with\n'
    '  attachment bodies elided. It opens no network connection and sends nothing.\n'
    '       python3 -m scout_mail send <batch.json|-> [--send] [--limit N]\n'
    '                  [--min-gap-seconds S] [--suppress-file PATH]... [--sent-out PATH] [--append-sent]\n'
    '                  [--quota N [--quota-window-seconds S] [--ramp-days D]] [--gap-across-passes] [--chunk N]\n'
    '  --suppress-file may be repeated: the suppressed set is the union of all the files (one address\n'
    '  per line, # comments and blank lines skipped, case-insensitive). A file that is missing or\n'
    '  unreadable exits 3 before any connection, naming it.\n'
    '  Runs a send pass over a JSON list of {"id", "approved": true, "spec"} items and prints the\n'
    '  per-item results as JSON. Without --send it is a dry run: no connection, no SMTP settings.\n'
    '  An item may carry "thread" (default: its id) and "ledger", an object of strings: "network" (required),\n'
    '  "person", "draft", "url" and no other key, none empty (else the item is refused). --sent-out copies it\n'
    '  into the record, and sync --replies-out reads it. --sent-out PATH records each real send as a\n'
    '  {"thread", "message_id", "to", "sent_at"} entry in the JSON list at PATH (created if missing, an existing\n'
    '  file must be such a list, else exit 3 and nothing is sent), rewritten after each send; feed it\n'
    '  to sync --sent. In a dry run it is accepted and nothing is written. One writer at a time.\n'
    '  `sent_at` is the UTC time of the send as YYYY-MM-DDTHH:MM:SSZ; sync --sent ignores it.\n'
    '  --quota N keeps a quota across passes: at most N real sends in the trailing window of\n'
    '  --quota-window-seconds S (positive, default 86400), counted from the sent_at of the --sent-out\n'
    '  records, so it needs --sent-out (else exit 2). The pass sends at most min(--limit, N minus the\n'
    '  sends in the window); a dry run applies it too and only reads the file. The items it holds back\n'
    '  are "deferred" and their detail names the quota.\n'
    '  --ramp-days D (a whole number, 1 or more; needs --quota, else exit 2) warms a new mailbox up: the\n'
    '  quota in force is ceil(N * min(day, D) / D), day being 1 + the whole 24-hour steps since the OLDEST\n'
    '  sent_at in --sent-out (no record is day 1), so 30 over 5 days allows 6, 12, 18, 24, 30. N stays the\n'
    '  ceiling. The step is a fixed 24 hours, independent of --quota-window-seconds, and moving the\n'
    '  --sent-out file aside restarts the ramp. A dry run applies it too. If --sent-out holds an entry without a\n'
    '  parseable sent_at (an old file) the pass exits 3 before any connection: move that file aside,\n'
    '  or add a "sent_at" by hand.\n'
    '  --gap-across-passes makes --min-gap-seconds hold across passes too: before the first real send the\n'
    '  pass sleeps what is left of --min-gap-seconds since the newest sent_at in the --sent-out records\n'
    '  (at most --min-gap-seconds; nothing recorded, or that long ago, means no wait; a record stamped in\n'
    '  the future waits the whole gap). It needs --sent-out and a --min-gap-seconds above 0 (else exit 2),\n'
    '  and exits 3 before any connection when --sent-out holds a record without a parseable sent_at (as\n'
    '  --quota does). The wait is a sleep of up to --min-gap-seconds, so a scheduler\'s own timeout must\n'
    '  allow it. A dry run reads the file, sleeps nothing, and says on stderr how long a real pass would\n'
    '  wait. Without the flag a pass never waits before its first send.\n'
    '  --chunk N (a whole number, 1 or more; default 1; only with SCOUT_SMTP_TOKEN_COMMAND set, else exit 2)\n'
    '  runs that command to fetch a fresh SMTP access token before the first delivery attempt of every N\n'
    '  attempts, after any --min-gap-seconds or --gap-across-passes sleep. The command is yours (split like a\n'
    '  shell would, run WITHOUT a shell, 30 second timeout); the first line of its stdout is the token. It\n'
    '  needs SCOUT_SMTP_USER and excludes SCOUT_SMTP_TOKEN and SCOUT_SMTP_PASSWORD. It is run once before\n'
    '  anything is sent: a command that fails, times out or prints nothing exits 3 (refused before anything is\n'
    '  sent). A failure at a later chunk stops the pass like a failed send: the items not attempted are\n'
    '  "deferred", their detail names SCOUT_SMTP_TOKEN_COMMAND (never the token or its output), exit 1; what\n'
    '  was sent is already in --sent-out. Keep N times --min-gap-seconds under the token lifetime. A dry run\n'
    '  never runs the command.\n'
    '  --append-sent files a copy of each really sent message in the Sent folder (IMAP APPEND, the\n'
    '  SCOUT_IMAP_* settings; many providers file SMTP mail in Sent themselves, so it is opt-in). The\n'
    '  IMAP settings are read, and SCOUT_IMAP_SENT_MAILBOX must differ from SCOUT_IMAP_MAILBOX, before\n'
    '  anything is sent (else exit 3). A failed copy never un-sends and never stops the pass: the item\n'
    '  stays "sent" with "sent_copy": "failed: ..." and the message must NOT be sent again. In a dry\n'
    '  run it is accepted and nothing is read or appended. The --sent-out record is written first.\n'
    '  Exit: 0 no item failed, 1 an item failed, 2 usage, 3 refused batch, config or --sent-out file,\n'
    '  4 no item failed but a Sent copy failed (the message WAS sent; 1 wins when both happen).\n'
    '       python3 -m scout_mail sync --sent FILE|- (--since YYYY-MM-DD | --after-uid N | --cursor-file PATH)\n'
    '                  [--uidvalidity V] [--limit N]\n'
    '                  [--suppress-file PATH]... [--suppress-out PATH] [--cursor-file PATH] [--replies-out PATH]\n'
    '  Reads the mailbox read-only (SCOUT_IMAP_* settings; no SMTP settings) and prints a JSON report:\n'
    '  each new message classified and matched to a thread of --sent (a JSON list of\n'
    '  {"thread", "message_id", "to": [...]}), the new cursor (after_uid) and the newly suppressed\n'
    '  addresses. --suppress-file may be repeated (the union of all the files is already suppressed, as in\n'
    '  send; a missing or unreadable file exits 3 before any connection, naming it). --suppress-out PATH appends the\n'
    '  newly suppressed addresses to PATH (one lowercase address per line, sorted, none already there in\n'
    '  any case; existing lines kept as they are; created if missing, and only when there is something to\n'
    '  add). PATH may be the --suppress-file; it must be a UTF-8 file in a writable directory, else exit 3\n'
    '  before any connection. One writer at a time.\n'
    '  --replies-out PATH writes the matched replies in the shape `soc inbound --file` reads (JSONL, one\n'
    '  object per line: network, text, ts, kind "reply", person, draft, url, id). A message is written when it\n'
    '  is a reply (not an auto_reply, bounce or unrelated message), matched to exactly one thread, has a\n'
    '  Message-ID and non-empty text, and the LAST --sent record of that thread carrying a "ledger" (an object\n'
    '  of strings: "network" required, "person", "draft", "url" optional; an item of send may carry it and\n'
    '  --sent-out copies it) supplies network, person, draft and url. ts is the Date header in UTC\n'
    '  (YYYY-MM-DD HH:MM; left out when absent); id is "mail-" and the first 16 hex digits of the sha256 of the\n'
    '  Message-ID, so a message met twice is one row. Lines whose id PATH already holds are not added; the\n'
    '  file is replaced atomically, and only when there is something new. Mail never picks the network: the\n'
    '  ledger value is passed on and soc inbound is the judge. The text is stored as received, quoted\n'
    '  original included. Messages left out are counted on one stderr line. PATH must be a UTF-8 file in a\n'
    '  writable directory (else exit 3 before any connection), and must differ from --sent, --suppress-file,\n'
    '  --suppress-out and --cursor-file (else exit 2). The printed report is the same with or without it.\n'
    '  Then: soc inbound --file PATH. One writer at a time.\n'
    '  A first run needs a start (see the refusal text): --since DATE or --after-uid N (not both).\n'
    '  --since YYYY-MM-DD (a UTC date) starts at the oldest message the server dates on or after that day\n'
    '  (UID SEARCH SINCE, read-only, date-granular on the server\'s INTERNALDATE); when none matches, at the\n'
    '  mailbox\'s current highest UID, so the next run reads only what arrives later.\n'
    '  --cursor-file PATH keeps the UID cursor between runs: one JSON object {"uidvalidity": N,\n'
    '  "after_uid": N} (non-negative integers). A missing file is a first pass: it takes --since or\n'
    '  --after-uid, with no UIDVALIDITY check. After a successful pass, and after --suppress-out has been\n'
    '  recorded, the new pair is written atomically (only when it is new or changed). Once the file exists it\n'
    '  is the start: --since and --after-uid are then refused (exit 2), and --uidvalidity never goes with it\n'
    '  (exit 2). An existing file that is not exactly that object, or a directory that is missing or not\n'
    '  writable, exits 3 before any connection. If the server reports another UIDVALIDITY the pass exits 3,\n'
    '  the file is untouched, and moving it aside and giving a start restarts (never automatic). One writer at a time.\n'
    '  Exit: 0 ok, 1 fetch failed, 2 usage, 3 refused (bad --sent, suppress file, --suppress-out,\n'
    '  --replies-out or --cursor-file file, UIDVALIDITY changed, missing IMAP settings), 4 the report was\n'
    '  printed but --suppress-out or --replies-out could not be written (stderr names the addresses not\n'
    '  recorded, or the reply ids; the cursor is NOT advanced, so a rerun finds the messages again) or\n'
    '  --cursor-file could not be written (stderr names the pair to store yourself).\n'
    '       python3 -m scout_mail sent-sync --sent FILE|- (--since YYYY-MM-DD | --after-uid N | --sent-cursor-file PATH)\n'
    '                  [--uidvalidity V] [--limit N] [--sent-cursor-file PATH] [--hand-out PATH]\n'
    '                  [--unrecorded-out PATH]\n'
    '  Reads the SENT folder read-only (SCOUT_IMAP_SENT_MAILBOX, default Sent; the SCOUT_IMAP_* settings; no\n'
    '  SMTP settings) and prints a JSON report like sync\'s: each new message with its thread, the new cursor\n'
    '  (after_uid) and no bounce fields. It is how a message the owner wrote BY HAND in a mail client reaches\n'
    '  the base. --sent is the same journal sync reads. A message whose Message-ID is in --sent is one\n'
    '  scout_mail sent itself, already recorded by soc mail-sent: counted "own send", never written.\n'
    '  --hand-out PATH writes the matched messages in the shape `soc outbound --file` reads (JSONL, one object\n'
    '  per line: network, person or address, text, ts, id). A message is written only when In-Reply-To or\n'
    '  References equals a --sent Message-ID (an address match, an ambiguous match or no match is counted,\n'
    '  never written), the thread\'s LAST --sent record carrying a "ledger" supplies network and person (a\n'
    '  ledger without a person gives "address": the first To address, which soc outbound resolves through\n'
    '  contact points), the text is non-empty, and the Date header parses. ts is that Date in UTC\n'
    '  (YYYY-MM-DD HH:MM); id is "mailout-" and the first 16 hex digits of the sha256 of the Message-ID, so a\n'
    '  message met twice is one row. Lines whose id PATH already holds are not added; the file is replaced\n'
    '  atomically, and only when there is something new. Messages left out are counted on one stderr line.\n'
    '  PATH must be a UTF-8 file in a writable directory (else exit 3 before any connection) and must differ\n'
    '  from --sent and --sent-cursor-file (else exit 2). Then: soc outbound --file PATH. One writer at a time.\n'
    '  --unrecorded-out PATH writes what --hand-out cannot file: each message with a Message-ID, a To address and\n'
    '  a parseable Date that is neither an own send nor one --hand-out files (no In-Reply-To or References\n'
    '  names a --sent message: a brand-new hand thread, a reply the journal does not know). One JSONL object per\n'
    '  line: id (the same mailout- id), message_id, to (every To address, lowercase), subject, text, ts (as\n'
    '  --hand-out). Nothing is guessed: soc unrecorded --file PATH flags them against contact points and the owner\n'
    '  confirms or dismisses each. Same file rules as --hand-out (lines already held are not added, atomic\n'
    '  replace, a nothing-new pass creates no file), PATH must also differ from --hand-out, a write failure is\n'
    '  exit 4 and the cursor is NOT advanced; stderr gives the count of lines written.\n'
    '  The start rules are sync\'s: a first run needs --since or --after-uid (not both); an existing\n'
    '  --sent-cursor-file ({"uidvalidity": N, "after_uid": N}) is the start and refuses both (exit 2), and\n'
    '  --uidvalidity never goes with it. Keep it apart from sync\'s --cursor-file: the two folders have their own\n'
    '  UIDs and UIDVALIDITY. If SCOUT_IMAP_SENT_MAILBOX is the SCOUT_IMAP_MAILBOX, or the server reports another\n'
    '  UIDVALIDITY, the pass exits 3 (the first before any connection; the cursor file is left as it is).\n'
    '  Exit: 0 ok, 1 fetch failed, 2 usage, 3 refused (bad --sent, --hand-out, --unrecorded-out or --sent-cursor-file file, Sent\n'
    '  folder equal to the mailbox, UIDVALIDITY changed, missing IMAP settings), 4 the report was printed but\n'
    '  --hand-out, --unrecorded-out or --sent-cursor-file could not be written (the cursor is NOT advanced when\n'
    '  --hand-out or --unrecorded-out failed).\n'
)


def _parse_send_args(args):
    """Return (options, None) or (None, error text). Values must be non-negative numbers."""
    options = {'source': None, 'send': False, 'limit': None, 'min_gap_seconds': 0, 'suppress_files': [], 'sent_out': None,
               'append_sent': False, 'quota': None, 'quota_window_seconds': None, 'ramp_days': None, 'gap_across_passes': False,
               'chunk': None}
    position = 0
    while position < len(args):
        arg = args[position]
        if arg == '--send':
            options['send'] = True
        elif arg == '--append-sent':
            options['append_sent'] = True
        elif arg == '--gap-across-passes':
            options['gap_across_passes'] = True
        elif arg in ('--limit', '--min-gap-seconds', '--suppress-file', '--sent-out', '--quota', '--quota-window-seconds', '--ramp-days',
                 '--chunk'):
            position += 1
            if position >= len(args):
                return None, '%s needs a value' % arg
            value = args[position]
            if arg == '--suppress-file':
                options['suppress_files'].append(value)
            elif arg == '--sent-out':
                options['sent_out'] = value
            elif arg == '--quota':
                if not value.isascii() or not value.isdigit():
                    return None, '--quota needs a whole number, 0 or more'
                options['quota'] = int(value)
            elif arg == '--chunk':
                if not value.isascii() or not value.isdigit() or int(value) < 1:
                    return None, '--chunk needs a whole number, 1 or more'
                options['chunk'] = int(value)
            elif arg == '--ramp-days':
                if not value.isascii() or not value.isdigit() or int(value) < 1:
                    return None, '--ramp-days needs a whole number, 1 or more'
                options['ramp_days'] = int(value)
            elif arg == '--quota-window-seconds':
                try:
                    number = float(value)
                except ValueError:
                    return None, '--quota-window-seconds needs a number'
                if not 0 < number < float('inf'):
                    return None, '--quota-window-seconds must be positive'
                options['quota_window_seconds'] = int(number) if number == int(number) else number
            else:
                try:
                    number = int(value) if arg == '--limit' else float(value)
                except ValueError:
                    return None, '%s needs a number' % arg
                if number < 0 or number != number or number == float('inf'):
                    return None, '%s must not be negative' % arg
                options['limit' if arg == '--limit' else 'min_gap_seconds'] = number
        elif arg.startswith('--'):
            return None, 'unknown option %s' % arg
        elif options['source'] is None:
            options['source'] = arg
        else:
            return None, 'unexpected argument %s' % arg
        position += 1
    if options['source'] is None:
        return None, 'the batch file (or "-") is required'
    if options['quota_window_seconds'] is not None and options['quota'] is None:
        return None, '--quota-window-seconds needs --quota'
    if options['ramp_days'] is not None and options['quota'] is None:
        return None, '--ramp-days needs --quota (the ramp lowers the quota)'
    if options['gap_across_passes']:
        if options['sent_out'] is None:
            return None, '--gap-across-passes needs --sent-out (the gap is measured from its records)'
        if not options['min_gap_seconds'] > 0:
            return None, '--gap-across-passes needs --min-gap-seconds above 0'
    if options['quota'] is not None:
        if options['sent_out'] is None:
            return None, '--quota needs --sent-out (the quota is counted from its records)'
        if options['quota_window_seconds'] is None:
            options['quota_window_seconds'] = DEFAULT_WINDOW_SECONDS
    return options, None


def _read_address_file(path):
    with open(path, encoding='utf-8') as handle:
        return [line.strip() for line in handle if line.strip() and not line.lstrip().startswith('#')]


def _read_suppress_files(paths):
    """The union of the addresses of every --suppress-file in `paths` (empty tuple for none).

    Raises ValueError naming the first file that is missing, unreadable or not UTF-8: no file is skipped.
    """
    suppressed = []
    for path in paths:
        try:
            suppressed.extend(_read_address_file(path))
        except (OSError, UnicodeDecodeError) as error:
            reason = error.strerror if isinstance(error, OSError) and error.strerror else error
            raise ValueError('--suppress-file %s cannot be read: %s' % (path, reason))
    return suppressed or ()


def _parse_since(text):
    """The `datetime.date` of a strict ASCII `YYYY-MM-DD`; None for anything else (a real calendar day, year 1000 or later)."""
    if len(text) != 10 or text[4] != '-' or text[7] != '-' or not text.replace('-', '').isascii():
        return None
    if not text.replace('-', '').isdigit():
        return None
    try:
        day = date(int(text[:4]), int(text[5:7]), int(text[8:]))
    except ValueError:
        return None
    return day if day.year >= 1000 else None


def _parse_sync_args(args):
    """Return (options, None) or (None, error text)."""
    options = {'sent': None, 'after_uid': 0, 'since': None, 'uidvalidity': None, 'limit': 100, 'suppress_files': [],
               'suppress_out': None, 'cursor_file': None, 'replies_out': None}
    given = set()
    names = {
        '--sent': 'sent',
        '--after-uid': 'after_uid',
        '--since': 'since',
        '--uidvalidity': 'uidvalidity',
        '--limit': 'limit',
        '--suppress-file': 'suppress_files',
        '--suppress-out': 'suppress_out',
        '--cursor-file': 'cursor_file',
        '--replies-out': 'replies_out',
    }
    position = 0
    while position < len(args):
        arg = args[position]
        if arg not in names:
            if arg.startswith('--'):
                return None, 'unknown option %s' % arg
            return None, 'unexpected argument %s' % arg
        position += 1
        if position >= len(args):
            return None, '%s needs a value' % arg
        value = args[position]
        key = names[arg]
        given.add(key)
        if key == 'cursor_file' and not value:
            return None, '--cursor-file needs a path'
        if key == 'suppress_files':
            options[key].append(value)
        elif key in ('sent', 'suppress_out', 'cursor_file', 'replies_out'):
            options[key] = value
        elif key == 'since':
            options[key] = _parse_since(value)
            if options[key] is None:
                return None, '--since needs a date written YYYY-MM-DD (UTC), e.g. 2026-01-31'
        else:
            try:
                number = int(value)
            except ValueError:
                return None, '%s needs a whole number' % arg
            if number < (1 if key == 'limit' else 0):
                return None, '%s must be %s' % (arg, 'at least 1' if key == 'limit' else 'not negative')
            options[key] = number
        position += 1
    if options['sent'] is None:
        return None, '--sent is required'
    if given >= {'after_uid', 'since'}:
        return None, '--since cannot be combined with --after-uid: give one start'
    if options['cursor_file'] is not None and 'uidvalidity' in given:
        return None, '--cursor-file cannot be combined with --uidvalidity'
    cursor_exists = options['cursor_file'] is not None and os.path.exists(options['cursor_file'])
    if cursor_exists and given & {'after_uid', 'since'}:
        return None, (
            '--cursor-file %s exists and is the start: --after-uid and --since are for a first run only '
            '(drop the option, or move the file aside to start again)' % options['cursor_file']
        )
    if not cursor_exists and not given & {'after_uid', 'since'}:
        return None, (
            'no start: a first run must say where to start, with --since YYYY-MM-DD (UTC) or --after-uid N '
            '(--after-uid 0 reads the whole mailbox, on purpose); an existing --cursor-file is the start '
            'of every later run. Nothing was read'
        )
    if 'replies_out' in given:
        if not options['replies_out']:
            return None, '--replies-out needs a path'
        others = [options['sent'], options['suppress_out'], options['cursor_file']] + options['suppress_files']
        target = os.path.realpath(options['replies_out'])
        if any(other and other != '-' and os.path.realpath(other) == target for other in others):
            return None, '--replies-out must differ from --sent, --suppress-file, --suppress-out and --cursor-file'
    return options, None


def _sync(args, stdin, stdout, stderr):
    options, problem = _parse_sync_args(args)
    if problem:
        stderr.write('scout_mail sync: %s\n' % problem)
        stderr.write(USAGE)
        return 2
    try:
        if options['sent'] == '-':
            raw = stdin.read()
        else:
            with open(options['sent'], encoding='utf-8') as handle:
                raw = handle.read()
        sent = parse_sent(json.loads(raw))
        suppressed = _read_suppress_files(options['suppress_files'])
        if options['suppress_out']:
            _check_suppress_out(options['suppress_out'])
        if options['replies_out']:
            _check_suppress_out(options['replies_out'], '--replies-out')
        cursor = None
        if options['cursor_file']:
            cursor = _check_cursor_file(options['cursor_file'])
        config = load_imap_config()
    except (OSError, ValueError) as error:
        # json.JSONDecodeError and ConfigError are ValueErrors too.
        stderr.write('scout_mail sync refused: %s\n' % error)
        return 3
    after_uid, uidvalidity = options['after_uid'], options['uidvalidity']
    if cursor is not None:
        uidvalidity, after_uid = cursor['uidvalidity'], cursor['after_uid']
    try:
        report = run_sync_pass(
            config,
            sent,
            after_uid=after_uid,
            uidvalidity=uidvalidity,
            limit=options['limit'],
            already_suppressed=suppressed,
            since=options['since'],
        )
    except UidValidityMismatch as error:
        stderr.write('scout_mail sync refused: %s\n' % error)
        if cursor is not None:
            stderr.write(
                'scout_mail sync: %s is left as it is; move it aside and give --since or --after-uid to start again\n'
                % options['cursor_file']
            )
        return 3
    except FetchError as error:
        stderr.write('scout_mail sync failed: %s\n' % error)
        return 1
    stdout.write(json.dumps(report, indent=2) + '\n')
    if options['suppress_out'] and report['suppress']:
        try:
            _record_suppressed(options['suppress_out'], report['suppress'])
        except (OSError, ValueError) as error:
            stderr.write(
                'scout_mail sync: the report above was produced but %s was NOT updated (%s); '
                'not recorded: %s\n' % (options['suppress_out'], error, ', '.join(report['suppress']))
            )
            if options['cursor_file']:
                stderr.write('scout_mail sync: the cursor in %s was NOT advanced\n' % options['cursor_file'])
            return 4
    if options['replies_out']:
        lines, skipped = reply_lines(report, sent)
        note = skipped_summary(skipped)
        if note:
            stderr.write('scout_mail sync: messages not written to %s: %s\n' % (options['replies_out'], note))
        try:
            _record_replies(options['replies_out'], lines)
        except (OSError, ValueError) as error:
            stderr.write(
                'scout_mail sync: the report above was produced but %s was NOT updated (%s); '
                'not recorded: %s\n'
                % (options['replies_out'], error, ', '.join(line['id'] for line in lines))
            )
            if options['cursor_file']:
                stderr.write('scout_mail sync: the cursor in %s was NOT advanced\n' % options['cursor_file'])
            return 4
    if options['cursor_file']:
        pair = {'uidvalidity': report['uidvalidity'], 'after_uid': report['after_uid']}
        if cursor != pair:
            try:
                _write_text_atomically(options['cursor_file'], json.dumps(pair, indent=2) + '\n', prefix='.cursor-')
            except (OSError, ValueError) as error:
                stderr.write(
                    'scout_mail sync: the report above was produced but %s was NOT updated (%s); '
                    'store this cursor yourself: %s\n' % (options['cursor_file'], error, json.dumps(pair))
                )
                return 4
    return 0


def _parse_sent_sync_args(args):
    """Return (options, None) or (None, error text)."""
    options = {'sent': None, 'after_uid': 0, 'since': None, 'uidvalidity': None, 'limit': 100,
               'sent_cursor_file': None, 'hand_out': None, 'unrecorded_out': None}
    given = set()
    names = {
        '--sent': 'sent',
        '--after-uid': 'after_uid',
        '--since': 'since',
        '--uidvalidity': 'uidvalidity',
        '--limit': 'limit',
        '--sent-cursor-file': 'sent_cursor_file',
        '--hand-out': 'hand_out',
        '--unrecorded-out': 'unrecorded_out',
    }
    position = 0
    while position < len(args):
        arg = args[position]
        if arg not in names:
            if arg.startswith('--'):
                return None, 'unknown option %s' % arg
            return None, 'unexpected argument %s' % arg
        position += 1
        if position >= len(args):
            return None, '%s needs a value' % arg
        value = args[position]
        key = names[arg]
        given.add(key)
        if key in ('sent_cursor_file', 'hand_out', 'unrecorded_out') and not value:
            return None, '%s needs a path' % arg
        if key in ('sent', 'sent_cursor_file', 'hand_out', 'unrecorded_out'):
            options[key] = value
        elif key == 'since':
            options[key] = _parse_since(value)
            if options[key] is None:
                return None, '--since needs a date written YYYY-MM-DD (UTC), e.g. 2026-01-31'
        else:
            try:
                number = int(value)
            except ValueError:
                return None, '%s needs a whole number' % arg
            if number < (1 if key == 'limit' else 0):
                return None, '%s must be %s' % (arg, 'at least 1' if key == 'limit' else 'not negative')
            options[key] = number
        position += 1
    if options['sent'] is None:
        return None, '--sent is required'
    if given >= {'after_uid', 'since'}:
        return None, '--since cannot be combined with --after-uid: give one start'
    if options['sent_cursor_file'] is not None and 'uidvalidity' in given:
        return None, '--sent-cursor-file cannot be combined with --uidvalidity'
    cursor_exists = options['sent_cursor_file'] is not None and os.path.exists(options['sent_cursor_file'])
    if cursor_exists and given & {'after_uid', 'since'}:
        return None, (
            '--sent-cursor-file %s exists and is the start: --after-uid and --since are for a first run only '
            '(drop the option, or move the file aside to start again)' % options['sent_cursor_file']
        )
    if not cursor_exists and not given & {'after_uid', 'since'}:
        return None, (
            'no start: a first run must say where to start, with --since YYYY-MM-DD (UTC) or --after-uid N '
            '(--after-uid 0 reads the whole Sent folder, on purpose); an existing --sent-cursor-file is the start '
            'of every later run. Nothing was read'
        )
    if options['hand_out'] is not None:
        others = [options['sent'], options['sent_cursor_file']]
        target = os.path.realpath(options['hand_out'])
        if any(other and other != '-' and os.path.realpath(other) == target for other in others):
            return None, '--hand-out must differ from --sent and --sent-cursor-file'
    if options['unrecorded_out'] is not None:
        others = [options['sent'], options['sent_cursor_file'], options['hand_out']]
        target = os.path.realpath(options['unrecorded_out'])
        if any(other and other != '-' and os.path.realpath(other) == target for other in others):
            return None, '--unrecorded-out must differ from --sent, --hand-out and --sent-cursor-file'
    return options, None


def _sent_sync(args, stdin, stdout, stderr):
    options, problem = _parse_sent_sync_args(args)
    if problem:
        stderr.write('scout_mail sent-sync: %s\n' % problem)
        stderr.write(USAGE)
        return 2
    try:
        if options['sent'] == '-':
            raw = stdin.read()
        else:
            with open(options['sent'], encoding='utf-8') as handle:
                raw = handle.read()
        sent = parse_sent(json.loads(raw))
        if options['hand_out']:
            _check_suppress_out(options['hand_out'], '--hand-out')
        if options['unrecorded_out']:
            _check_suppress_out(options['unrecorded_out'], '--unrecorded-out')
        cursor = None
        if options['sent_cursor_file']:
            cursor = _check_cursor_file(options['sent_cursor_file'], '--sent-cursor-file')
        config = load_imap_config()
        sent_config(config)  # refuses a Sent folder equal to the inbound mailbox, before any connection
    except (OSError, ValueError) as error:
        # json.JSONDecodeError, SentMailboxRefused and ConfigError are ValueErrors too.
        stderr.write('scout_mail sent-sync refused: %s\n' % error)
        return 3
    after_uid, uidvalidity = options['after_uid'], options['uidvalidity']
    if cursor is not None:
        uidvalidity, after_uid = cursor['uidvalidity'], cursor['after_uid']
    try:
        report = run_sent_pass(
            config,
            sent,
            after_uid=after_uid,
            uidvalidity=uidvalidity,
            limit=options['limit'],
            since=options['since'],
        )
    except UidValidityMismatch as error:
        stderr.write('scout_mail sent-sync refused: %s\n' % error)
        if cursor is not None:
            stderr.write(
                'scout_mail sent-sync: %s is left as it is; move it aside and give --since or --after-uid to start again\n'
                % options['sent_cursor_file']
            )
        return 3
    except FetchError as error:
        stderr.write('scout_mail sent-sync failed: %s\n' % error)
        return 1
    stdout.write(json.dumps(report, indent=2) + '\n')
    lines, skipped = hand_lines(report, sent)
    note = hand_skipped_summary(skipped)
    if note:
        stderr.write('scout_mail sent-sync: messages not written%s: %s\n'
                     % (' to %s' % options['hand_out'] if options['hand_out'] else '', note))
    if options['hand_out']:
        try:
            _record_replies(options['hand_out'], lines, prefix='.hand-out-')
        except (OSError, ValueError) as error:
            stderr.write(
                'scout_mail sent-sync: the report above was produced but %s was NOT updated (%s); '
                'not recorded: %s\n'
                % (options['hand_out'], error, ', '.join(line['id'] for line in lines))
            )
            if options['sent_cursor_file']:
                stderr.write('scout_mail sent-sync: the cursor in %s was NOT advanced\n' % options['sent_cursor_file'])
            return 4
    if options['unrecorded_out']:
        flagged = unrecorded_lines(report, sent)
        try:
            written = _record_replies(options['unrecorded_out'], flagged, prefix='.unrecorded-out-')
        except (OSError, ValueError) as error:
            stderr.write(
                'scout_mail sent-sync: the report above was produced but %s was NOT updated (%s); '
                'not recorded: %s\n'
                % (options['unrecorded_out'], error, ', '.join(line['id'] for line in flagged))
            )
            if options['sent_cursor_file']:
                stderr.write('scout_mail sent-sync: the cursor in %s was NOT advanced\n' % options['sent_cursor_file'])
            return 4
        stderr.write('scout_mail sent-sync: %d unrecorded message%s written to %s (%d found this pass)\n'
                     % (written, '' if written == 1 else 's', options['unrecorded_out'], len(flagged)))
    if options['sent_cursor_file']:
        pair = {'uidvalidity': report['uidvalidity'], 'after_uid': report['after_uid']}
        if cursor != pair:
            try:
                _write_text_atomically(options['sent_cursor_file'], json.dumps(pair, indent=2) + '\n', prefix='.cursor-')
            except (OSError, ValueError) as error:
                stderr.write(
                    'scout_mail sent-sync: the report above was produced but %s was NOT updated (%s); '
                    'store this cursor yourself: %s\n' % (options['sent_cursor_file'], error, json.dumps(pair))
                )
                return 4
    return 0


def _check_cursor_file(path, flag='--cursor-file'):
    """Return the stored cursor of `path` as a dict, or None when the file does not exist yet.

    Raises OSError or ValueError for a file that is not exactly {"uidvalidity": N, "after_uid": N}
    (non-negative integers, no bool) and for a directory that is missing or not writable. Nothing is created.
    `flag` names the option in the messages.
    """
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise ValueError('%s directory %s does not exist' % (flag, directory))
    if not os.access(directory, os.W_OK | os.X_OK):
        raise ValueError('%s directory %s is not writable' % (flag, directory))
    if not os.path.exists(path):
        return None
    with open(path, encoding='utf-8') as handle:
        data = json.loads(handle.read())
    if not isinstance(data, dict) or set(data) != {'uidvalidity', 'after_uid'}:
        raise ValueError('%s %s must hold one JSON object with exactly "uidvalidity" and "after_uid"' % (flag, path))
    for key, value in data.items():
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise ValueError('%s %s: "%s" must be a non-negative integer' % (flag, path, key))
    return data


def _check_suppress_out(path, flag='--suppress-out'):
    """Refuse (OSError or ValueError) a --suppress-out (or `flag`) PATH that cannot be read and replaced.

    Nothing is created: an existing file is read as UTF-8, and the directory must be writable.
    """
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise ValueError('%s directory %s does not exist' % (flag, directory))
    if not os.access(directory, os.W_OK | os.X_OK):
        raise ValueError('%s directory %s is not writable' % (flag, directory))
    if os.path.exists(path):
        with open(path, encoding='utf-8') as handle:
            handle.read()


def _record_suppressed(path, addresses):
    """Append the `addresses` that `path` lacks (compared stripped and lowercase) and replace it atomically.

    The existing text is kept as it is; new lines are lowercase, sorted, one per line.
    """
    text = ''
    if os.path.exists(path):
        with open(path, encoding='utf-8', newline='') as handle:
            text = handle.read()
    known = {line.strip().lower() for line in text.splitlines()}
    new = sorted({address.strip().lower() for address in addresses} - known)
    if not new:
        return
    if text and not text.endswith('\n'):
        text += '\n'
    _write_text_atomically(path, text + ''.join('%s\n' % address for address in new))


def _record_replies(path, lines, prefix='.replies-out-'):
    """Append the reply `lines` whose id `path` does not hold yet and replace it atomically.

    The existing text is kept as it is. Nothing is written (a missing file is not created) when no line is new.
    Returns how many lines were appended.
    """
    text = ''
    if os.path.exists(path):
        with open(path, encoding='utf-8', newline='') as handle:
            text = handle.read()
    merged, new = merge_lines(text, lines)
    if new:
        _write_text_atomically(path, merged, prefix=prefix)
    return len(new)


def _write_json_atomically(path, data):
    """Replace `path` with `data` as JSON: temp file in the same directory, then os.replace."""
    _write_text_atomically(path, json.dumps(data, indent=2, ensure_ascii=False) + '\n', prefix='.sent-out-')


def _write_text_atomically(path, text, prefix='.suppress-out-'):
    """Replace `path` with `text`: temp file in the same directory, flush, fsync, then os.replace."""
    directory = os.path.dirname(os.path.abspath(path))
    handle, temp = tempfile.mkstemp(prefix=prefix, suffix='.tmp', dir=directory)
    try:
        with os.fdopen(handle, 'w', encoding='utf-8', newline='') as out:
            out.write(text)
            out.flush()
            os.fsync(out.fileno())
        if os.path.exists(path):
            os.chmod(temp, stat.S_IMODE(os.stat(path).st_mode))
        os.replace(temp, path)
    except BaseException:
        try:
            os.unlink(temp)
        except OSError:
            pass
        raise


def _load_sent_out(path):
    """The sent-out list at `path` ([] when it does not exist). Raises OSError or ValueError. Writes nothing."""
    entries = []
    if os.path.exists(path):
        try:
            with open(path, encoding='utf-8') as handle:
                entries = json.loads(handle.read())
            parse_sent(entries)
        except ValueError as error:
            raise ValueError('--sent-out file %s is not a valid sent list: %s' % (path, error))
    return entries


def _open_sent_out(path):
    """Load (or create) the sent-out list at `path` and return it. Raises OSError or ValueError.

    An existing file must parse with `parse_sent`; the file is rewritten as it stands, which also
    proves the directory is writable before anything is sent.
    """
    entries = _load_sent_out(path)
    _write_json_atomically(path, entries)
    return entries


def _now():
    return datetime.now(timezone.utc)


def _require_dated(options, entries, flag, consequence):
    """Raise ValueError (naming `flag`) when `entries` holds a record without a parseable `sent_at`."""
    missing = undated(entries)
    if missing:
        raise ValueError(
            '%s: %d record%s in --sent-out file %s ha%s no parseable sent_at (YYYY-MM-DDTHH:MM:SSZ), so %s; '
            'move that file aside, or add a "sent_at" to %s by hand'
            % (flag, missing, '' if missing == 1 else 's', options['sent_out'], 's' if missing == 1 else 've',
               consequence, 'it' if missing == 1 else 'them')
        )


def _quota_limit(options, entries, now):
    """Return (effective limit, deferred detail or None) for `send --quota`.

    The limit is min(--limit, quota balance). The detail is the quota wording, given only when the
    quota is what binds (a per-pass --limit that is as small or smaller keeps its own wording).
    Raises ValueError when `entries` holds a record without a parseable `sent_at`.
    """
    quota, window = options['quota'], options['quota_window_seconds']
    _require_dated(options, entries, '--quota', 'the sends in the window cannot be counted')
    sent = sent_in_window(entries, now, window)
    ramp = options['ramp_days']
    in_force = quota
    if ramp is not None:
        earliest = earliest_sent_at(entries)
        in_force = ramped_quota(quota, ramp, now, earliest)
    balance = remaining(in_force, sent)
    limit = options['limit']
    if limit is not None and limit <= balance:
        return limit, None
    if ramp is None:
        detail = 'over the quota of %d per %s seconds (%d already sent in that window)' % (quota, window, sent)
    else:
        detail = 'over the ramped quota of %d (day %d of %d, ceiling %d) per %s seconds (%d already sent in that window)' % (
            in_force, min(ramp_day(now, earliest), ramp), ramp, quota, window, sent)
    return balance, detail


def _sent_recorder(path, entries, stderr, clock=_now):
    """An `on_sent` callback that merges a record into `entries` and rewrites `path` each time.

    Each new record gets `sent_at`, `clock()` in UTC as YYYY-MM-DDTHH:MM:SSZ.
    """

    def record(entry):
        if any(isinstance(known, dict) and known.get('message_id') == entry['message_id'] for known in entries):
            return
        entry = dict(entry, sent_at=format_sent_at(clock()))
        entries.append(entry)
        try:
            _write_json_atomically(path, entries)
        except OSError:
            stderr.write('scout_mail send: this sent message was NOT recorded: %s\n' % json.dumps(entry))
            raise

    return record


def _send(args, stdin, stdout, stderr, clock=_now, sleep=time.sleep):
    token_failed = []  # the attempt numbers at which SCOUT_SMTP_TOKEN_COMMAND failed mid-pass
    options, problem = _parse_send_args(args)
    if problem:
        stderr.write('scout_mail send: %s\n' % problem)
        stderr.write(USAGE)
        return 2
    if options['chunk'] is not None:
        # Reads the settings (never runs the command) so a --chunk that cannot do anything is a usage error.
        try:
            has_command = token_command_setting() is not None
        except ConfigError as error:
            stderr.write('scout_mail send refused: %s\n' % error)
            return 3
        if not has_command:
            stderr.write('scout_mail send: --chunk needs SCOUT_SMTP_TOKEN_COMMAND (there is no token to refresh)\n')
            stderr.write(USAGE)
            return 2
    try:
        if options['source'] == '-':
            raw = stdin.read()
        else:
            with open(options['source'], encoding='utf-8') as handle:
                raw = handle.read()
        items = json.loads(raw)
        if not isinstance(items, list):
            raise ValueError('the batch must be a JSON list of items')
        suppressed = _read_suppress_files(options['suppress_files'])
        config = load_config() if options['send'] else None
        on_sent = None
        sent_entries = None
        if options['sent_out'] and options['send']:
            sent_entries = _open_sent_out(options['sent_out'])
            on_sent = _sent_recorder(options['sent_out'], sent_entries, stderr, clock)
        limit, limit_detail = options['limit'], None
        initial_wait = 0
        if options['quota'] is not None or options['gap_across_passes']:
            if sent_entries is None:
                # A dry run only reads the file: it predicts the real pass and writes nothing.
                sent_entries = _load_sent_out(options['sent_out'])
            now = clock()
            if options['quota'] is not None:
                limit, limit_detail = _quota_limit(options, sent_entries, now)
            if options['gap_across_passes']:
                _require_dated(options, sent_entries, '--gap-across-passes',
                               'the time since the last send cannot be known')
                initial_wait = gap_wait(sent_entries, now, options['min_gap_seconds'])
        on_delivered = None
        if options['append_sent'] and options['send']:
            # Found before the first message leaves: a Sent copy that can only fail is a misconfiguration.
            imap_config = load_imap_config()
            if _same_mailbox(imap_config.sent_mailbox, imap_config.mailbox):
                raise ValueError(
                    'SCOUT_IMAP_SENT_MAILBOX %r is the mailbox that is read for inbound mail'
                    % imap_config.sent_mailbox
                )
            on_delivered = lambda message: append_sent(imap_config, message.as_bytes())
        config_for_attempt = None
        if options['send'] and config.token_command is not None:
            # Run once before anything is sent, so a command that cannot work is found now (exit 3).
            try:
                first_token = fetch_token(config)
            except DeliveryError as error:
                raise ConfigError('%s; refused before anything is sent' % error) from None
            # The first chunk reuses that token when nothing is slept before the first send.
            cached = {'token': first_token if initial_wait == 0 else None}

            def config_for_attempt(attempt):
                try:
                    token = cached.pop('token', None) or fetch_token(config)
                except DeliveryError:
                    token_failed.append(attempt)
                    raise
                return dataclasses.replace(config, token=token)
        results = run_send_pass(
            items,
            config,
            send=options['send'],
            suppressed=suppressed,
            limit=limit,
            min_gap_seconds=options['min_gap_seconds'],
            initial_wait_seconds=initial_wait,
            sleep=sleep,
            on_sent=on_sent,
            on_delivered=on_delivered,
            limit_detail=limit_detail,
            config_for_attempt=config_for_attempt,
            chunk=options['chunk'] or 1,
        )
    except (OSError, ValueError, ConfigError) as error:
        # json.JSONDecodeError is a ValueError; ConfigError is a ValueError too.
        stderr.write('scout_mail send refused: %s\n' % error)
        return 3
    stdout.write(json.dumps(results, indent=2) + '\n')
    if options['gap_across_passes'] and not options['send'] and any(r['status'] == 'dry_run' for r in results):
        stderr.write('scout_mail send: would wait %g seconds before the first send\n' % initial_wait)
    copy_failures = [r for r in results if str(r.get('sent_copy', '')).startswith('failed')]
    for result in copy_failures:
        stderr.write(
            'scout_mail send: item %s WAS sent (%s) but its Sent copy was not filed (%s); do not send it again\n'
            % (result['id'], result['message_id'], result['sent_copy'])
        )
    if token_failed:
        stderr.write(
            'scout_mail send: SCOUT_SMTP_TOKEN_COMMAND failed before attempt %d; the items not attempted are deferred\n'
            % token_failed[0]
        )
    if token_failed or any(r['status'] == 'failed' for r in results):
        return 1
    return 4 if copy_failures else 0


def main(argv=None, stdin=None, stdout=None, stderr=None, clock=None, sleep=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    stdin = stdin or sys.stdin
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr
    if argv and argv[0] == 'send':
        return _send(argv[1:], stdin, stdout, stderr, clock or _now, sleep or time.sleep)
    if argv and argv[0] == 'sync':
        return _sync(argv[1:], stdin, stdout, stderr)
    if argv and argv[0] == 'sent-sync':
        return _sent_sync(argv[1:], stdin, stdout, stderr)
    if len(argv) != 2 or argv[0] != 'render':
        stderr.write(USAGE)
        return 2
    source = argv[1]
    try:
        if source == '-':
            raw = stdin.read()
        else:
            with open(source, encoding='utf-8') as handle:
                raw = handle.read()
        spec = json.loads(raw)
        text = render(build_message(spec))
    except (OSError, ValueError) as error:
        # MessageError and json.JSONDecodeError are both ValueError.
        kind = 'refused' if isinstance(error, MessageError) else 'error'
        stderr.write('scout_mail render %s: %s\n' % (kind, error))
        return 1
    stdout.write(text)
    return 0


if __name__ == '__main__':
    sys.exit(main())
