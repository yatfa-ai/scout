# scout_mail

Slices 1 to 11 of the email channel. Python standard library only (smtplib, imaplib, email,
mimetypes, socketserver for the tests); needs Python 3.10 or newer. Nothing here touches the database: the
only importer is `web-django/mailflow`, the scheduled inbox pass (`scout.mail.inbox`), the Sent-folder pass (`scout.mail.sent`) and the send pass (`scout.mail.send`, see the root
README), which puts `mail/` on `sys.path`, passes the sent drafts in as `SentRecord`s and hands approved drafts to `run_send_pass`.

## Dry run (never sends)

```sh
PYTHONPATH=mail python3 -m scout_mail render mail/examples/sample.json     # or "-" for stdin
```

Run it from the repository root: attachment paths in a spec are relative to the current
directory, and the sample spec's are written for the repository root. The dry run prints the RFC
5322 text with each attachment body elided to `[N bytes, type]` and opens no socket.

## Spec

`from`, `to` (one address or a list), `subject`, `body_text` are required. Optional: `body_html`
(an HTML alternative), `signature_text` (appended after a `-- ` line), `signature_html` (needs
`signature_text` and `body_html`; without it the text signature is carried into the HTML part),
`attachments` (file paths), `reply_to`, `in_reply_to`, `references` (headers only). Unknown keys,
CR or LF in any header value, addresses without a domain or with non-ASCII characters in the
address itself, an empty recipient list and a missing attachment are refused.

## Transport

`scout_mail.load_config(environ)` reads `SCOUT_SMTP_HOST`, `SCOUT_SMTP_PORT`,
`SCOUT_SMTP_SECURITY` (`starttls` default, `ssl`, `none`), `SCOUT_SMTP_USER` with one of
`SCOUT_SMTP_PASSWORD` or `SCOUT_SMTP_TOKEN` (setting both is refused), or with neither for an
anonymous relay, from the environment and from an optional git-ignored env file
(`SCOUT_ENV_FILE`, default `./.env`); the environment wins. `none` is refused unless the host is
loopback. A token authenticates as XOAUTH2 (SASL `AUTH XOAUTH2` instead of `LOGIN`); it
comes from the caller — Scout performs no OAuth exchange, and never stores or refreshes a token.
An access token lives about an hour, so a long send pass can set `SCOUT_SMTP_TOKEN_COMMAND` instead of
`SCOUT_SMTP_TOKEN`: a command line of the operator's own (an `oauth2l`, `gcloud auth print-access-token`
or `az account get-access-token` style helper, a script of theirs) that prints the token on the first
line of its stdout. It needs `SCOUT_SMTP_USER`, and it is refused together with `SCOUT_SMTP_TOKEN` or
`SCOUT_SMTP_PASSWORD` (exit 3 from `send`). `send --chunk N` runs it again before every chunk of N delivery
attempts (see "Send pass"). Scout only runs the operator's command, so the sentence above stays true: no OAuth
exchange, and no token is stored or refreshed by Scout. The command is split like a shell would split it but
run WITHOUT a shell, with a 30 second timeout, and takes nothing from drafts or the base. A non-zero exit, a
timeout, a command that cannot be started and an empty first line are failures; the message names the exit
status or the reason only, never what the command printed. `scout_mail.fetch_token(config)` is that run.
Its scope must authorize SMTP message submission for `SCOUT_SMTP_USER`: a token whose scope
does not cover submission is rejected at the `AUTH` step, before anything is sent.
`scout_mail.deliver(message, config)` sends `message.as_bytes()` and returns the
mapping of refused recipients. The only command that reaches it is the send pass (next section).
Neither the password nor the token appears in an exception message. Messages are built on a 7-bit policy, so a
non-ASCII body is transfer-encoded and goes out valid on a server that does not advertise
`8BITMIME`.

## Inbound classification

`scout_mail.classify(raw)` takes the raw RFC 5322 bytes of one message and returns a frozen
`Inbound`: `kind` (`reply`, `auto_reply`, `bounce` or `unrelated`), `reason` (the rule that
fired), `message_id`, `in_reply_to`, `references` (header order, angle brackets kept as written so
they compare equal to the Message-ID `build_message` emits), `from_addr` (bare, lowercase),
`subject` and, for a bounce, `bounced` (lowercased addresses), `permanent` and
`original_message_id`. It is pure: no network, no file, no database, and it never raises (empty,
header-less or garbage input is `unrelated`). Rules, first match wins:

1. `bounce`: a top-level `multipart/report` with `report-type=delivery-status`, or any
   `message/delivery-status` part. A DSN carries `Auto-Submitted: auto-replied`, which is why this
   rule runs first. `permanent` is true only when every recipient block says `Action: failed` with
   a `5.x.x` status; a delayed or mixed notice is not. A MAILER-DAEMON or postmaster sender
   without a delivery-status part is not guessed into a bounce.
2. `auto_reply`: `Auto-Submitted` present and not `no`; `Precedence` of `bulk`, `junk` or
   `auto_reply`; `X-Autoreply` or `X-Autorespond` present. `X-Auto-Response-Suppress` is not a
   signal.
3. `reply`: has `In-Reply-To` or `References`.
4. `unrelated`: everything else.

Classification is header-only. Which of our threads a message belongs to is decided by
`match_thread` (next section). A reply without threading headers lands as `unrelated`, so
`unrelated` means "no signal in this message's headers", not "proven not ours". Fetching mail is
the section after next; suppression is the "Suppression" section below, and the only other CLI
is `send` ("Send pass").

## Thread matching

`scout_mail.match_thread(inbound, sent)` takes the `Inbound` from `classify` and the sent messages
the caller knows, as `SentRecord(thread, message_id, to)`: `thread` is an opaque key the caller
chooses, `message_id` is the Message-ID `build_message` emitted (angle brackets kept) and `to` the
recipient addresses. It returns a frozen `ThreadMatch(thread, how, candidates)`. It is pure (no
network, file or database) and never raises: empty `sent`, or an `Inbound` with missing fields, is
`none`. Rules, first match wins:

