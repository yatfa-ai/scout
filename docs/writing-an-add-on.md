# Writing an add-on

This is the guide to writing an add-on: a program outside this repository that takes approved work
from Scout, carries it out, and reports what happened. [`add-ons.md`](add-ons.md) is the reference —
every command, what withholds work, the exit codes — and this file is how you get from it to a
running program. It walks one example end to end,
[`examples/outbox-addon.mjs`](../examples/outbox-addon.mjs): the whole cycle in one file, with a
folder for its channel instead of a network.

## Where an add-on lives, and why outside this repository

An add-on is a separate program in a repository of its own, maintained by whoever runs it. Scout is
the queue and the record: it keeps the drafts, the approval, the send log and the replies, and it
never contacts a social network. Everything that does contact one — posting the comment, reading the
thread, holding the session — belongs to the add-on, for three reasons:

- **The platform's terms are the add-on's business.** What may be automated, how fast, and under
  which account is a question about the network being posted to, and the answer belongs to the
  person who runs the sender. Scout keeps no opinion about it and takes no part in it.
- **The credentials stay with the add-on.** The add-on registry stores a name, a flag, two limits and
  a line of prose — no credential column of any kind, by decision (`schema.sql`, the `addons` table).
  An add-on's keys live in the add-on's own environment.
- **The two can change independently.** A stop that pauses an add-on is one flag in the registry; a
  schema change here moves no sender, and a sender that is rewritten moves no draft.

`examples/outbox-addon.mjs` sits in this repository, but it is documentation: nothing installs it and
Scout never runs it. Copy it into your own repository and replace its channel with the real one.

## Installing, and where the configuration lives

An add-on needs a checkout of this repository, with its dependencies installed once — `npm install`,
because `soc` imports `pg` and a bare clone cannot start — and runs the console from it:

```sh
node <checkout>/bin/soc.mjs <command>
```

- **`SCOUT_DIR` is the convention for that path**, the one `scout-ext/lib/scout.mjs` reads: one
  variable holding the checkout, joined to `bin/soc.mjs` on every call. Give it an absolute path —
  `scout-ext` resolves a relative one from its own root, the example from the current directory, and
  neither is worth debugging.
- **`DATABASE_URL` reaches `soc` by the environment.** `lib/db.mjs#loadEnv` reads it from the
  environment first and from Scout's own `.env` second, so an add-on that spawns `soc` with the
  environment it inherited needs no connection string of its own. An add-on that scrubs the
  environment must pass `DATABASE_URL` through, or `soc` exits 1 before it runs a statement.
- **Never commit either.** Scout's `.env` is git-ignored, and an add-on's own repository owes its
  configuration the same: no connection string, no session cookie, no token in a tracked file.
- **Keep the add-on's configuration in the add-on's repository.** The example takes its four
  variables from the environment and reads nothing else; its channel, its pace and its credentials
  are its own, and Scout has no column for any of them.

## Register first, and name yourself on every call

```sh
node bin/soc.mjs addon --name my-runner --note "comments on LinkedIn"
```

That registers the add-on. Called again with the same `--name` it updates that add-on and never
makes a second one; `soc addons` prints the registry. **Do this before the first hand-out**: a name
Scout does not know is refused with exit 3 on `soc approved --addon <name>` and on all three reports.

**Pass `--addon <name>` on every call.** On the hand-out it is what makes the registry apply — the
pause, the daily cap and the minimum gap are checked only when the flag is there. On `soc sent`,
`soc failed` and `soc inbound` it is what attributes the report: without it the row is stored with
`addon` NULL, attributed to nobody, and counted against no add-on's cap.

