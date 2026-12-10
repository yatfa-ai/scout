# The add-on contract, version 1

Scout is the queue and the record. It never contacts a social network. The programs that carry
approved work out — posting a comment, sending a connection request — are **add-ons**: separate
programs, outside this repository, that anyone may write and run at their own responsibility.

This is the reference description of how an add-on and Scout talk. "Version 1" names this document
and nothing else: no output of `soc` carries a version, so an add-on cannot ask which version it is
talking to (see [What version 1 does not promise](#what-version-1-does-not-promise)).

The commands are `bin/soc.mjs`, run as `node bin/soc.mjs <command>` (written `soc <command>` from
here on). `soc help` — a bare `soc` prints the same text — carries a one-line synopsis of each.
Every behaviour below was measured against `soc` on a scratch database, and
[the last section](#how-this-document-is-checked) says how two tables in this file are kept true.

## The boundary

An add-on talks to Scout through the `soc` command line, and through nothing else. It never reads
or writes the database tables.

The reason is that every stop an operator has lives in the hand-out, `soc approved`:

- the add-on registry: a paused add-on is handed nothing, and so is one at its daily cap or inside
  its minimum gap;
- the campaign lifecycle: a draft whose campaign is paused or done is handed to nobody.

A program that selects the `approved` rows from the `drafts` table sees all of them, whatever those
stops say. Measured on one database: campaign P paused with draft 1, campaign D done with draft 4,
campaign A active with drafts 2 and 3, all four approved. The direct select returned 1, 2, 3 and 4;
`soc approved` returned 2 and 3; `soc approved --addon <name of a paused add-on>` exited 3 with
nothing on stdout.

Scout publishes nothing on an add-on's behalf and holds no browser automation. The add-on does the
sending, follows the terms of the platforms it connects to, and is maintained by whoever runs it.
An add-on's credentials stay with the add-on: the registry stores none.

The contract is these eight commands:

<!-- contract:commands -->
| Command | What it is for |
|---------|----------------|
| `soc addon --name <name> …` | register an add-on, pause or resume it, set its limits |
| `soc addons` | read the registry |
| `soc approved [--addon <name>]` | take approved work: what to send |
| `soc show <id>` | read one draft again, with its status |
| `soc pace [--addon <name>]` | read how much was sent and how recently |
| `soc sent <id> --url <url> …` | report: it went out |
| `soc failed <id> --reason "…" …` | report: the attempt did not go out |
| `soc inbound --network <network> --text "…" …` | report: a reply arrived |
<!-- /contract:commands -->

The rest of `soc help` — filing and editing drafts, the operator's queue, export — is the
console for the people who run Scout, not part of this contract.

Two streams carry everything: results on stdout, refusals on stderr.

## Registering an add-on

`soc addon --name <name> [--note "..."] [--enabled true|false] [--reason "..."] [--daily-cap <n>|none] [--min-gap-min <n>|none]`

`soc addon` registers an add-on and changes everything the registry holds for it. Called again with
the same `--name`, it updates that add-on; it never makes a second one. A new add-on is enabled and
has neither a note nor a limit. The command prints the add-on's row:

```json
{
  "name": "my-runner",
  "enabled": true,
  "note": "comments on LinkedIn",
  "daily_cap": 20,
  "min_gap_min": null,
  "disabled_reason": null,
  "disabled_at": null,
  "created_at": "2026-12-10T09:22:23.865Z"
}
```

`soc addons` prints the registry as a JSON array, one such row per add-on, ordered by name — `[]`
when none is registered.

| Key | JSON type | What it is |
|-----|-----------|------------|
| `name` | string | the add-on's name: the registry's key, and the value every `--addon` takes |
| `enabled` | boolean | `false` means paused |
| `note` | string or `null` | one line for the operator |
| `daily_cap` | number or `null` | sends allowed in 24 hours; `null` means no cap |
| `min_gap_min` | number or `null` | minutes that must pass between two sends; `null` means no gap |
| `disabled_reason` | string or `null` | why it is paused; `null` while it is enabled |
| `disabled_at` | string or `null` | when it was paused, ISO 8601; `null` while it is enabled |
| `created_at` | string | when it was first registered, ISO 8601; an update does not move it |

`--name` is required: without it the command exits 2.

**Pausing and resuming.** `--enabled false` pauses the add-on and records `--reason` and the time.
`--enabled true` resumes it and clears both. Pausing an add-on that is already paused keeps its
recorded reason and time unless a new `--reason` is given. The value is the literal `true` or
`false`: anything else is a usage refusal (exit 2) that writes nothing.

**An omitted flag leaves its field alone.** `soc addon --name x --note "..."` on a paused add-on
changes the note and leaves it paused, and it lifts no limit either.

**Limits.** `--daily-cap <n>` is how many sends the add-on may make in 24 hours; `--min-gap-min <n>`
is how many minutes must pass between two of its sends. Both are enforced in one place only, the
hand-out with `--addon` (next section). Each has three states:

| State | Meaning |
|-------|---------|
| `null` | no limit of this kind — the state of every newly registered add-on |
| `0` | a measured zero: a cap of `0` hands out nothing, even before the first send; a gap of `0` never withholds |
| `n` | the limit itself |

`none` clears a limit. The value must be a non-negative whole number, and a flag given without its
value (`--daily-cap` as the last token) is a usage refusal too: both exit 2 and write nothing.

## Work going out

### `soc approved [--addon <name>]`: the hand-out

Prints a JSON array with one object per approved draft, oldest approval first.

```json
[
  {
    "id": "1",
    "network": "linkedin",
    "kind": "comment",
    "target_person": "ada-1",
    "target_url": "https://example.test/posts/ada-1",
    "target_note": "Ada asked about the approval queue under her own post",
    "body": "Thanks Ada — the queue is exactly this: one approval per text.",
    "campaign_id": "1"
  },
  {
    "id": "2",
    "network": "linkedin",
    "kind": "comment",
    "target_person": null,
    "target_url": null,
    "target_note": null,
    "body": "A second comment, filed bare.",
    "campaign_id": null
  }
]
```

Every row carries exactly these eight keys, in this order:

<!-- contract:handout-keys -->
| Key | JSON type | Nullable | What it carries |
|-----|-----------|----------|-----------------|
| `id` | string | no | the draft's id: what `soc show`, `soc sent` and `soc failed` take as `<id>` |
| `network` | string | no | where it goes: `linkedin`, `x` or `reddit` |
| `kind` | string | no | what shape it takes: `post`, `comment`, `reply`, `thread`, `connect` or `dm` |
| `target_person` | string | yes | the `people.id` of who it is for |
| `target_url` | string | yes | the post or comment it goes under |
| `target_note` | string | yes | who this is and what the post is about, the line the operator wrote when filing the draft — not the text to send |
| `body` | string | no | the text to send; for a `thread`, its parts separated by a line holding only `---` |
| `campaign_id` | string | yes | the campaign this draft serves |
<!-- /contract:handout-keys -->

An unset nullable key is `null`, never missing, so an add-on reads one shape.

`id` and `campaign_id` are JSON **strings**, not numbers: both are database counters, which the
driver hands back as strings. Compare them as strings and pass them on as they are.

The row is the whole of it. The draft's status (it is `approved` by construction), its `facts`, its
`question` for the approver and the limits are not in the row. An add-on reads the limits with
`soc pace --addon <name>` and the registry with `soc addons`.

The hand-out is a read, not a lease. Nothing is reserved: two calls in a row return the same rows,
and two add-ons that both ask both get the same work. What stops a message being sent twice is
`soc sent`, which refuses a draft that is no longer `approved`.

**Which drafts are handed out.** Those whose status is `approved` and whose campaign is `active` —
or that name no campaign at all. A draft whose campaign is `paused` or `done` is left out silently:
the command still exits 0 with a JSON array, `[]` when every approved draft is withheld, so a caller
parsing stdout as JSON is unaffected. Resuming the campaign returns its drafts with no other write.

**`--addon <name>`.** Without the flag nothing is checked: bare `soc approved` hands out the queue
whatever the registry says. With it, the add-on's own state is checked first, in this order, and
the first match refuses the whole call with exit 3:

1. the name is not registered;
2. the add-on is paused;
3. it is at its daily cap;
4. it is inside its minimum gap.

A refusal prints one line on stderr — the reason a paused add-on was given, the counted sends
against the cap, the minutes against the gap — and nothing on stdout. It writes nothing. It is the
answer "not now", not an error: ask again later.

**What the limits count.** The sends the add-on reported with `soc sent … --addon <name>`, each at
the time Scout itself stamped on the draft (`soc sent` takes no timestamp). The cap counts those of
the last 24 hours; the gap is the time since the latest. A send reported without `--addon` is
attributed to nobody and counts against no cap. An add-on that has never sent is not refused by the
gap.

The cap withholds the whole queue, never a part of it: at zero sends against a cap of one, a queue
of three comes out whole; at one send, nothing does.

### `soc show <id>`: one draft again

Prints one draft's whole row as a JSON object — every column, `status` included — or `null` when
there is no such draft. Exit 0 either way. It is a plain read: neither the registry nor the campaign
lifecycle applies here, which is what makes it the way to re-check that a draft from the hand-out is
still `approved` right before it is sent.

### `soc pace [--addon <name>]`: how much, how recently

Two shapes, with different keys in a different order. Read them by key, never by position.

`soc pace`, optionally with `--network <network>`, is the figure for everything that was sent — by
every add-on and by hand — for one network when asked:

```json
{
  "last_sent_at": "2026-12-10T09:14:57.725Z",
  "sent_24h": 2
}
```

`soc pace --addon <name>` is that add-on's own attributed sends, the figures its gate enforces:

```json
{
  "sent_24h": 1,
  "last_sent_at": "2026-12-10T09:14:56.928Z",
  "mins_since_last": 0
}
```

- `last_sent_at`: the time of the latest send, an ISO 8601 string, or `null` when there has been
  none;
- `sent_24h`: how many sends fall in the last 24 hours;
- `mins_since_last`: whole minutes since the latest send, or `null` when the add-on has never sent.

`--addon` cannot be combined with `--network` (exit 2): an add-on's limits are not per network. An
unregistered name is exit 3. A paused add-on can still read its pace.

## Results coming back

Three reports. Each takes `--addon <name>` to say who is reporting, and the name is stored with the
report. An unregistered name is refused with exit 3 and nothing is written. A **paused** add-on is
not refused: it may already have published the message, and refusing the report would lose the send
from the record. For the same reason none of the three looks at the campaign.

| Report | It means | Reported again |
|--------|----------|----------------|
| `soc sent` | it went out | exit 3: the draft is no longer `approved` |
| `soc failed` | the attempt did not go out | exit 3: the draft is no longer `approved` |
| `soc inbound` | a reply arrived | exit 0 and `"inserted": false`; nothing is stored twice |

### `soc sent <id> --url <url> [--outcome "..."] [--addon <name>]`

The message went out. `--url` is the link to what was sent and is required.

Only an `approved` draft can be reported sent; any other status is refused with exit 3.

One report writes three things, all or nothing: the draft becomes `sent`, with the time and the
URL; the send log (`ledger`) gets one row; and one out-interaction (`interactions`, `direction`
`out`) is written. The receipt:

```json
{
  "id": 1,
  "status": "sent",
  "interaction": "li-20261210-d1"
}
```

`id` is a number here, unlike in the hand-out. `interaction` is the id of the out-interaction
that was written: the network's first two letters (`x` has one), the UTC date, and `d` followed by
the draft id.

`--outcome` is optional free text, stored on the send-log row.

An unknown id is not an error: exit 0, and the plain string `no such draft` on stdout.

Not retry-safe. A second `soc sent` for the same draft exits 3, because the draft is no longer
`approved`, and writes nothing: no second send-log row, no second out-interaction. When the first
report's output was lost, the draft's status is the truth: read it with `soc show <id>`.

### `soc failed <id> --reason "..." [--addon <name>]`

The send attempt did not go out. `--reason` is required. Only an `approved` draft can be reported
failed; any other status is refused with exit 3.

The draft goes back to `waiting` with its approval cleared, and the reason, the time and — with
`--addon` — who reported are stored on the draft. Nothing else is written: no send-log row and no
interaction, because nothing went out. The draft thereby leaves the hand-out and returns to the
approver, with the reason on it. The receipt:

```json
{
  "id": 3,
  "status": "waiting"
}
```

Never report a message that did go out this way: that would put a published message back in front
of the approver as if it had not been sent. Report it with `soc sent`.

An unknown id: exit 0, `no such draft`.

Not retry-safe. A second `soc failed` for the same draft exits 3, because the draft is now
`waiting`.

### `soc inbound --network <network> --text "..." [--id <key>] [--person <id>] [--url <url>] [--reply-to <interaction id>] [--kind <kind>] [--ts "<YYYY-MM-DD HH:MM>"] [--note "..."] [--addon <name>]`

A reply — or any other inbound message — arrived. It needs no draft.

`--network` and `--text` are required. `--kind` defaults to `reply`. `--ts` defaults to the current
UTC minute. One in-interaction (`direction` `in`) is written. The receipt:

```json
{
  "id": "li-in-202612100922-9d6b4b87942d",
  "inserted": true
}
```

Retry-safe, the only one of the three. The id of the new row is `--id` when given, and otherwise
derived from the report's own content: network, `ts`, kind, person, url, reply-to and text. A report
whose id already exists stores nothing and answers `"inserted": false`, at exit 0 — never an
error, never a second row.

The default id includes the minute, so an unkeyed retry in the same minute is the same report, and
one a minute later is a new message. Pass your own `--id` to make a retry safe for good.

`--addon` is not part of that derived id: who reports a reply does not make it a different reply. A
retry that names another add-on, or none, is still the same row and keeps its first attribution.

Two values the database refuses end in exit 1: a `--network` other than `linkedin`, `x` or
`reddit`, and a `--reply-to` that names no existing interaction.

## Exit codes and streams

| Code | Meaning | stdout | stderr |
|------|---------|--------|--------|
| 0 | the command ran | the result: JSON, or a plain string | empty |
| 1 | unexpected failure — the database cannot be reached or is not migrated, or a value it refuses | empty | `error: …` |
| 2 | usage — a missing argument, a flag without its value (`--addon` as the last token), an unknown command | empty; the unknown command also prints the help | one line |
| 3 | state refusal — well formed, and the state says no | empty | one line |

- JSON is printed with two-space indentation. A plain-string result — `no such draft`,
  `schema applied` — is printed as it is, without quotes: do not hand it to a JSON parser.
- Every refusal is on stderr with stdout empty, so a caller that parses stdout as JSON never reads
  a refusal as an empty queue. The one exception is the unknown command (exit 2), which prints the
  help on stdout and its reason on stderr.

## What version 1 does not promise

- **Identity is a claim, not a check.** `--addon <name>` is a name the caller states. Nothing
  verifies who is calling.
- **`--addon` is optional everywhere it exists.** Without it nothing is checked and nothing is
  attributed: bare `soc approved` is handed the queue whatever the registry says, and a bare
  `soc sent` counts against nobody's cap.
- **No authentication.** Whoever can run `soc` can read the queue and report. The permission is the
  database connection (`DATABASE_URL`, which `lib/db.mjs#loadEnv` reads from the environment or
  from Scout's `.env`).
- **No version marker.** No output is wrapped in anything that names a version: `soc approved`
  prints a bare JSON array. "Version 1" is this document's name alone.
- **Ids are strings in the hand-out.** `id` and `campaign_id` are strings in `soc approved` and
  `soc show`; the `id` in a `sent` or `failed` receipt is a number.
- **Reporting is never gated by a pause.** A paused add-on can report, and a draft in a paused
  campaign can be reported sent or failed. The stops sit on the hand-out alone.
- **Only `soc inbound` is retry-safe.** A retried `soc sent` or `soc failed` exits 3.
- **An unknown id is not an error** on `soc sent` and `soc failed`: exit 0, `no such draft`.
- **The hand-out is not a lease.** Nothing is reserved between two calls.
- **An unknown flag is ignored, not refused.** A misspelled `--addon` (`--addonn`) is the same as no
  `--addon`: the report is accepted and attributed to nobody.

## How this document is checked

`test/addon-contract-doc.test.mjs` needs no database. It reads this file and `soc help`, and pins:

- every command of the first table — the one between the `contract:commands` markers — to a line
  of `soc help` that starts with that command;
- the keys of the hand-out table — between the `contract:handout-keys` markers — to the keys
  `soc help`'s `approved` line names, in the same order.

That help line is itself pinned to the rows `soc approved` really prints by
`test/soc-campaign-lifecycle.test.mjs`. So the chain is: the printed row, then `soc help`, then this
document. The rest of this file is prose that nothing pins automatically: it was checked by
measuring `soc` against a scratch database.