1. `in_reply_to`: `inbound.in_reply_to` equals a record's `message_id`.
2. `references`: an entry of `inbound.references`, scanned from the last (nearest) to the first.
3. `bounce_original`: for a `bounce`, `inbound.original_message_id`.
4. `address`: only when no header matched. `reply`, `auto_reply` and `unrelated` use `from_addr`; a
   `bounce` uses each address in `bounced` (not its MAILER-DAEMON sender). Records whose `to`
   contains the address (case-insensitive) are candidates; exactly one distinct thread is `address`.
5. `ambiguous`: several distinct threads fit (by address, or the same Message-ID recorded under
   several threads): `thread` is None and `candidates` lists the keys, sorted. It never guesses.
6. `none`.

A header match wins even when the address points at another thread. Message-IDs compare after
stripping surrounding whitespace and are otherwise exact (the local part is case-sensitive). An
`unrelated` message with no header match is tried by `from_addr` like a reply.

An address match is weaker than a header match: `address` and `ambiguous` are the caller's signal
to hold the message for the operator instead of recording it against a thread. Persisting the
match is a later slice, and the package takes no database.

## Suppression

`scout_mail.suppressed_from(inbounds, already=())` returns a frozenset of lowercase, stripped
addresses: `already` (normalised) plus `bounced` of every `Inbound` with `kind == 'bounce'` and
`permanent is True`. Only permanent bounces count: a delayed or mixed notice, an `auto_reply`, a
`reply` and `unrelated` add nothing. It is pure and never raises on missing fields.

`scout_mail.check_recipients(message, suppressed)` raises `SuppressedRecipient(addresses)` when any
To or Cc address of the built message is in `suppressed` (case-insensitive). `addresses` is the
sorted list of offenders and the exception text names addresses only, never message content. The
whole message is refused; no recipient is silently dropped.

`deliver(message, config, suppressed=...)` runs that check before any socket is opened, over the
same To/Cc addresses it would send to; with the default `suppressed=()` behaviour is unchanged.

Persistence is the caller's job: this package keeps no suppression list, the set must be rebuilt
or stored by the caller. The ledger's contact points can supply it: `node bin/soc.mjs suppressed >
ledger-suppressed.txt` writes the `bounced` and `opted_out` addresses of the `email` channel (`--channel`
selects another), lowercase, sorted, one per line, which is the format below. `soc suppressed` refuses
(exit 3, nothing printed) when an address holds whitespace, a control character or a leading `#`, since
this reader would misread it. The
`send` command reads a set from files (`--suppress-file`, repeatable, one address per line), and `sync
--suppress-out` appends newly bounced addresses to one of them (see "Sync pass").

## Send pass

```sh
PYTHONPATH=mail python3 -m scout_mail send batch.json                       # dry run (default); "-" reads stdin
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --limit 3 --min-gap-seconds 600 \
    --suppress-file suppressed.txt
```