⚠️ **An unknown flag is refused, not ignored.** Each of the eight contract commands accepts exactly
the flags its `soc help` line names, and any other `--flag` is a usage refusal: exit 2, one line on
stderr naming the unknown flag and the flags that command accepts, nothing on stdout and nothing
written — the check runs before the command, so it can neither hand work out nor store a report. A
misspelled `--addon` therefore no longer runs as if you had named nobody: `soc approved --addonn
real-name` exits 2 with nothing handed out, and `soc sent 1 --url … --addonn real-name` exits 2 with
no send-log row. A flag given without its value (`--addon` as the last token) is the same exit 2.
Only the token after a flag that takes a value is read as that value whatever it looks like, so a
reason that begins with `--` is still a reason. Read exit 2 as a malformed call: fix the spelling and
do not retry it in a loop — and the first time you run anything, read your own rows back
(`select addon, count(*) from ledger group by addon`) to confirm the attribution landed. A send or
failure reported without `--addon` is also stated, for the last 24 hours, in one line above the
cards on `/queue/addons/`.

**Check the contract version first.** `node bin/soc.mjs contract` prints the version of the add-on
contract this Scout speaks (`contract_version`, an integer) with the commands, the hand-out keys and
the exit codes, and it needs no database. Run it once at start-up and stop with a clear message when
the version is not the one you wrote against; the example does exactly that. The integer changes only
when an existing output or refusal changes meaning, or a key is removed or reordered — a new command
or a new trailing key does not change it, so ignore what you do not know.
([What the version number is](add-ons.md#what-the-version-number-is) has the rules.)

## The loop

**1. Take the work.** `soc approved --addon <name>` prints a JSON array, one row per approved draft,
oldest approval first, with `id`, `network`, `kind`, `target_person`, `target_url`, `target_note`,
`body` and `campaign_id`. `id` and `campaign_id` are strings.

**2. Read exit 3 as "not now".** On the hand-out it means the name is not registered, the add-on is
paused, it is at its daily cap, or it is inside its minimum gap. Nothing is on stdout and nothing is
written. Print the line Scout gives you, wait, and ask again — it is not an error, and it is not a
reason to stop the program. Any other non-zero exit **is**: exit 1 means the database could not be
reached or refused a value, exit 2 means the call was malformed. Fix those; do not retry them in a
loop.

**3. Re-check before you act.** The hand-out is a read, not a lease: nothing is reserved between two
calls, so two calls in a row return the same rows, and two add-ons that both ask both get the same
work. Read the draft again with `soc show <id>` right before acting on it, and leave alone anything
that is no longer `approved` — another instance took it, or the approver took it back.

**4. Act, then report.** `soc sent <id> --url <url of what went out> --addon <name>` when it went
out; `soc failed <id> --reason "…" --addon <name>` when the attempt did not. **Never report a message
that did go out as failed**: that puts a published message back in front of the approver as if it
had not been sent. A report is never gated by a stop — a paused add-on can still report a send it
already made, and must, or the send log loses it for good.

**5. Know which reports are retry-safe.** `soc sent` is retry-safe for the identical report only: if the
first receipt was lost, call it again with the same `--url` and the same `--addon` and you get exit 0, the
existing receipt and `"already": true`, with nothing written twice. A `soc sent` that differs in url or
add-on, or has no `--url`, exits 3 because the draft is no longer `approved`. `soc failed` is retry-safe on
the same terms: call it again with the same `--reason` and the same `--addon` and you get exit 0, `"already": true`
and nothing written; a different reason or add-on exits 3, because the draft is `waiting`, not `approved`. A human
who re-approved the draft makes your next failure report a new one. When a report's output was lost and a retry exits 3,
the draft's status is the truth — read it with `soc show <id>`, and report again only if it is still `approved`.
`soc inbound` is retry-safe: the same report twice stores one row and answers `"inserted": false`.
Its default id carries the minute, so that holds for a retry inside the same minute; pass your own
`--id` to make it safe for good.
A reply to something your add-on sent should carry `--draft <the id it was handed>` (the `draft` key in
a `--file` line): Scout resolves it to the out-interaction `soc sent` minted and threads the reply to
it, so you need not keep the send receipt (the example's step 3 does this with its `draft` CSV column). The same reply by `--draft` or by `--reply-to <that
interaction id>` is one row, so a retry stays safe either way.
To read back what was said with a person, and how a reply is threaded, an operator can run `soc messages <person-id>` (a storage readout, not part of the contract).
Several replies at once go in one call, `soc inbound --file <path|->`: one JSON object per line, one
transaction for the whole file, and the same retry-safety line by line (`"inserted": 0` when the whole
file is sent again). Give every line an `id` of your own, as the example does, and a retry is safe for
good (docs/add-ons.md has the line format).

**6. Run one instance per add-on name.** Two instances are handed the same rows. The only thing that
stops a message being sent twice is `soc sent` refusing a draft that is no longer `approved` — and
that refusal is noticed after the second send has already happened. The refusal is lifted only for the
identical report (same `--url`, same `--addon`), which is indistinguishable from a retry; two instances
that publish to different urls, or report under different names, are still refused with exit 3.

**7. Bound your own batch.** The add-on's cap and gap withhold the **whole call**, not a balance: they
are checked once per call, before the rows are handed out. Measured: with a cap of two and nothing sent,
three approved drafts all come out at exit 0, and all three can be sent before the next call is
refused with exit 3; and a gap of 60 minutes is checked against the last send before the call, so a
loop's second send is already inside it. A program that loops over the hand-out must therefore do the
arithmetic itself, from two reads: `soc addons` for the add-on's `daily_cap` and `min_gap_min`, and
`soc pace --addon <name>` for `sent_24h`. The rule:

- **Cap:** no `daily_cap` (null) means no bound; otherwise take at most `daily_cap − sent_24h`, and
  never less than none.
- **Gap:** a `min_gap_min` above 0 means **one send per run**. A loop cannot honour a gap between its
  own sends, so it takes the first row and the next run takes the next one. A gap of 0 withholds
  nothing, and null is no gap.
- Take the smaller of the two. Rows you do not take stay `approved`: report nothing for them.

A hand-out shorter than that bound is a campaign's own cap or gap at work: `soc pace --campaign <id>`
shows which, and a campaign's balance is its `effective_cap - sent_24h` (a ramped campaign's cap is
below its `daily_cap`). The example does this arithmetic (step 1b below); campaign-level arithmetic stays with you.

## The example, line by line

`examples/outbox-addon.mjs` is one file of about eighty-five lines, and the only things it imports are node
built-ins. Its channel is `OUTBOX_DIR`: one file per approved text, named after the draft, so the
whole cycle runs with no network, no browser and no credential.

**The header** says what it is — a teaching example, not a product — and names its configuration:
`SCOUT_DIR`, `ADDON_NAME`, `OUTBOX_DIR` and `REPLIES_CSV`, all from the environment. `DATABASE_URL`
is deliberately not among them: the header says why, and `soc()` is where it is inherited.

**The four variables** are checked up front, and a missing one exits 2 — the same code `soc` uses for
a malformed call, so a half-configured add-on looks like what it is.

**`soc(args)` is the whole of the add-on's relationship with Scout.** It spawns `node
$SCOUT_DIR/bin/soc.mjs` with the arguments, and reads the exit code three ways:

- exit 3 → print Scout's line and answer `null`. That is "not now", and every caller decides what it
  means for itself;
- any other non-zero exit → throw, which stops the run with the error on the console;
- exit 0 → `JSON.parse(stdout)`.

`spawnSync` is called with no `env`, so it inherits the environment — which is how `DATABASE_URL`
reaches `soc` without the example ever reading it.

It is called with one more option, and the option is the lesson: `maxBuffer: 16 * 1024 * 1024`.
`spawnSync` keeps at most 1 MiB of a child's output by default, and `soc approved` has no `LIMIT` —
it prints the whole queue. Past the default the call does not fail loudly, it fails blankly:
`status` comes back `null` with an empty `stderr` (`error` is `ENOBUFS`), so the throw above prints
`soc approved … exited null:` and nothing else, and the run stops with no reason on the console.
Measured with 700 approved drafts of a 1,600-character body, a 1.26 MB hand-out: the default
answered `status=null` with `ENOBUFS`; 16 MiB answered exit 0 with all 700 rows, and the example
then sent all 700. Raise the number if your own queue can outgrow it.

**Step 1, the hand-out**: `soc(['approved', '--addon', ADDON_NAME])`. A `null` answer ends the run at
exit 0 with nothing written, which is the paused case: the operator's pause is not a crash, and the
program that treats it as one will page somebody at 3 a.m. for a flag they set themselves.

**Step 1b, the bound.** Between the hand-out and the loop, the example reads `soc addons` (the row
for `ADDON_NAME`) and `soc pace --addon ADDON_NAME`, and computes the number of rows it may take: the
cap less `sent_24h` (floored at 0) when `daily_cap` is set, no bound when it is null, and at most 1
when `min_gap_min` is above 0. The loop then runs over `rows.slice(0, bound)`. The rest of the
hand-out is simply not touched — those drafts stay `approved` for the next run, and nothing is
reported for them. Reading the limits after the hand-out is safe: a hand-out that got this far means
the add-on is registered, so neither read can answer exit 3.

**Step 2, act and report, one draft at a time.** `soc(['show', row.id])?.status` is the re-check: a
draft that is no longer `approved` — or no longer exists, which prints `null` — is skipped with
`continue`. Then the act: `mkdirSync` for the folder and `writeFileSync` for the text, inside the
`try`; and the two reports are placed deliberately on either side of it.

- Only the **act** is inside the `try`. A write that throws is an attempt that did not go out, so the
  draft goes back to the approver: `soc failed` with the error's own message, cut to 200 characters.
- The **`soc sent` report is outside it**, on purpose. If the report itself failed — the database
  went away between the write and the report — the draft is still `approved` and the next run writes
  the same file and reports it. Reporting `failed` for a text that was written would put it back in
  front of the approver, and the next run would write it a second time.

**Step 3, the replies.** `REPLIES_CSV` is read whole, one report per line: `network,person,url,ts,draft,text`,
no header. `draft` is the id of the draft the reply answers (the id the add-on was handed), or empty
when the reply answers none; an empty one leaves the `draft` key out of the line, a filled one sends
it, and Scout threads the reply to the out-interaction `soc sent` minted for that draft. Before the lines are split, two things a spreadsheet writes by default are dropped: a
UTF-8 byte-order mark at the start of the file (`.replace(/^\uFEFF/, '')`) and the `\r` of a CRLF
line ending (the split is `/\r?\n/`). Both matter because the line is not only parsed, it is
**hashed**: read naively, a CRLF file stored its `\r` as the last character of every text — nothing
refused it and nothing on screen showed it — a BOM became part of the first line's `network`, which
`soc inbound` refuses, and the same reply saved again with other line endings was a second reply,
because its key had moved with the file. The text is the **last** field and may contain commas, so
the line is split without a limit and joined back — a limit would silently drop everything after
the sixth comma. Every line becomes one JSON object of a JSONL document, and the whole document goes
to **one** `soc inbound --file - --addon <name>` call on stdin (`spawnSync`'s `input:`): one process
and one transaction for all the replies, where a call per line costs a process start and a connection
each and leaves a stored prefix when the run dies. The `id` of each line is `${ADDON_NAME}-` plus a
hash of the CSV line, so the same CSV read twice is the same report and stores one reply (the receipt
then answers `"inserted": 0`). The call is all-or-nothing, and its refusal is not swallowed: when
`soc inbound` exits 3 — an unregistered add-on, or a `draft` that does not exist or was never reported
sent — the `soc()` helper prints the reason and answers `null`, nothing from the file was stored, and
the example prints a message and `process.exit(1)`s. A run that ended at 0 would look like one that
brought the replies back, and one bad draft id would have dropped the whole batch unseen. (The send
half is unaffected: it has already reported by then.) `ts` is passed through rather than left to default: the CSV carries
the minute the reply was written, and the default would stamp Scout's own clock on it instead.

## A second example: an importer

The cycle above is for an add-on that sends. An add-on that only **brings things in** (people, where
they can be reached, what they posted) uses a different, smaller part of `soc`, and
`examples/csv-importer-addon.mjs` is the example for it. It is the same shape as the first one: Node
built-ins only, no network, configured by the environment (`SCOUT_DIR`, `ADDON_NAME` and `PEOPLE_CSV`, a
header line naming the columns `id`, `network`, `name`, `channel`, `address`, `post_url` and
`post_text`), and every sample value is synthetic. Per row it calls `soc person`, then `soc contact`
when the row has a channel and an address, then `soc post` when it has a url.

- **Register first.** The importer commands are not among the eight contract commands, so nothing
  refuses an unregistered add-on up front: each call would exit 3 and, read as "row refused", every
  row would be reported and skipped. The example asks `soc addons` once and stops with the reason.
  The version check (`soc contract`) is kept because it is cheap and catches a wrong `SCOUT_DIR`;
  `contract_version` itself is **untouched** by the importer commands, which are storage, not contract.
- **`--addon` on every call.** It stores the registered name on the person, the contact point and the post
  (`people.addon`, `contact_points.addon`, `posts.addon`), so the operator can list what this add-on
  filed (`soc people --addon`, `soc contacts --addon`, `soc posts --addon`). A **paused** add-on may
  still file: the registry's stop sits on the hand-out alone.
- **The status-reset trap, and its remedy.** `soc person` creates a person as `watching`, and a bare
  re-run over an existing person (`--id`, `--name`, `--network`, `--addon` and nothing else) resets
  them to `watching`, silently undoing a status the operator set (`contacted`, say). Giving any `--attr
  key=value` (or a research flag) leaves the stored status alone. The example passes `--attr
  source=<csv file name>` on every person call for exactly that reason, and it also records where the
  person came from. Passing `--status` on purpose is the only other way the status changes. This is
  existing behaviour, which the example teaches rather than changes.
- **Re-run safety, command by command.** The same file read twice files each thing once. `soc person` is
  an upsert on `--id`. `soc contact` upserts on channel and lower-cased address and prints `{id,
  inserted}`, so the second time is `inserted: false` (the same address under another person is exit
  3). `soc post` upserts by url and prints `{id, url, inserted}` (an unknown person is exit 3, and so
  is a url already stored under another person or kind). The example counts `inserted` true and
  false and prints the totals as one JSON line on stdout.
- **Exit codes.** Exit 3 on a row is "refused, report and continue": the example prints the row and the
  reason on stderr and goes on. An unregistered add-on is exit 3 with nothing written, a trailing
  `--addon` with no value is exit 2, and any other non-zero exit stops the run, as in the first example.
- **The file as another program writes it.** A spreadsheet saves a byte-order mark and CRLF line
  endings, and a quoted field may hold commas and quotes. The example drops the BOM, accepts every line
  ending, and parses quoted fields, so the same data stores the same rows however the file was saved.

`test/addon-importer-example.test.mjs` runs the example against a scratch database and asserts rows:
the attribution, a second run adding nothing, a `contacted` person staying `contacted` (drop the
`--attr` and it turns red), the unregistered and paused add-on, a CRLF/BOM file, and a refused row.

## A third example: the mailbox loop

The first two examples take their work from the queue or from a CSV. `examples/mail-sync-addon.mjs` is the third
shape: **one scheduled pass over a mailbox** that brings replies back. It composes the pair
`docs/add-ons.md` already names (`scout_mail sync --replies-out` writes the matched replies as
`soc inbound --file` lines, and `soc inbound --file` files them) and does nothing else. It is one-shot
by design, with no loop and no sleep: the operator's cron is the schedule, and it is never run from the
web app. Same shape as the first example (Node built-ins only, `soc` through one `spawnSync` helper, the
`CONTRACT_VERSION = 1` check), configured by the environment: `SCOUT_DIR`, `ADDON_NAME`, `MAIL_SENT`
(the journal `scout_mail send --sent-out` wrote), `MAIL_CURSOR`, `MAIL_REPLIES`, and optionally
`MAIL_SUPPRESS` and `MAIL_PYTHON`. The mailbox is configured the way `scout_mail` reads it, with
`SCOUT_IMAP_*` in the inherited environment.

- **Its only calls to `soc` are `contract`, `inbound --file` and, with the optional second pass below,
  `outbound --file` and, with `MAIL_UNRECORDED_OUT`, `unrecorded --file` plus the read-only `unrecorded` list.** Reports are never gated by an add-on's stops, so it takes no hand-out and owes no pace or
  cap logic, unlike the outbox example.
- **An optional second pass reads the Sent folder.** Set `MAIL_SENT_CURSOR` and `MAIL_HAND_OUT` (both or neither, each a file
  of its own) and, after the first pass, it runs `scout_mail sent-sync --hand-out` and files the file with
  `soc outbound --file`: what the owner answered by hand in a mail client (matched to a journal thread by
  In-Reply-To or References; the copies of what `scout_mail` itself sent are skipped) lands as an `out` interaction
  with no draft or add-on. The Sent cursor is the operator's first hand-run too (`scout_mail sent-sync ...
  --sent-cursor-file ... --since YYYY-MM-DD`), a failing `sent-sync` is relayed with `soc outbound` never called, and
  without the two variables the run is the first pass alone.
- **`MAIL_UNRECORDED_OUT` adds a third step to the Sent pass.** It needs the same pair (alone, or sharing a file with
  another variable, it is exit 2) and adds `--unrecorded-out` to the one `sent-sync` call: the hand-sent messages no
  thread header matches. After `soc outbound --file` the add-on runs `soc unrecorded --file`, which only **flags**
  them against the contact points (a replay is `already_flagged`; nothing is filed on a guess), then reads the
  read-only `soc unrecorded` list, and prints the batch counters (`flagged`, `already_flagged`, `already_known`,
  `no_contact_point`), how many await the owner, and the commands that decide. It never calls `soc unrecorded confirm`
  or `dismiss`: those stay the owner's. A failing `sent-sync` is relayed with `soc unrecorded` never called, and a file
  `soc unrecorded --file` refuses (a bad line, exit 2) writes nothing and ends the run non-zero. `unrecorded` is a console
  command like `outbound`, so the contract stays at version 1.
- **The first pass is yours, by hand.** Where sync starts reading is a decision made once, and a cron
  line must not carry it, so a missing `MAIL_CURSOR` stops the add-on with the one `scout_mail sync ...
  --since YYYY-MM-DD` command that creates the file. From then on the cursor is the start.
- **A failing sync stops the pass.** Any non-zero exit of `scout_mail sync` is relayed (its stderr as it
  wrote it, the same status) and `soc inbound` is not called. Exit 4 means a file could not be written
  and the cursor was not advanced, so the next pass finds the messages again.
- **Replay is success.** `MAIL_REPLIES` only grows, and the add-on files the whole of it each pass: a
  reply filed earlier answers `inserted: 0`, and a pass whose `soc inbound` failed is retried by the next
  one. If `soc inbound` refuses the file (exit 3, say a ledger naming a draft Scout never saw sent), nothing
  is stored and the add-on exits 1 with Scout's message.
- **Bounces are wired, not applied.** With `MAIL_SUPPRESS` the file is given to sync as both
  `--suppress-file` and `--suppress-out`, so permanent bounces land in the file the next send skips
  on; the add-on prints the `soc bounced --file` hint and never calls it (`bounced` is a console
  command, not one of the eight contract commands).

Nothing here changes the contract: an example adds no command, flag or key, and the version stays 1.
`test/addon-mail-sync-example.test.mjs` runs it against a scratch database and a fake IMAP server.

## What stays with the add-on

- **The sending, and the platform's terms.** What may be automated and how often is the add-on's
  responsibility, and so is the account it posts under. Scout publishes nothing on an add-on's
  behalf and holds no browser automation.
- **The credentials.** They live in the add-on's environment or its own git-ignored `.env`, never in
  Scout's database and never in either repository.
- **Honesty of the report.** `soc sent` is the record that a message went out; the send log is what
  the operator reads as proof. An add-on that reports a send it did not make, or stays silent about
  one it did, breaks the one thing the queue is for.
- **Its own maintenance.** An add-on is outside this repository, so nothing here tests it. The example
  is the shape to copy, not a dependency to import.
- **Identity is a claim, not a check.** `--addon <name>` is a name the caller states; nothing verifies
  who is calling, and whoever can run `soc` can read the queue and report. The permission is the
  database connection.