The batch comes from `node bin/soc.mjs mail-batch --from <address> --subject <subject>` (read-only: one item per approved `email` draft the hand-out serves, each with a `ledger` and the person's one active email address; a draft it cannot complete is refused on stderr and left out, exit 3), so `node bin/soc.mjs mail-batch --from a@b.c --subject s | PYTHONPATH=mail python3 -m scout_mail send -` is a dry run of it.

The pass's `--sent-out sent.json` journal is what records the send in the base. After a real pass, run
`node bin/soc.mjs mail-sent --file sent.json` (`--file -` reads stdin): for each entry it marks the draft
named by `ledger.draft` as sent through the same write `soc sent` makes, with the journal's `sent_at` as
the send time and `sent_url` = `mid:` + the Message-ID without its angle brackets, so `soc approved` and
`soc mail-batch` stop offering it. A draft already recorded with that Message-ID is `already` (re-running
a file writes nothing). An entry it cannot place (no `ledger.draft`, no such draft, a draft that is no
longer `approved`, a different `sent_url`, a `ledger.network` or `ledger.person` that disagrees with the
draft, an unparseable `sent_at`) is listed in `refused` with its Message-ID and recipients and never
guessed; the others are still recorded, in one transaction. It prints `{count, recorded, already,
refused}`; exit 0 when every entry is recorded or already, 3 when any is refused, 2 for an unusable file:

```sh
node bin/soc.mjs mail-batch --from a@b.c --subject s | PYTHONPATH=mail python3 -m scout_mail send - --send --sent-out sent.json
node bin/soc.mjs mail-sent --file sent.json
```

To suppress what the ledger knows, regenerate the file from it before each pass:

```sh
node bin/soc.mjs suppressed > ledger-suppressed.txt
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --suppress-file ledger-suppressed.txt
```

Limits: `soc suppressed` prints the whole list each run, so the file is rewritten whole. `--suppress-file`
may be repeated and the suppression set is the union of all the files (comments and blank lines skipped,
case-insensitive), so the ledger list and a file `sync --suppress-out` wrote stay separate:
`--suppress-file ledger-suppressed.txt --suppress-file sync-suppressed.txt`. A file that is missing or
unreadable exits 3 before any connection, naming it; none is skipped silently. The reverse direction
(a bounce found by `sync` becoming a `bounced` contact point) is `node bin/soc.mjs bounced --file
sync-suppressed.txt` (`--file -` reads stdin, `--channel` defaults to `email`, `--reason` replaces the default
status reason). It marks the `active` contact points of the file's addresses `bounced`, leaves `bounced` and
`opted_out` ones as they are, creates nothing for an address the ledger does not know (it is listed under
`unknown`), and prints `{channel, count, updated, already, opted_out, unknown}`; a re-run changes nothing.
The scheduled inbox pass in `web-django/mailflow` does the same for a permanent bounce it reads (the `suppress`
addresses of the sync report), inside its own write transaction; a delayed bounce changes nothing.

`scout_mail.run_send_pass(items, config=None, *, send=False, suppressed=(), limit=None,
min_gap_seconds=0, initial_wait_seconds=0, deliver_fn=deliver, sleep=time.sleep, on_sent=None, on_delivered=None,
config_for_attempt=None, chunk=1)` composes `build_message`, the suppression
check and `deliver` over a batch and returns a list of results, one per item in order. An item is
`{"id": str|int, "approved": true, "spec": <build_message spec>}` (or a `template` item, see
[Templates](#templates)): `id` is required and unique in the batch, and `approved` must be the
literal JSON `true`. Missing, `"true"` and `1` are refused and nothing is built or sent. An item
carries a `spec` or a `template`, not both and not neither.

**Dry run is the default.** Without `send=True` / `--send` no socket is opened and the SMTP settings
are never loaded; items are built and checked against the suppression set. With `--send` the SMTP
settings are required (`ConfigError`, exit 3, before any item is touched).

Result `{id, status, message_id, detail}`, `status` one of:

- `refused`: not approved, a bad or duplicate id (every occurrence of a duplicated id is refused), a
  spec `build_message` refuses, a template that cannot be filled, or a suppressed recipient. `detail`
  names addresses, field names and malformed tokens only, never a field value or message content.
- `dry_run`: built and checked, nothing sent.
- `sent`: accepted by the server; `detail` lists recipients the server refused while taking the rest.
- `failed`: `DeliveryError` (password or token scrubbed). The first failure stops the pass.
- `deferred`: not attempted, because the pass was over `limit` or an earlier send failed.

Every item is vetted before the first send, so a refused item is `refused` wherever it sits and never
aborts the others. `limit` bounds the real sends in a pass (a dry run applies it too, so its report
predicts the real pass); `min_gap_seconds` sleeps between consecutive real sends. Both are the
caller's numbers: the pass knows no campaign rules. The campaign cap, minimum gap and day rules stay
in `soc approved` (`bin/soc.mjs`), so pass the balance it reports as `--limit`.

The CLI prints the result list as JSON on stdout. Exit 0 when no item failed (refused and deferred
items do not count), 1 when any item failed, 2 for a usage error, 3 for a refused batch (unreadable
file, not a JSON list, bad suppress file, a `--quota` refusal) or missing SMTP settings, 4 when no item failed but a
`--append-sent` Sent copy did (see "Sent copy").

**Recording sends for `sync`.** An item may carry `"thread"` (a non-empty string or an integer, not a
boolean; default: the item's `id`), the caller's thread key; a bad one refuses the item. `run_send_pass(...,
on_sent=callback)` calls `callback({"thread", "message_id", "to"})` as soon as a real send is accepted
(before the next item and before the min-gap sleep), `to` being the To and Cc addresses. It is never
called for a dry run, a refused, failed or deferred item, and the result list is unchanged. On the
command line:

```sh
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --sent-out sent.json
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json
```

`--sent-out PATH` keeps a JSON list of those records: an existing file must parse as one (the same
rules as `sync --sent`, else exit 3 and nothing is sent), a missing file is created, an unwritable
path is exit 3 before any send. After EACH real send the record is merged in (skipped when its
message_id is already there) and the file is rewritten atomically (temp file plus `os.replace`), so a
crash or a later failed item loses no record of a message that left. If that rewrite itself fails
mid-pass, the record is printed on stderr and the pass stops with exit 3. The file is the whole
history you feed to `sync --sent`; two passes into one file accumulate. In a dry run the option is
accepted and nothing is written. Use one writer per file: concurrent send passes are last-write-wins.
The package stores nothing else.

**A quota across passes.** `--limit` is per pass, so two unattended passes of `--limit 20` send 40.
`--sent-out` records now carry `"sent_at"` (UTC, `YYYY-MM-DDTHH:MM:SSZ`, written by the CLI at each send;
`sync --sent` ignores it), and `send --quota N [--quota-window-seconds S]` counts them:

```sh
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --limit 20 --quota 40 --sent-out sent.json
```

`N` is a whole number, 0 or more, and `S` a positive number (default 86400, a day). `--quota` needs
`--sent-out` (else exit 2). The pass sends at most `min(--limit, max(0, N - sends in the window))`, the
window being the trailing `S` seconds: a record exactly `S` seconds old no longer counts, one second
younger does, and a record stamped in the future counts. The same limit applies in a dry run, which
only reads the file and writes nothing, so its report predicts the real pass. Items held back by the
quota are `deferred` with a detail that names the quota and the count already sent in the window (a
`--limit` that is the smaller of the two keeps its "per-pass limit" detail); without `--quota` nothing
changes. The count is conservative on bad history: if `--sent-out` holds a record with no parseable
`sent_at` (a file written before this slice, or any other form than the one above), `--quota` exits 3
before any connection or send and names how many; move that file aside, or add a `sent_at` to those
records by hand. `scout_mail.quota` (`sent_in_window`, `remaining`, `undated`) is the pure counting.
The quota is read once at the start of the pass and `--sent-out` has one writer at a time, so two
overlapping passes can overshoot it (and, with `--gap-across-passes` below, both read the file before either has sent, so they do not wait for each other).

**Warming a new mailbox up.** `--quota N` allows all N from the first pass. `send --quota N --ramp-days D`
lets the quota rise in 24-hour steps instead: the quota in force is `ceil(N * min(day, D) / D)`, where
`day` is 1 plus the whole 24-hour steps since the OLDEST `sent_at` in `--sent-out` (no record is day 1; a
record stamped in the future, a clock that stepped back, is also day 1). 30 over 5 days allows 6, 12, 18,
24 and 30 on days 1 to 5 and 30 afterwards; 10 over 3 days is 4, 7, 10 (rounded up). `D` is a whole number,
1 or more, and needs `--quota` (else exit 2). `N` stays the ceiling and the ramp only lowers it, as
`campaigns.ramp_days` does in the ledger; the sends in the `--quota-window-seconds` window are counted
against the quota in force. The step is a fixed 24 hours, independent of the window and of any timezone. A
deferred item says so: `over the ramped quota of 6 (day 1 of 5, ceiling 30) per 86400 seconds (6 already
sent in that window)`. A dry run applies the same ramp and writes nothing, and an undated record still
exits 3. Without `--ramp-days` nothing changes. The ramp clock is the oldest record in `--sent-out` (there is
no separate state file), so moving that file aside restarts the ramp. `scout_mail.quota`
(`earliest_sent_at`, `ramp_day`, `ramped_quota`) is the pure arithmetic.

**A minimum gap across passes.** `--min-gap-seconds` spaces sends inside one pass only, so two scheduled
passes can send back to back. `send --gap-across-passes` makes the gap hold across passes as well, from the
same `--sent-out` records:

```sh
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --min-gap-seconds 600 --sent-out sent.json --gap-across-passes
```

Before the first real send the pass sleeps what is left of `--min-gap-seconds` since the newest `sent_at`
in the file: `max(0, gap - (now - newest))`, never more than the gap, so a record stamped in the future
(a clock that stepped back) waits the whole gap. No record, or one at least a gap old, means no wait. The
flag needs `--sent-out` and a `--min-gap-seconds` above 0 (else exit 2), and, like `--quota`, exits 3 before
any connection when the file holds a record without a parseable `sent_at`. It works with `--quota`. The
wait is a real sleep of up to `--min-gap-seconds`, so a scheduler's own timeout must allow it. The sleep
happens once, immediately before the first delivery attempt: not in a dry run, and not when every item is
refused or deferred. A dry run reads the file, sleeps nothing and prints
`scout_mail send: would wait N seconds before the first send` on stderr. Without the flag a pass never waits
before its first send, so existing schedules do not start sleeping. `scout_mail.quota` (`latest_sent_at`,
`gap_wait`) is the pure arithmetic, and `run_send_pass(..., initial_wait_seconds=N)` the one sleep.

**A fresh token per chunk.** With `SCOUT_SMTP_TOKEN_COMMAND` set (see "Transport"), a real pass fetches a token
from that command before the first delivery attempt of every chunk of `--chunk N` attempts (a whole number, 1 or
more; default 1, a token per message; `--chunk` without the command is exit 2):

```sh
SCOUT_SMTP_USER=me@example.org SCOUT_SMTP_TOKEN_COMMAND='my-token-helper --scope smtp' \
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --chunk 20 --min-gap-seconds 120 --sent-out sent.json
```

The fetch comes after the `--min-gap-seconds` sleep and the `--gap-across-passes` wait, so the token is as fresh as the
moment the message leaves. The command is also run once before anything is sent: one that fails, times out or
prints nothing exits 3 (`refused before anything is sent`) with no connection opened, and its token serves the
first chunk when the pass does not wait before the first send. A failure at a later chunk stops the pass like a
failed delivery: the items not attempted are `deferred` with a detail naming `SCOUT_SMTP_TOKEN_COMMAND` (never
the token or the command's output), the exit is 1, and what was already sent is already in the `--sent-out`
journal. Choosing N is the operator's: N times `--min-gap-seconds` (plus the time a send takes) must stay under
the token's lifetime; Scout does not compute it. A dry run never runs the command. The IMAP login of
`--append-sent` and `sync` has its own `SCOUT_IMAP_TOKEN_COMMAND` (see "Inbound fetch"), run once per IMAP
connection. `run_send_pass(...,
config_for_attempt=callback, chunk=N)` is the hook: `callback(attempt)` (the 1-based attempt number of the first
attempt of each chunk) returns the config for that chunk, and raises `DeliveryError` to stop the pass.

**Filing the Sent copy.** `send ... --send --append-sent` calls `append_sent` for each real send, and
`run_send_pass(..., on_delivered=callback)` is the hook under it; see "Sent copy".

**Ledger passthrough.** An item may carry `"ledger": {"network": "linkedin", "person": "p-ann", "draft": "12",
"url": "https://…"}`: strings only, keys limited to `network` (required when `ledger` is present), `person`, `draft`
and `url`, none empty. Any other key, a non-string value or an empty one refuses that item (the detail names the
key, never the value). `--sent-out` copies it into the item's record as `ledger`, `parse_sent` reads it back into
`SentRecord.ledger`, and `sync --replies-out` uses it (see "Sync pass"). `scout_mail` never judges the values: the
network vocabulary belongs to the database, and `soc inbound` is its judge. A record without a `ledger` behaves as before.

Not here: reading addresses from the ledger, recording a ledger copy of sends in a database
(a later slice), making the gap across passes automatic (it is opt-in: `--gap-across-passes`), and working-hours rules.

## Templates

```sh
PYTHONPATH=mail python3 -m scout_mail send mail/examples/template-batch.json    # dry run
```

One batch can carry one template and per-target fields instead of one fully built spec per
recipient. An item gives `template` (a `build_message` spec whose text holds placeholders) and
optionally `fields` (a JSON object, default `{}`, keys `[a-z][a-z0-9_]*`, string values) and `to`
(one address or a list). The item's `to` supplies the recipient, so the template must not carry
its own (refused as ambiguous). `scout_mail.template.fill_spec(template, fields)` fills it, then
the usual `build_message` and suppression checks run.

- **Syntax**: `{{field}}` with `field` matching `[a-z][a-z0-9_]*`, the same rules as the ledger's
  templates (`lib/template.mjs`). `{{Name}}`, `{{ name }}`, `{{}}`, `{{a-b}}`, `{{{x}}}` and a stray
  `{{` or `}}` are malformed and refuse the item; a lone `{` or `}` is plain text.
- **Single pass**: a value containing `{{x}}` is inserted literally, never expanded again.
- **Which keys are filled**: `subject`, `body_text`, `body_html`, `signature_text`,
  `signature_html` only. `from`, `to`, `reply_to`, `attachments`, `in_reply_to` and `references`
  are copied as written, and a `{{` in one of them is refused as malformed.
- **Escaping**: a value going into `body_html` or `signature_html` is `html.escape`d. Text parts
  and the subject get the raw value (a line break landing in the subject is refused by
  `build_message`).
- **Refusals**: a missing field refuses that item only (siblings still go, a dry run reports it).
  The detail lists the missing field names once each, in order, or the malformed token. A
  non-string field value is refused (stricter than the Node renderer, which stringifies).
  Field values never appear in a detail.
- **Approval is attested, not verified**: `approved` is still the literal `true` per item and
  means the caller attests the template was approved. This package reads no ledger and cannot
  check it.

Everything else (statuses, `limit`, `min_gap_seconds`, `thread`, `--sent-out`, suppression, exit
codes) works as for a `spec` item, and a `spec` item behaves exactly as before. Not here: reading
templates or people from the ledger (it has no email column), and checking that a template is
approved.

## Inbound fetch

`scout_mail.load_imap_config(environ)` reads `SCOUT_IMAP_HOST`, `SCOUT_IMAP_PORT` (default 993 for
`ssl`, 143 for `starttls` and `none`), `SCOUT_IMAP_SECURITY` (`ssl` default, `starttls`, `none`;
`none` only for a loopback host), `SCOUT_IMAP_USER` with exactly one of `SCOUT_IMAP_PASSWORD` or
`SCOUT_IMAP_TOKEN` or `SCOUT_IMAP_TOKEN_COMMAND` (setting more than one is refused), and
`SCOUT_IMAP_MAILBOX` (default `INBOX`; `SCOUT_IMAP_SENT_MAILBOX` is covered under "Sent copy"), with the same env-file and empty-is-unset rules as the SMTP
settings. A token authenticates as XOAUTH2 (SASL `AUTHENTICATE XOAUTH2` instead of `LOGIN`); it
comes from the caller — Scout performs no OAuth exchange, and never stores or refreshes a token.
Its scope must authorize IMAP mailbox read for `SCOUT_IMAP_USER`: the fetch is read-only by
construction (`EXAMINE`, `BODY.PEEK`), so read is the only scope the sync pass needs. When `send
--append-sent` files the Sent copy, the send pass loads these same `SCOUT_IMAP_*` settings and
the token must additionally authorize IMAP `APPEND` into `SCOUT_IMAP_SENT_MAILBOX` (default
`Sent`); that copy is `append_sent`'s own send-pass session, documented under "Sent copy", not
the read-only fetch — the "no `STORE`, `EXPUNGE`, `DELETE` or `APPEND` is ever sent" guarantee
below covers the sync pass, which never appends. A token without the read scope is rejected at
`AUTHENTICATE`, before anything is fetched; one without `APPEND` fails only the copy, under the
Sent-copy contract: the item stays `sent`, its result carries the scrubbed `"sent_copy"`
failure, and the exit is 4 when no item failed (1 wins when one did).

An OAuth access token lives about an hour, so a fixed `SCOUT_IMAP_TOKEN` stops working under the scheduled
inbox pass. `SCOUT_IMAP_TOKEN_COMMAND` is the IMAP counterpart of `SCOUT_SMTP_TOKEN_COMMAND`: a command line
the operator configures that prints a fresh access token on the first line of its stdout. It needs
`SCOUT_IMAP_USER` and is refused beside `SCOUT_IMAP_PASSWORD` or `SCOUT_IMAP_TOKEN`; a value that cannot be
parsed as a command line is refused at load. `fetch_new` and `append_sent` run it once for every connection
they open, before connecting, and log in (and scrub errors) with that token; nothing is cached or stored, so
the next connection runs it again (`run_inbox_pass` opens up to one connection per batch). The command is run
without a shell (split with `shlex.split`), its first stdout line stripped is the token, and it has 30 seconds.
A non-zero exit, a timeout, a command that cannot be started or one that prints no usable token raises
`FetchError` naming `SCOUT_IMAP_TOKEN_COMMAND` and the exit status or reason only, never the command's output
or a token, before any connection is opened; `sync`, the sent pass and the scheduled inbox pass treat it as an
ordinary fetch failure (the inbox pass records `fetch_error` and leaves the cursor where it was).

`scout_mail.fetch_new(config, after_uid=0, limit=100, since=None)` logs in, opens the mailbox read-only and
returns a `FetchResult(uidvalidity, messages, start_after_uid)`: `start_after_uid` is the UID the fetch started
above (`after_uid`, or the one `since=<datetime.date>` resolved; see "Sync pass"); `messages` is a list of `(uid, raw_bytes)` for
the messages with a UID above `after_uid`, oldest first, at most `limit` of them. The raw bytes are
what `classify` takes. The module neither stores nor interprets the cursor: the caller keeps the pair
(`uidvalidity`, highest UID processed) and passes the UID back as `after_uid`. If `uidvalidity`
differs from the stored one, the stored UIDs are meaningless and the caller must start over; pass it as `expect_uidvalidity` and `fetch_new` raises `UidValidityChanged` (a `FetchError` carrying `.uidvalidity`) right after opening the mailbox, before any `UID SEARCH` or `UID FETCH`. To
catch up on a large mailbox, call again with the highest UID returned until a call returns nothing.

It is read-only by construction: the mailbox is opened with `EXAMINE`, messages are fetched with
`BODY.PEEK[]` (so `\Seen` is never set), and no `STORE`, `EXPUNGE`, `DELETE` or `APPEND` is ever
sent. Failures raise `FetchError` with the credential scrubbed: the password and its base64 forms,
or in token mode the token, the base64 of the token and the base64 of its whole XOAUTH2 SASL
string. `python3 -m scout_mail sync` is the command over it (see "Sync pass"); there is no IDLE.

## Sent copy

SMTP delivery hands a message to a relay; on most hosts that does not put a copy in the operator's
Sent folder, so mail Scout sends is invisible in their mailbox. `scout_mail.append_sent(config, raw,
mailbox=None, timeout=...)` closes the gap: `raw` is the bytes `build_message(...).as_bytes()`
returns, and it is filed with IMAP `APPEND` flagged `\Seen`. It returns `None`.

The folder is `SCOUT_IMAP_SENT_MAILBOX` (default `Sent`; read with the same env-file and
empty-is-unset rules, printable ASCII only; it is `config.sent_mailbox`). An explicit `mailbox`
argument wins. Many hosts name it differently (`Sent Items`, `INBOX.Sent`), so set it for yours.
The login is the same `SCOUT_IMAP_*` one `fetch_new` uses (the same credential choice), and the
commands sent are exactly `CAPABILITY`, `LOGIN` or `AUTHENTICATE XOAUTH2` (per the configured
credential), `APPEND` and `LOGOUT` (plus `STARTTLS` in starttls mode): nothing is selected,
read, flagged or deleted. `fetch_new` is untouched and stays read-only; the two live in separate
modules on purpose.

**When to call it is the caller's choice.** Some providers file SMTP-sent mail in
Sent themselves, and an `APPEND` there would create a duplicate; others do not. Nothing appends
unless you ask: the library never calls `append_sent` by itself, and the one command that does is
`send --append-sent`, which is opt-in for exactly this reason. Check how your provider behaves
before turning it on.

**`send --append-sent`.** In a real send (`--send`) each message accepted by SMTP is then filed with
`append_sent(imap_config, message.as_bytes())`, the same bytes SMTP carried:

```sh
PYTHONPATH=mail python3 -m scout_mail send batch.json --send --append-sent --sent-out sent.json
```

- Before anything is sent the `SCOUT_IMAP_*` settings are read; missing settings, or a
  `SCOUT_IMAP_SENT_MAILBOX` that is the same mailbox as `SCOUT_IMAP_MAILBOX`, exit 3 with nothing
  sent. A folder that does not exist is only found at the first append (it is not created).
- The `--sent-out` record is written first, then the copy. A failed copy never un-sends and never
  stops the pass: the item stays `sent`, its result gains `"sent_copy": "failed: <text>"` (the text
  is password- or token-scrubbed; message content is never logged), a stderr line says the message WAS sent
  and must not be sent again, and the exit code is 4 when no item failed (1 wins when one did).
  A filed copy reads `"sent_copy": "filed"`. Without the flag the key is absent.
- In a dry run the flag is accepted: no IMAP settings are read, no connection is made, nothing is
  appended.

There is no retry of a failed copy and no command that re-appends from a `--sent-out` file.

Failures raise `FetchError` with the credential scrubbed — the password (and its quoted and base64
forms), or in token mode the token and its base64 forms — among them a
refused login and a folder that does not exist (the server's text is in the message; the folder is
not created for you). Appending to the mailbox `fetch_new` reads (`config.mailbox`) is refused before
any connection, because the copy would come back as inbound mail. If SMTP delivery succeeded and the
append failed, the message *was* sent: do not send it again, retry or report the append alone.

## Sync pass

```sh
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json --cursor-file cursor.json --since 2026-01-31   # first run: start at a date
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json --cursor-file cursor.json                      # every later run: the file is the start
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json --after-uid 0                                  # a deliberate full read of the mailbox
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json --after-uid 41 --uidvalidity 7 \
    --limit 50 --suppress-file suppressed.txt --suppress-out suppressed.txt
```

A `sync` must be told where to start: `--after-uid N`, `--since YYYY-MM-DD`, or an existing
`--cursor-file`. With none of them it exits 2 before any connection (no IMAP settings are needed to be
refused), and the refusal text names both options. There is no default of "from UID 0": reading a whole
mailbox is `--after-uid 0`, said on purpose.

`--since YYYY-MM-DD` (a strictly parsed UTC date; not combinable with `--after-uid`) is resolved once, on the
first run, on the same read-only `EXAMINE` connection the pass already uses: `UID SEARCH SINCE d-Mon-yyyy`, and
the start is the lowest matching UID minus one (so a message with an older date at a higher UID is read too).
IMAP `SINCE` is **date-granular** and compares the server's `INTERNALDATE` (the day it arrived, in the
server's time zone), not the `Date` header, so the first run can include messages from up to a day before
the date you meant. When nothing matches, the start is the mailbox's current **highest** UID (never 0), so the
cursor written afterwards makes the next run read only what arrives later; an empty mailbox starts at 0.

`scout_mail.run_sync_pass(config, sent, after_uid=0, uidvalidity=None, limit=100, *,
fetch_fn=fetch_new, already_suppressed=(), since=None)` runs `fetch_new`, then `classify` and `match_thread` on
each message, and returns a plain report dict:

    {"uidvalidity": 7, "after_uid": 44,
     "messages": [{"uid", "kind", "reason", "message_id", "from_addr", "subject", "text", "date",
                   "thread", "how", "candidates", "bounced", "permanent"}],
     "suppress": ["bob@y.example"]}

- `after_uid` is the highest UID actually returned, or the one you passed (or `since` resolved) when nothing new came back.
  `fetch_new` silently drops a message expunged between its search and fetch, so the cursor is never
  inferred from the range asked for. Store it and pass it to the next call.
- `thread`, `how` and `candidates` are `match_thread`'s verdict against `sent`, the caller's list of
  `SentRecord`s (on the command line a JSON list of `{"thread", "message_id", "to": [...]}` in
  `--sent`, `-` for stdin). An ambiguous address gives `thread: null` and the keys in `candidates`.
- `text` is the first `text/plain` part, decoded, line endings as LF, stripped (`null` when there is none); `date` is
  the Date header as UTC `YYYY-MM-DD HH:MM` (`null` when absent or unparseable).
- `bounced` and `permanent` are filled for a `bounce` only (`[]` and `null` otherwise).
- `suppress` is the sorted list of addresses newly suppressed by this pass: permanent bounces only (a
  delayed bounce adds nothing), minus `already_suppressed` (the union of the `--suppress-file` files, one address per
  line each, the files `send` reads; the flag may be repeated, and a missing or unreadable file exits 3 before any connection, naming it). `--suppress-out PATH` records them: after a successful pass the
  addresses PATH does not already hold (compared stripped and lowercase) are appended, one lowercase
  address per line, sorted. Existing lines (comments, blank lines, original casing) are kept as they
  are, and the file is replaced atomically (temp file in the same directory, `fsync`, `os.replace`).
  PATH is normally one of the `--suppress-file` files, so the next `send` reads what `sync` found. With
  nothing to add nothing is written, and a missing PATH is not created. The report is the same with or
  without the option.
- `uidvalidity` given and different from the server's: nothing is fetched (no `UID SEARCH`, no `UID
  FETCH`) and `UidValidityMismatch` is raised with the new value in `.uidvalidity`.

`--replies-out PATH` writes the replies the pass matched as `soc inbound --file` lines, so a reply reaches the
ledger without being re-typed:

```sh
PYTHONPATH=mail python3 -m scout_mail sync --sent sent.json --cursor-file cursor.json --replies-out r.jsonl
soc inbound --file r.jsonl
```

A message becomes a line when it is a `reply` (not an `auto_reply`, `bounce` or `unrelated` message), matched to
exactly one thread, has a Message-ID and non-empty `text`, and the LAST `--sent` record of that thread that carries
a `ledger` exists. The line is `network`, `text`, `ts` (the `date`, left out when null), `kind: "reply"`, `person`,
`draft` and `url` (from the ledger, when present) and `id`: `mail-` plus the first 16 hex digits of the sha256 of the
Message-ID, so a replayed message is the same row, and `soc inbound` stores it once. Lines whose `id` PATH already
holds are not added (other lines are kept as they are); PATH is replaced atomically and only when something is new,
and a missing PATH is not created for nothing. The printed report is identical with or without the flag. Messages
left out are counted on one stderr line by reason. Owner calls: mail never picks the network (the operator's
`ledger.network` is passed through, and the database is the only judge; `soc inbound --file` also accepts an `address` key in place of `person`, resolved through the ledger's contact points, which a later mail slice may emit for a reply whose thread has no ledger — this version does not emit it); auto-replies are excluded (a stored inbound
row would make the person read as awaiting a reply in `soc needs-reply`); bounces are slice 17's; the quoted original
stays in `text` as received; a thread shared by two sends takes the newest ledger. PATH must be a UTF-8 file in a
writable directory (else exit 3 before any connection) and must differ from `--sent`, `--suppress-file`,
`--suppress-out` and `--cursor-file` (else exit 2). A write failure exits 4 with the report printed, stderr naming
the reply ids, and the cursor NOT advanced, so the next run meets the same messages again. One writer at a time.

The pass is read-only like `fetch_new` (`EXAMINE`, `BODY.PEEK[]`, no `STORE`, `EXPUNGE` or `APPEND`),
never calls `append_sent` (only `send --append-sent` does), and needs no SMTP settings. The `--sent` file is the one `send --sent-out`
writes (see "Send pass"); its `thread` key is the caller's (the item's `thread`, default its `id`). The CLI writes the suppress file only when `--suppress-out` is given and the UID cursor file
only when `--cursor-file` is given (below). Exit 0 ok, 1 `FetchError`
(password or token scrubbed; nothing is written), 2 usage, 3 refused (unreadable or badly shaped `--sent` or
suppress file, UIDVALIDITY changed, missing `SCOUT_IMAP_*` settings, or a `--suppress-out` or
`--cursor-file` PATH that is not a valid UTF-8 file or whose directory is missing or not writable; all
before any connection), 4 the report was printed but `--suppress-out` could not be written (stderr
names the addresses not recorded; add them to the file yourself; the cursor is not advanced) or
`--cursor-file` could not be written (stderr names the pair to store yourself). One writer per file, as
for `--sent-out`.

`--cursor-file PATH` keeps the UID cursor between unattended runs. The file is one JSON object,
`{"uidvalidity": 7, "after_uid": 44}`: non-negative integers, no booleans, exactly those two keys. A
missing file is a first pass: it takes `--since` or `--after-uid` (one of them is required), with no UIDVALIDITY check. An existing file must parse and match
that shape, and its directory must exist and be writable, else exit 3 before any connection; a bad file
is refused, never treated as "start over". After a successful pass, and after `--suppress-out` has been
recorded, the report's pair is written atomically (temp file, `fsync`, `os.replace`) when the file is
missing or the pair changed, so a first pass over an empty mailbox still pins UIDVALIDITY. A
`--suppress-out` failure (exit 4) and a `FetchError` (exit 1) leave the cursor as it was. If the server
reports another UIDVALIDITY the pass exits 3 with the file untouched and nothing fetched; stderr names the
file; to start again move it aside and give `--since` or `--after-uid` (there is no automatic reset). Once the
file exists it is the start, so `--since` and `--after-uid` are refused with it (exit 2, file untouched), and
`--uidvalidity` is never combinable with `--cursor-file` (exit 2). One mailbox per file, one writer at a time (no locking).

Not here: running `soc inbound` from `scout_mail`, persisting messages, threads or suppressions in a database,
un-suppressing an address, appending a Sent copy (`sent-sync` below reads the Sent folder, it does not write it), working-hours rules, and any admin action.

## Sent-folder pass (`sent-sync`)

`sync` reads the inbound mailbox; the owner's own answers, written by hand in a mail client, live in the
Sent folder and nowhere in Scout. `python3 -m scout_mail sent-sync` is `sync`'s twin over
`SCOUT_IMAP_SENT_MAILBOX` (`config.sent_mailbox`): `scout_mail.run_sent_pass(config, sent, after_uid=0,
uidvalidity=None, limit=100, *, fetch_fn=fetch_new, since=None)` calls the same read-only `fetch_new` on
`dataclasses.replace(config, mailbox=config.sent_mailbox)` (`EXAMINE`, `BODY.PEEK[]`, nothing else) and
`hand_lines(report, sent)` (pure) turns the report into `soc outbound --file` lines. `append_sent` stays the only
writer of the folder.

```sh
PYTHONPATH=mail python3 -m scout_mail sent-sync --sent sent.json --sent-cursor-file sent-cursor.json --hand-out hand.jsonl --since 2026-01-31   # first run
PYTHONPATH=mail python3 -m scout_mail sent-sync --sent sent.json --sent-cursor-file sent-cursor.json --hand-out hand.jsonl                      # every later run
soc outbound --file hand.jsonl
```

- **`--sent`** is the journal `sync` reads (`send --sent-out`). A Sent message whose Message-ID equals a journal entry's
  is a message `scout_mail send` sent (copied there by `--append-sent`, or filed by the provider): `soc mail-sent`
  already recorded it, so it is counted as an own send and never written.
- **Only header matches are written.** The report entry is `sync`'s without the bounce fields, plus `to_addr` (the
  first To address, lowercase) and `own_send`. A line is written when the message is a `reply` (it carries In-Reply-To
  or References) whose header equals a journal Message-ID (`how` is `in_reply_to` or `references`), the thread's LAST
  `--sent` record carrying a `ledger` exists, the text is non-empty, the Message-ID is present and the Date parses.
  An address match, an ambiguous match, no match, a brand-new hand thread (no threading header) and everything else
  is counted on one stderr line by reason, never written: on a SENT message the address fallback would compare the
  owner's own From address, so matching by recipient address is a later slice's decision, not this one's.
- **The line** is `network`, `person` or `address`, `text`, `ts`, `id`. `network` and `person` come from that ledger
  (the ledger is `send`'s: `network` required, `person`, `draft`, `url` optional; `draft` and `url` are not carried: an
  out interaction filed by hand has no draft). A ledger without a `person` gives `address`, the message's first To
  address, which `soc outbound --file` resolves through contact points (never an invented person; exit 3 and nothing
  stored when there is none). `ts` is the Date header in UTC, `YYYY-MM-DD HH:MM`: a message without a parseable Date is
  counted, never written, because the funnel's stage boundary reads `ts` and a default would misfile the touch. `id` is
  `mailout-` and the first 16 hex digits of the sha256 of the Message-ID (a prefix of its own, so these ids and the
  inbound `mail-` ids cannot meet). Lines whose `id` PATH already holds are not added; PATH is replaced atomically and
  only when something is new.
- **The start and the cursor are `sync`'s rules.** A first run needs `--since YYYY-MM-DD` or `--after-uid N` (never a
  UID-0 default); an existing `--sent-cursor-file` (the same `{"uidvalidity": N, "after_uid": N}` file) is the start and
  refuses both (exit 2); `--uidvalidity` never goes with it (exit 2). Keep it apart from `sync`'s `--cursor-file`: the two
  folders have UIDs and a UIDVALIDITY of their own. The cursor is written LAST, only after `--hand-out` was.
- **Refusals.** `SCOUT_IMAP_SENT_MAILBOX` equal to `SCOUT_IMAP_MAILBOX` is exit 3 before any connection (as
  `append_sent` refuses the same). A UIDVALIDITY change is exit 3 with the cursor file untouched (move it aside and give
  a start to begin again). `--hand-out` must differ from `--sent` and `--sent-cursor-file` (exit 2), and must be a UTF-8
  file in a writable directory (else exit 3 before any connection).
- **Exit** 0 ok, 1 fetch failed, 2 usage, 3 refused, 4 the report was printed but `--hand-out` or `--unrecorded-out` could not
  be written (stderr names the ids; the cursor is NOT advanced) or `--sent-cursor-file` could not be written (stderr names the pair).

### Unrecorded sends (`--unrecorded-out`, `soc unrecorded`)

A message the owner sent by hand that no thread header matches (a brand-new hand thread, a reply the journal does not
know, a header-matched one whose thread has no ledger) is counted by `--hand-out` and never filed, so that person still
looks untouched. `--unrecorded-out PATH` writes those messages for a human decision; nothing is filed on a guess.

```sh
PYTHONPATH=mail python3 -m scout_mail sent-sync --sent sent.json --sent-cursor-file sent-cursor.json --hand-out hand.jsonl --unrecorded-out unrecorded.jsonl
soc unrecorded --file unrecorded.jsonl        # flags them against contact points; files nothing
soc unrecorded                                # the flagged ones, oldest first
soc unrecorded confirm <id> [--person <id>]   # files ONE out interaction (email, dm) and marks it filed
soc unrecorded dismiss <id>                   # never ask again
```

- **The line** is `id` (the same `mailout-` id `--hand-out` uses, so a later header-matched filing of the message is a
  no-op), `message_id`, `to` (every To address, lowercase), `subject`, `text`, `ts` (the Date in UTC, `YYYY-MM-DD HH:MM`).
  A message is written when it has a Message-ID, at least one To address and a parseable Date, and is neither an own
  send nor one `--hand-out` files. Cc and Bcc are not read. The report entry gains `to_addrs` beside `to_addr`.
- **The file rules are `--hand-out`'s**: lines whose `id` PATH already holds are not added, PATH is replaced atomically
  and only when something is new, it must be a UTF-8 file in a writable directory (exit 3 before any connection) and
  differ from `--sent`, `--sent-cursor-file` and `--hand-out` (exit 2). A write failure is exit 4 and the cursor is NOT
  advanced. stderr prints how many lines were written. Read-only on the mailbox.
- **`soc unrecorded --file`** (console only, not part of contract v1) validates the whole file first (a bad line is exit 2
  naming it), then writes in one transaction. A message the base already knows (an interaction with that id, or a draft
  whose `sent_url` is `mid:<Message-ID>`) is skipped. Recipients are matched to `email` contact points of any status: a
  free-mail domain (`lib/free-mail.mjs`: gmail.com, outlook.com, icloud.com, ...) by the FULL address only, any other
  domain by the domain. One matching person is stored as `candidate_person`; several persons are stored flagged with no
  candidate; no contact point at all is not stored and counted as `no_contact_point`. A stored item (flagged, dismissed or
  filed) is never re-flagged by a replay. The table is `unrecorded_sends` (in `soc export` and the importer).
- **`confirm`** needs `--person` or the stored candidate (exit 3, nothing written, otherwise or when the id is not
  `flagged`); it does not carry `in_reply_to`. The add-on runs the flagging step unattended (below); `confirm` and
  `dismiss` stay the owner's.

`examples/mail-sync-addon.mjs` runs this as an optional second pass after the inbound one (`MAIL_SENT_CURSOR` +
`MAIL_HAND_OUT`), so one cron line keeps the base equal to the mailbox and the Sent folder. Adding `MAIL_UNRECORDED_OUT`
(a file of its own, only with that pair) gives the same `sent-sync` call `--unrecorded-out`, then runs
`soc unrecorded --file` (flag only) and prints the batch counters and how many flagged messages await the owner, with the
`soc unrecorded` / `confirm` / `dismiss` hint; the add-on never confirms or dismisses.

## Tests

```sh
python3 -m unittest discover -s mail/tests -t mail     # from the repository root
```
