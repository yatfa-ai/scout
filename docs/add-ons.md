# The add-on contract, version 1

Scout is the queue and the record. It never contacts a social network. The programs that carry
approved work out — posting a comment, sending a connection request — are **add-ons**: separate
programs, outside this repository, that anyone may write and run at their own responsibility.

This is the reference description of how an add-on and Scout talk. "Version 1" is the integer
`soc contract` prints as `contract_version`, so an add-on can ask which version it is talking to
(see [What the version number is](#what-the-version-number-is)). To write an
add-on rather than read about one, start with the guide,
[Writing an add-on](writing-an-add-on.md), which walks `examples/outbox-addon.mjs` through the whole
cycle.

The commands are `bin/soc.mjs`, run as `node bin/soc.mjs <command>` (written `soc <command>` from
here on). `soc help` — a bare `soc` prints the same text — carries a one-line synopsis of each, and
`soc contract` prints the version, the contract commands with their flags, the hand-out keys and the
exit codes as JSON; both work without a database.
Every behaviour below was measured against `soc` on a scratch database, and
[the last section](#how-this-document-is-checked) says how two tables in this file are kept true.

## The boundary

An add-on talks to Scout through the `soc` command line, and through nothing else. It never reads
or writes the database tables.

The reason is that every stop an operator has lives in the hand-out, `soc approved`:

- the add-on registry: a paused add-on is handed nothing, and so is one at its daily cap or inside
  its minimum gap;
- the campaign lifecycle: a draft whose campaign is paused or done is handed to nobody;
- the campaign's own limits: a draft whose campaign is at its daily cap, or inside its minimum gap,
  waits until the campaign has room for it.

A program that selects the `approved` rows from the `drafts` table sees all of them, whatever those
stops say. Measured on one database: campaign P paused with draft 1, campaign D done with draft 4,
campaign A active with drafts 2 and 3, all four approved. The direct select returned 1, 2, 3 and 4;
`soc approved` returned 2 and 3; `soc approved --addon <name of a paused add-on>` exited 3 with
nothing on stdout. On another: campaign C active with a daily cap of one, and drafts 5, 6 and 7
approved in that order. The direct select returned all three; `soc approved` returned 5 alone, the
oldest approval, at exit 0.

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
| `soc pace [--addon <name>] [--campaign <id>]` | read how much was sent and how recently |
| `soc sent <id> --url <url> …` | report: it went out |
| `soc failed <id> --reason "…" …` | report: the attempt did not go out |
| `soc inbound --network <network> --text "…" …` or `soc inbound --file <path\|->` | report: a reply arrived, or a batch of them |
<!-- /contract:commands -->

The rest of `soc help` — filing and editing drafts, campaigns, the operator's queue, export — is the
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
`false`: anything else is a usage refusal (exit 2) that writes nothing. The operator can also pause
and resume from the web, on `/queue/addons/` in the Django queue app; that page leaves the same row
`--enabled false --reason` / `--enabled true` leave, but refuses a repeated pause rather than
keeping or refreshing the reason, and changes no limit. The same page has a *Set limits* form per add-on (see [Two caps, two gaps](#two-caps-two-gaps)); it never touches `enabled`, so it works on a paused add-on without resuming it. The page can also rewrite the add-on's one-line note (a *Save note* form per add-on; blank clears it, which `soc addon --note` cannot do); it never touches `enabled` or the limits.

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

A campaign carries the same two limits under the same names — `campaigns.daily_cap` and
`campaigns.min_gap_min` — with the same three states, and a third column, `campaigns.ramp_days`
(`soc campaign --ramp-days <n>|none`), that raises the cap over its first days; it has no `0` (a
ramp is at least one day, and `0` is a usage refusal). `soc campaign` sets them and `soc campaigns`
reads them, on the same terms as the add-on's: an omitted flag leaves the stored value alone, `none`
clears a limit, and a flag given without its value is a usage refusal. The hand-out enforces them
too, with one difference in shape from the add-on's:
[Two caps, two gaps](#two-caps-two-gaps) below says which.

## Work going out

### `soc approved [--addon <name>]`: the hand-out

Prints a JSON array with one object per approved draft it hands out, oldest approval first. Which
drafts those are is the first thing below.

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
`question` for the approver and the limits are not in the row. An add-on reads **its own** figures
with `soc pace --addon <name>` and the registry with `soc addons`, and a campaign's status and limits
with `soc campaigns`. A campaign's **figures** — how much it has sent, and how recently — are in no
row: read the rolling 24h ones with `soc pace --campaign <id>` and the lifetime ones (drafts, sent, skipped, people contacted, replied, needing a reply) with `soc progress [--campaign <id|name>]`.
[What version 1 does not promise](#what-version-1-does-not-promise) says how to tell a campaign at its cap from one inside its gap.

The hand-out is a read, not a lease. Nothing is reserved: two calls in a row return the same rows,
and two add-ons that both ask both get the same work. What stops a message being sent twice is
`soc sent`, which refuses a draft that is no longer `approved`.

**Which drafts are handed out.** Those whose status is `approved`, whose campaign is `active` or
absent, and for which that campaign has room. A draft is left out when any of these holds for the
campaign it names:

- **Lifecycle.** The campaign is `paused` or `done`: none of its approved drafts is handed out.
  Resuming the campaign returns them with no other write.
- **Daily cap** (`campaigns.daily_cap`). The campaign may make that many sends in 24 hours. Once it
  has, its approved drafts wait until a send leaves the window. The cap does not withhold the whole
  queue: it hands out the campaign's **balance**, its oldest approved drafts first. At a cap of one
  with no send in the window, three approved drafts come out as the oldest one; with one send in the
  window, none does.
- **Ramp** (`campaigns.ramp_days`). A campaign's quota can rise over its first days instead of being
  allowed in full from the first hour. With `ramp_days` set and a `daily_cap`, the cap in force is
  `ceil(daily_cap * least(day, ramp_days) / ramp_days)`, where `day` is 1 plus the whole 24-hour
  steps since the campaign's first send (the earliest `sent_at` among its sent drafts), counted on
  the database's clock with no timezone, and a campaign that has never sent is on day 1. A cap of 30
  over 5 days is 6, 12, 18, 24 and 30. The ramped cap replaces `daily_cap` in the balance above, so
  the sends of the last 24 hours are still subtracted from it. A ramp only lowers the cap: with no
  `daily_cap` it does nothing, a `daily_cap` of `0` stays `0`, and `null` is no ramp. An add-on that
  works out `daily_cap - sent_24h` for itself therefore just receives fewer rows than it computed;
  `soc pace --campaign` reports the cap in force as `effective_cap`.
- **Send window** (`campaigns.send_tz`, `send_from_hour`, `send_until_hour`, `send_days`). WHEN the
  campaign may send, in the campaign's own time zone: `soc campaign --send-tz Europe/Berlin
  --send-hours 9-17 --send-days mon-fri`, each flag `none` to clear and omitted to leave alone, or
  the same four columns on the campaign's form in the Django admin (the `send window` column reads
  them back). A
  campaign with no `send_tz` has no window and behaves exactly as before; there is no default zone,
  and hours or days without a zone are a usage refusal. Outside the window none of the campaign's
  approved drafts is handed out (an empty queue, exit 0, nothing written), and they come out again
  once it opens. The hours are whole local hours with the end **exclusive** (`9-17` is open from
  09:00 to 16:59, `0-24` is all day) and the window does not wrap past midnight; the days are the
  campaign-local weekday (`mon-fri`, `mon,wed,fri`, or a range that wraps such as `fri-mon`). The
  clock is the database's `now()` read in the campaign's zone, never the add-on host's. It composes
  with the add-on gate, the cap and the gap: none of them releases work another withheld. The
  reports (`soc sent`, `soc failed`, `soc inbound`) are never gated by it.
  `soc pace --campaign` reports whether the window is open as `send_window_open`.
- **Minimum gap** (`campaigns.min_gap_min`). That many whole minutes must pass between two of the
  campaign's sends. Inside the gap none of its approved drafts is handed out. A campaign that has
  never sent is not held by a gap.

Every one of the three leaves a draft out **silently**. The command still exits 0 with a JSON array,
`[]` when every approved draft is withheld, so a caller parsing stdout as JSON is unaffected. Nothing
is written, and no message names a withheld draft or says which of the three took it.

**What a campaign's limits count.** Every send of a draft in that campaign — reported with `soc sent`
by any add-on or by hand, each at the time Scout stamped on the draft. The cap counts those of the
last 24 hours; the gap is the whole minutes since the latest. Another campaign's sends never count,
and a draft that names no campaign is limited by neither.

**`--addon <name>`.** Without the flag the add-on registry is not consulted: bare `soc approved`
hands out the queue whatever the registry says. The campaign rules above still apply to it, because
they are facts about each row and not about the caller. With the flag, the add-on's own state is
checked first, in this order, and the first match refuses the whole call with exit 3:

1. the name is not registered;
2. the add-on is paused;
3. it is at its daily cap;
4. it is inside its minimum gap.

A refusal prints one line on stderr — the reason a paused add-on was given, the counted sends
against the cap, the minutes against the gap — and nothing on stdout. It writes nothing. It is the
answer "not now", not an error: ask again later. A call that passes this gate is handed the rows the
campaign rules above leave: the gate and the trim compose, and neither releases what the other
withheld.

**What the add-on's limits count.** The sends the add-on reported with `soc sent … --addon <name>`,
each at the time Scout itself stamped on the draft (`soc sent` takes no timestamp). The cap counts
those of the last 24 hours; the gap is the whole minutes since the latest. A send reported without
`--addon` is attributed to nobody and counts against no add-on's cap. An add-on that has never sent
is not refused by the gap.

### Two caps, two gaps

The registry and the campaign carry the same two limits under the same names and count them the same
way. They withhold differently, and the difference is the one thing an add-on must not read across:

| | The add-on's | The campaign's |
|---|---|---|
| Where they live | `addons.daily_cap`, `addons.min_gap_min` | `campaigns.daily_cap`, `campaigns.min_gap_min` |
| Set and read with | `soc addon` or the *Set limits* form on `/queue/addons/` (both limits together; blank or `none` is no limit, `0` a measured zero), `soc addons`, `soc pace --addon <name>` | `soc campaign`, `soc campaigns`, `soc pace --campaign <id>` |
| What they count | the sends that add-on reported with `--addon` | every send of the campaign's drafts, whoever reported it |
| At the cap | the **whole call** is refused: exit 3, nothing on stdout | the campaign's **balance**, oldest approved first, is handed out and the rest left out: exit 0 |
| Inside the gap | the whole call is refused: exit 3 | all of the campaign's approved drafts are left out: exit 0 |
| Why the difference | Scout cannot know how many handed-out rows an add-on intends to send | the rows are explicit, so the balance can be counted |

So the add-on's cap withholds the whole queue, never a part of it — at zero sends against a cap of
one, a queue of three comes out whole; at one send, nothing does and the call exits 3 — while the
campaign's cap withholds a part of the queue and never refuses the call.

### `soc show <id>`: one draft again

Prints one draft's whole row as a JSON object — every column, `status` included — or `null` when
there is no such draft. Exit 0 either way. It is a plain read: neither the registry, the campaign
lifecycle nor the campaign's limits apply here, which is what makes it the way to re-check that a
draft from the hand-out is still `approved` right before it is sent. It reads the draft, never its
campaign: no limit of the campaign's is in the row.

### `soc pace [--addon <name>] [--campaign <id>]`: how much, how recently

Three shapes, two of them with the same keys; the first has different keys in a different order. Read them by key, never by position.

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

`soc pace --campaign <id>` is one campaign's own figures, the ones the campaign's `daily_cap` and
`min_gap_min` are enforced against in the hand-out, in the same three keys as `--addon` plus two
trailing ones:

```json
{
  "sent_24h": 2,
  "last_sent_at": "2026-12-10T09:14:56.928Z",
  "mins_since_last": 0,
  "effective_cap": 30,
  "send_window_open": null
}
```

`effective_cap` is the daily cap the hand-out trims on right now, an integer computed by the same SQL
expression the hand-out uses: `daily_cap` for a campaign with no ramp, the ramped figure (see
**Ramp** above) for one with a `ramp_days`, `0` for a `daily_cap` of `0`, and `null` when the
campaign has no `daily_cap`. A campaign that has never sent is on ramp day 1.

`send_window_open` is the send window (see **Send window** above) evaluated now by the same SQL
fragment the hand-out uses: `true` or `false` for a campaign with a `send_tz`, `null` for one with no
window rule. A `false` explains an empty hand-out for a campaign with approved drafts. Read it as you read the
other keys: a program that parses this output must ignore keys it does not know.

It counts every send of that campaign's drafts, whichever add-on (or hand) reported it. A campaign
that has never sent prints `sent_24h: 0` with `null` for the other two, never an empty result. A
paused or done campaign can still be read. `--campaign` takes the campaign's numeric `id` (the one
`soc campaigns` prints): anything else is exit 2, as is combining it with `--addon` or `--network`;
an integer that names no campaign is exit 3, one line on stderr and nothing on stdout.

## Results coming back

Three reports. Each takes `--addon <name>` to say who is reporting, and the name is stored with the
report. An unregistered name is refused with exit 3 and nothing is written. A **paused** add-on is
not refused: it may already have published the message, and refusing the report would lose the send
from the record. For the same reason none of the three looks at the campaign.

| Report | It means | Reported again |
|--------|----------|----------------|
| `soc sent` | it went out | exit 3: the draft is no longer `approved` |
| `soc failed` | the attempt did not go out | exit 3: the draft is no longer `approved` |
| `soc inbound` | a reply arrived | exit 0 and `"inserted": false` (`--file`: `"inserted": 0`); nothing is stored twice |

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

Retry-safe for the identical report only. If the first report's output was lost, repeat the call
exactly: the same `--url` and the same `--addon` (or none, if the first named none). Scout answers
exit 0 with the existing receipt and `"already": true`:

```json
{ "id": 42, "status": "sent", "interaction": "li-20261213-d42", "already": true }
```

and writes nothing: no second send-log row, no second out-interaction, and `sent_at`, `sent_url` and
the attribution stay as the first report left them. A first report has no `already` key. Every other
second `soc sent` still exits 3 because the draft is no longer `approved`: a different `--url`, a
different `--addon`, a name against a first report that named none (or the reverse), or no `--url`
at all. That refusal is deliberate, since it is also what tells two instances of an add-on that
are sending one draft to different urls or under different names (see [writing-an-add-on.md](writing-an-add-on.md), step 6). The draft's
status is the truth: read it with `soc show <id>`.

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

Retry-safe for the identical report only. If the first receipt was lost, call it again with the same
`--reason` (compared exactly, no trimming) and the same `--addon` (bare matches only bare) and you get exit 0,
`{"id": 3, "status": "waiting", "already": true}`, with nothing written: `failed_at` keeps the first report's
time. A first report keeps the receipt above, with no `already` key. A different reason, a different add-on,
bare-vs-named in either direction, no `--reason`, a draft that was never reported as failed, or a draft that is
`sent` or `skipped` still exits 3, because the draft is not `approved`. Two limits: a human who re-approved the
draft makes the next report a new failure (the approved path, unchanged), and a draft that was revised or
skipped after the report answers `already: true` only while the stored reason and add-on still match, which
records nothing.

### `soc inbound --network <network> --text "..." [--id <key>] [--person <id> | --address <address>] [--url <url>] [--reply-to <interaction id> | --draft <draft id>] [--kind <kind>] [--ts "<YYYY-MM-DD HH:MM>"] [--note "..."] [--addon <name>]`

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
derived from the report's own content: network, `ts`, kind, person, url, reply-to (a `--draft` counts as the interaction it resolves to) and text. A report
whose id already exists stores nothing and answers `"inserted": false`, at exit 0 — never an
error, never a second row.

The default id includes the minute, so an unkeyed retry in the same minute is the same report, and
one a minute later is a new message. Pass your own `--id` to make a retry safe for good.

`--addon` is not part of that derived id: who reports a reply does not make it a different reply. A
retry that names another add-on, or none, is still the same row and keeps its first attribution.

**`--address <address>` says who the reply is from, when the reporter knows a mailbox and not a person id.** A mailbox reply from a correspondent with no ledger-carrying send arrives with an address and no person; `--network` is the channel, and the person is the one whose `soc contact` contact point holds that (channel, address) — compared case-insensitively, and whatever its status (a `bounced` or `opted_out` contact point still resolves; the status only gates sending). The resolved id is used exactly where `--person` is, including in the derived id above, so `--address a@x` and `--person <that id>` are the same report: one row, and the second answers `"inserted": false`. An address with no contact point is exit 3 naming the network and the address, and nothing is written (Scout never invents a person from a mailbox; file one with `soc person` and `soc contact` first). `--address` together with `--person`, or an empty one, is exit 2.

**`--draft <id>` says which draft the reply answers.** An add-on holds the draft id from the
hand-out, but not the date `soc sent` stamped into the out-interaction's id
(`<network>-<YYYYMMDD>-d<draft id>`), so it cannot spell `--reply-to` for a message it sent. Pass
`--draft <the id it was handed>` and Scout looks the out-interaction up and stores its id as
`in_reply_to`: the reply is then threaded to the message. In the id derivation above, the reply-to
that goes in is that resolved interaction id, so `--draft 7` and `--reply-to <the `interaction`
of that draft's `soc sent` receipt>` are the same report: one row, and the second answers `"inserted": false`. The inbound
row itself carries no draft id of its own. `--draft` together with `--reply-to` is exit 2, as is a
`--draft` that is not a number. A draft that does not exist, or that was never reported sent (it
has no out-interaction), is exit 3 with one line on stderr and nothing written.

**A reply inherits its parent's campaign.** When the reply is linked (`--reply-to`, `--draft`, or a
file line's `reply_to` / `draft`), the in-interaction is stored under the same campaign as the
out-interaction it answers; a reply that links nothing, or whose parent names no campaign, has none.
There is no campaign flag: the campaign is never reported, only inherited, and the contract stays at
version 1.

Two values the database refuses end in exit 1: a `--network` other than `linkedin`, `x` or
`reddit`, and a `--reply-to` that names no existing interaction.

### `soc inbound --file <path|-> [--addon <name>]`

A batch of replies in one call: JSONL, one report per line, read from the file at `<path>` or from
stdin when the argument is `-`. One process, one database connection, and one transaction for the
whole file, where the flag form above costs a process start and a connection per reply and leaves a
stored prefix behind when it dies halfway.

Each line is a JSON object using the flag names without the dashes, with `--reply-to` spelled
`reply_to`: `network` and `text` (required, non-empty), and optionally `id`, `person`, `address`, `url`,
`reply_to`, `draft`, `kind`, `ts`, `note`. Every value is a string. `address` is the flag form's `--address`: the mailbox the reply came from, resolved to a person through `contact_points` on the line's `network` (a line carrying both `person` and `address`, or an empty `address`, is exit 2). `draft` is the flag form's
`--draft`: the id of the draft this reply answers (a line carrying both `draft` and `reply_to` is exit 2). The defaults are the flag form's: `kind` is
`reply`, and `ts` is the current UTC minute, read once per run so every line without a `ts` shares it.

```
{"network":"linkedin","person":"p-ann","url":"https://…/post","ts":"2026-12-10 09:22","text":"thanks, this helps","id":"my-addon-0001"}
{"network":"linkedin","person":"p-bob","url":"https://…/post","text":"and the price?","reply_to":"my-addon-0001"}
```

`--addon <name>` stays a flag and applies to every line; a line that carries `addon` is refused
(one call, one reporter). Any other per-report flag together with `--file` is exit 2. Blank lines
are skipped.

**The file is checked whole before the first write.** A line that is not a JSON object, a key
outside the list above, a value that is not a string, a missing or empty `network` or `text`, or an
empty `id`, a line carrying both `draft` and `reply_to`, or a `draft` that is not a number is exit 2:
one line on stderr naming the 1-based line (an unknown key also names the accepted keys), nothing on
stdout, nothing written. An unregistered `--addon` is exit 3, also before any write, and so is a
`draft` that names no draft or one never reported sent, or an `address` with no contact point on the line's `network` (the line is named; every distinct draft, and every distinct (network, address), of the
file is looked up in one query before the first write, so the file stays all or nothing). An empty file is exit 0 with `"count": 0`.

**One transaction.** If the database refuses a line (a `network` other than `linkedin`, `x` or
`reddit`, a `reply_to` that names no interaction) the whole file is rolled back and the call is exit 1
with the line number in the message: either every line is stored or none is. A `reply_to` may name an
interaction filed by an earlier line of the same file.

The receipt (exit 0) lists the lines in input order:

```json
{
  "count": 2,
  "inserted": 2,
  "results": [
    { "id": "my-addon-0001", "inserted": true },
    { "id": "li-in-202612100922-9d6b4b87942d", "inserted": true }
  ]
}
```

**Retry-safe line by line, and the same report by flag or by file is one row.** Each line is stored
with `on conflict (id) do nothing`, so sending the whole file again answers `"inserted": 0` and stores
nothing. A line without an `id` gets the same derived id the flag form gives the same report, so a
reply reported once with flags and once in a file is one row. That derived id carries the minute, so
give every line its own `id` when a retry may come more than a minute later.

A mailbox is one source of such a file: `scout_mail sync --replies-out r.jsonl` writes the matched replies as these lines (`id` is `mail-` and a hash of the Message-ID, so a replay stores nothing twice), and `soc inbound --file r.jsonl` files them; the `network`, `person`, `draft` and `url` come from the `ledger` the send item carried, and `soc inbound` is the judge of them (see `mail/README.md`, "Sync pass"). `examples/mail-sync-addon.mjs` runs the pair as one unattended pass a cron line can schedule (docs/writing-an-add-on.md, "A third example: the mailbox loop"). Its optional second pass reads the Sent folder the same way: `scout_mail sent-sync --hand-out h.jsonl` writes the messages the operator answered by hand, and `soc outbound --file h.jsonl` (a console command, not part of this contract, so `contract_version` stays 1) files them as `out` interactions with no draft and no add-on. With `MAIL_UNRECORDED_OUT` the same pass also flags the hand-sent messages no thread header matches (`sent-sync --unrecorded-out`, `soc unrecorded --file`, also console-only; the owner decides with `soc unrecorded confirm|dismiss`).

## Importers and enrichers

The commands above cover work going out and results coming back. An importer or enricher (an add-on
that files posts it collected) is named with `soc post --addon <name>`: the name is stored on the
post (`posts.addon`), an unregistered name is exit 3 (`add-on "x" is not registered: run soc addon
--name "x" first`) before anything is written, and a trailing `--addon` with no value is exit 2.
Naming a **paused** add-on is still accepted: the registry's stop sits on the hand-out alone. The
same url filed again by another registered add-on is re-attributed to it; filed again with no
`--addon` it keeps the stored name. `soc posts --addon <name>` lists only that add-on's posts, a post's
`addon` key in `soc posts` and `soc dossier` is the registered name or `null`, and
the name is exported and restored with the posts.

`soc person --addon <name>` works the same way for the people an importer or enricher creates or
researches: the same exit codes (a trailing flag is 2, an unregistered name is 3 with nothing written, a
paused add-on is accepted), the name stored in `people.addon`, output still `ok`. The last add-on to name
a person re-attributes them; a run with no `--addon` (a research-flag-only refresh included) keeps the
stored name, and a research-flag-only run that does name an add-on attributes an existing person. Every
row of `soc people` (which prints `channels` right after `network`: every channel the person is reached on, sorted, distinct, any contact point status) ends with an `addon` key (the registered name, or `null`), and `soc people --addon
<name>` keeps only the people that add-on attributed, exactly as `soc posts --addon` does (a trailing flag
is exit 2, an unregistered name exit 3, a paused add-on is accepted, it ANDs with `--network`/`--status`
and the other filters before `--limit`, and unattributed people never match). The `person` object of `soc
dossier` ends with the same `addon` key. The name is exported and restored with the people.

`soc contact --addon <name>` works the same way for the contact points an importer files: a trailing
flag is exit 2, an unregistered name is exit 3 with nothing written (an existing address included), a
paused add-on is accepted, the name is stored in `contact_points.addon`, and the output is still
`{id, inserted}`. The last add-on to name a contact point re-attributes it; a run with no `--addon` keeps
the stored name. Every row of `soc contacts` ends with an `addon` key (the registered name, or `null`),
and `soc contacts --addon <name>` keeps only that add-on's contact points on the same terms as `soc
people --addon` (ANDed with `--person`/`--channel`/`--status`/`--address` before `--limit`); there is no
`--addon` filter on `soc bounced` yet. The name is exported and restored
with the contact points. In the Django admin both attributions are read-only: the people and contact
points changelists end with an add-on column (empty when none was named) and an add-on filter, the
person change page shows the add-on beside its history, and the person form's save never rewrites it.
This is storage only: `soc post`, `soc person` and `soc contact` are not among
the eight commands, so `contract_version` is untouched.

`soc merge-person --from <id> --into <id>` is console only too, like `soc contact`: it is not part of the add-on contract, nothing is sent, and `contract_version` is untouched. It puts a person filed twice back into one row: `--from`'s contact points, drafts, interactions, questions, posts and lead are re-pointed to `--into`, `--from`'s `attributes` are laid under `--into`'s (`--into` wins a collision), its network contact point is filed on `--into` unless that address is already held, and `--from`'s row is deleted (its other column values are dropped with it). Both people having a lead is exit 3 and nothing is written. Interaction ids already minted keep their value, but they are content hashes that include the person (`inboundId`), so an add-on that re-sends an identical report naming the old `--from` id has it refused as an unknown person, not deduped: after a merge, report under the `--into` id. A re-run of the merge itself is exit 3 `no such person <from>`.

`soc same-person [--include-same-network] [--limit <n>]` is the read-only finder for it, console only as well: it lists groups of `people` rows whose normalised name is equal (by default only groups spanning two or more `people.network` values), with each row's `lead_stage`, `interactions` and `drafts` counts so you can choose `--into` and see a both-have-a-lead collision first. A match is a candidate, not a verdict (common names collide): nothing is merged, so check the rows and then run `soc merge-person --from <id> --into <id>`.

A runnable importer that uses all three, with the traps (a bare `soc person` re-run resets an existing person's status to `watching`), is `examples/csv-importer-addon.mjs`, walked through in `docs/writing-an-add-on.md` ("A second example: an importer").

## Finding replies to answer

`soc needs-reply [--campaign <id|name>] [--network <n>] [--limit <n>]` is the read for the replies still
waiting on a human: a JSON array, one row per person whose latest interaction is inbound and to whom no
open draft (`waiting` or `approved`; a `draft`-status row does not count) is addressed. A row carries
`id`, `name`, `network`, `channels` (every channel the person is reached on: `network` plus their contact points' channels, sorted, distinct, a bounced address included, never `null`), `status`, then `last_in_ts`, `last_in_id`, `campaign_id` (that message's own
campaign, `null` if it names none) and `text` of the person's latest message, oldest waiting first. An
add-on that writes answers reads this list, files its reply as a draft (`soc add ... --person <id>`), and
the person drops off the list the moment that draft is `waiting`. `--campaign` keeps only people
contacted in that campaign (a sent draft of it, or an outbound interaction naming it); an unknown
campaign is exit 3. `--network <n>` keeps a person filed on that network or holding a contact point on that
channel (whatever its status), as `soc people --network` does; the `network` key still prints `people.network` and `channels` lists every channel the person is reached on, so a row shows why it matched.
A person the operator answered by hand leaves the list once the answer is filed with `soc outbound` (an `out` interaction with no draft, console only and not part of this contract); an add-on does not call it.
`--limit` defaults to 50, at most 500 (anything else is exit 2).

It is the same list as the Django admin's "needs a reply" filter, and the same definition is written
twice on purpose (two runtimes): the SQL is tied to `_awaiting_reply_people` and `_contacted_in` in
`web-django/social/admin.py` by a comment and by mirrored tests. It is a storage readout, not one of
the eight commands, so `contract_version` is untouched. Known limit: "latest" is a text sort on `ts`
(then `id`), so an approximate `~` stamp sorts last; only people that exist in `people` appear.

`soc waiting-on-them [--campaign <id|name>] [--network <n>] [--quiet-days <n>] [--limit <n>]` is the read for
the people WE wrote to who went quiet, the half of the worklist `needs-reply` does not cover: a JSON array,
one row per person whose latest interaction is outbound, with no open draft (`waiting` or `approved`) addressed
to them and no `bounced` or `opted_out` contact point. A row carries `id`, `name`, `network`, `channels` (as in `soc needs-reply`; a bounced address is still listed there, though it excludes the person), `status`,
`last_out_ts`, `last_out_id`, `campaign_id` (that message's own campaign, `null` if none), `last_sent_at` (the
newest `sent_at` of their sent drafts, any campaign) and `days_quiet` (whole days since it, on the database
clock; both `null` when no draft of theirs was ever sent), longest quiet first. `--quiet-days <n>` (1..3650)
keeps only people quiet for at least `n` days and drops those with an unknown age; `--campaign`, `--network`
(a person filed on that network or holding a contact point on that channel; a bounced contact point still
matches the filter, but still excludes the person) and `--limit` are as in `needs-reply`. Like `needs-reply` it is a storage readout and is not part of the
contract: `contract_version` is untouched. An add-on that follows up reads this list, files the follow-up as a
draft, and the person drops off it the moment that draft is `waiting`.

`soc leads [--stage <s>] [--stage-before <ISO 8601>] [--untouched] [--limit <n>]` is the read for the lead funnel
joined to our drafts: a JSON array, one row per lead (`id`, `person`, `name`, `network`, `channels` (`network` plus the person's contact point channels, sorted, distinct), `stage`, `stage_at`,
`days_in_stage`, `deferred_until`, `days_until_due`, `open_drafts`, `sent_since_stage`, `hand_sent_since_stage`, `last_sent_at`, `suppressed`),
oldest stage first. `deferred_until` (`YYYY-MM-DD` text) and `days_until_due` (that date minus the database's current
date; negative = overdue) are `null` unless the lead is deferred with a return date; `soc due-back` is the windowed
read, these two only show the date beside the stage.
`--untouched` keeps the leads with no open draft, no sent draft or hand-sent interaction since `stage_at` and no `bounced` or `opted_out`
contact point; `--stage connected --untouched` is "accepted and not written to". An add-on that opens
conversations reads this list and files each opener as a draft; the lead drops off it the moment that draft
exists. "Written to" is `drafts.sent_at` plus `hand_sent_since_stage` (`out` interactions with no draft, minute-precision `ts` at or after `stage_at`). **Hand-sent messages:** a message sent by hand is seen ONLY if it was recorded as an `out` interaction with no draft (written by `soc outbound`, in a batch by `soc outbound --file` from `scout_mail sent-sync`, or by import); a hand-sent message that was never recorded is invisible to any database read. Only a real stamp counts (`YYYY-MM-DD`, a space or `T`, `HH:MM`): an approximate `~` stamp is never counted. `ts` is read as the UTC stamp the console itself writes, minute precision and inclusive, so an operator who imports local-time stamps shifts the boundary. Like `needs-reply` it is a storage readout and is not part of the contract: `contract_version` is
untouched.

`soc funnel [--stage <s>] [--blocker <b>] [--limit <n>]` is read-only and answers "where does everyone stand, and what
is holding each one" in one read, replacing the by-hand join of `people --unresearched`, `queue`, `leads` and
`waiting-on-them`. It prints one JSON object with three keys in order: `counts` (`[{stage, blocker, people}]` over the
whole funnel, ignoring every flag, ordered by stage then blocker as listed below, zero groups omitted),
`unaddressed_open_drafts` (drafts in `waiting` or `approved` with no `target_person`: counted here, never a blocker; `soc queue --unaddressed` lists them and `soc address` attaches one to a person)
and `people` (one row per lead, oldest stage first by `stage_at`, then `id`, filtered by `--stage` / `--blocker` and
trimmed by `--limit`, default 50, 1..500, else exit 2; an unknown `--stage` or `--blocker` is exit 2 before any query).
Row keys, in order: `id` (the lead id, a string), `person`, `name`, `network`, `channels` (as in `soc leads`), `stage`,
`stage_at`, `days_in_stage` (database clock), `blocker`, `timezone`, `researched_at`, `drafts_draft`, `drafts_waiting`,
`drafts_approved` (drafts addressed to the person, by status), `last_sent_at`, `out_without_draft`, `hand_sent_since_stage`, then `recipient_local_hour` (the hour now in `people.timezone` on the database clock; null when the zone is missing or not a known zone name) and `drafts_approved_held` (approved drafts held for the recipient, see below). The `blocker` is
ONE value per lead, the first match of this table, evaluated in SQL:

| # | condition | blocker |
|---|-----------|---------|
| 1 | stage `dead` / `client` / `deferred` | `dead_end` / `none` / `deferred` (the return date stays with `soc due-back`) |
| 2 | any contact point `bounced` or `opted_out` (the `soc leads` predicate) | `suppressed` |
| 3 | stage `invited` | `waiting_on_them` |
| 4 | stage `candidate`, `commented`, `connected` or `talking`, in this order: `people.researched_at` is null | `not_researched` |
| | `people.timezone` is null | `no_timezone` |
| | a draft addressed to the person in status `draft`, else `waiting` | `draft_unfinished`, `waiting_for_approval` |
| | else approved drafts, EVERY one of them held for the recipient | `waiting_for_recipient_hours` |
| | else an approved draft | `approved_not_sent` |
| | the person's latest interaction is inbound (as `soc needs-reply`: `ts collate "C" desc, id desc`) | `needs_reply` |
| | a sent draft with `sent_at >= stage_at`, or a hand-sent `out` interaction (no draft) since `stage_at` | `waiting_on_them` |
| | otherwise | `no_text` |

`waiting_on_them` is one value, listed in `counts` where the table first yields it (row 3). An approved draft is **held for the recipient** when its campaign (`drafts.campaign_id`) has both `send_from_hour` and `send_until_hour`, `people.timezone` is a zone name the database knows, and the hour now in that zone is outside `[send_from_hour, send_until_hour)` (until exclusive, as the campaign rule; `send_days` is not applied; the clock is the database's). A draft with no campaign, a campaign without hours, or an unknown zone name is never held, and a person with any approved draft that is not held stays `approved_not_sent`. This is a **read**: the hand-out (`soc approved`) still judges the campaign window in the campaign's own zone and is unchanged, and the add-on's runner still decides the send. The recipient's hours are the campaign's hour band read in the recipient's zone; no per-person working hours exist. `out_without_draft` is the
all-time number of the person's `out` interactions with no `draft_id` (a message sent by hand): information only.
`hand_sent_since_stage` is the number of those whose `ts` is a real minute-precision stamp at or after `stage_at`; it
feeds the blocker, so a hand-sent message counts as written-to (`needs_reply` and `suppressed` still win). **Hand-sent messages:** a message sent by hand is seen ONLY if it was recorded as an `out` interaction with no draft (written by `soc outbound`, in a batch by `soc outbound --file` from `scout_mail sent-sync`, or by import); a hand-sent message that was never recorded is invisible to any database read. Only a real stamp counts (`YYYY-MM-DD`, a space or `T`, `HH:MM`): an approximate `~` stamp is never counted. `ts` is read as the UTC stamp the console itself writes, minute precision and inclusive, so an operator who imports local-time stamps shifts the boundary.
Storage readout only; not part of the add-on contract, so `contract_version` is untouched.

## Exit codes and streams

| Code | Meaning | stdout | stderr |
|------|---------|--------|--------|
| 0 | the command ran | the result: JSON, or a plain string | empty |
| 1 | unexpected failure — the database cannot be reached or is not migrated, or a value it refuses | empty | `error: …` |
| 2 | usage — a missing argument, a flag without its value (`--addon` as the last token), an unknown command, or an unknown flag on a contract command: a misspelled `--addon` (`--addonn`) is refused here, on the hand-out and on the reports alike, instead of being read as no `--addon` | empty; the unknown command also prints the help | one line; an unknown flag also names the flags that command accepts |
| 3 | state refusal — well formed, and the state says no | empty | one line |

- JSON is printed with two-space indentation. A plain-string result — `no such draft`,
  `schema applied` — is printed as it is, without quotes: do not hand it to a JSON parser.
- Every refusal is on stderr with stdout empty, so a caller that parses stdout as JSON never reads
  a refusal as an empty queue. The one exception is the unknown command (exit 2), which prints the
  help on stdout and its reason on stderr.

## What the version number is

`soc contract` is read-only, takes no flags (an unknown flag is exit 2, like the eight contract
commands) and needs no database or `DATABASE_URL`. It prints one JSON object, two-space indented:

```json
{
  "contract_version": 1,
  "commands": { "approved": ["--addon"], "show": [], "...": "..." },
  "handout_keys": ["id", "network", "kind", "target_person", "target_url", "target_note", "body", "campaign_id"],
  "exit_codes": { "0": "ok", "1": "…", "2": "…", "3": "…" }
}
```

- `contract_version` is an integer, and it names this contract: the number in this document's title.
- `commands` is the eight commands of the table above, each with the flags it accepts — the same
  table that makes any other flag exit 2.
- `handout_keys` is the ordered list of keys of a `soc approved` row, read from the constant the
  SELECT uses.
- `exit_codes` is the table of [Exit codes and streams](#exit-codes-and-streams), one line each.

**When it changes.** The integer changes only when an existing output or refusal changes meaning, or
when a key is removed or reordered. Adding a command, a flag or a trailing key to the hand-out does
**not** change it, so an add-on must ignore keys and commands it does not know.

**What it is not.** It is not an envelope: no other output carries it. It is not negotiation: there
is no minimum-version flag, and Scout never refuses a caller for the version it was written against.
It is a marker an add-on reads and compares with the one it was written for, and it proves nothing
about who is calling (identity is still a claim).

## What version 1 does not promise

- **Identity is a claim, not a check.** `--addon <name>` is a name the caller states. Nothing
  verifies who is calling.
- **`--addon` is optional everywhere it exists.** Without it nothing is checked against the add-on
  registry and nothing is attributed to an add-on: bare `soc approved` is handed the queue whatever
  the registry says (a campaign's lifecycle and limits still apply, being facts about the rows), and
  a bare `soc sent` counts against no add-on's cap — though still against its campaign's.
  `/queue/addons/` states, above the cards, how many sends and failures of the last 24 hours were
  reported with no add-on named, and links the sends to the Interactions list filtered to them.
- **No authentication.** Whoever can run `soc` can read the queue and report. The permission is the
  database connection (`DATABASE_URL`, which `lib/db.mjs#loadEnv` reads from the environment or
  from Scout's `.env`).
- **No version in any other output.** Only `soc contract` names the version. No other output is
  wrapped in anything that carries it: `soc approved` prints a bare JSON array, and an add-on that
  wants the version asks `soc contract` once, at start-up.
- **Ids are strings in the hand-out.** `id` and `campaign_id` are strings in `soc approved` and
  `soc show`; the `id` in a `sent` or `failed` receipt is a number.
- **Reporting is never gated by a stop on the hand-out.** A paused add-on can report, and a draft
  in a paused campaign — or in one at its cap or inside its gap — can be reported sent or failed.
  The stops sit on the hand-out alone.
- **A short hand-out does not say why.** An add-on handed fewer rows than it expected cannot tell
  from the array whether a campaign is at its cap or inside its gap: both answer with a shorter array
  at exit 0. Read `soc campaigns` for the campaign's `daily_cap` and `min_gap_min`, then
  `soc pace --campaign <id>` for its `sent_24h`, `effective_cap` and `mins_since_last`: `sent_24h` at
  or above `effective_cap` (the `daily_cap`, lowered by a ramp; equal to it with no ramp) is the cap,
  `mins_since_last` below `min_gap_min` is the gap. `soc show <id>` reads a
  draft, not its campaign.
  For the add-on's own gate (paused, daily cap, minimum gap) the "hand-out now" line on each `/queue/addons/` card says which of the three would refuse a call now, with the minutes left on a gap; "open" there means the gate would not refuse, not that rows will come.
- **Only `soc inbound`, an identical `soc sent` and an identical `soc failed` are retry-safe.** `soc inbound` is retry-safe in the batch form too. `soc sent` is retry-safe for the identical report only (same `--url`, same `--addon`): exit 0, `"already": true`. `soc failed` is retry-safe for the identical report only (same `--reason`, same `--addon`): exit 0, `"already": true`, nothing written. A `soc sent` that differs in url or add-on, or a `soc failed` that differs in reason or add-on, exits 3.
- **An unknown id is not an error** on `soc sent` and `soc failed`: exit 0, `no such draft`.
- **The hand-out is not a lease.** Nothing is reserved between two calls.

## How this document is checked

`test/addon-contract-doc.test.mjs` needs no database. It reads this file and `soc help`, and pins:

- every command of the first table — the one between the `contract:commands` markers — to a line
  of `soc help` that starts with that command;
- the keys of the hand-out table — between the `contract:handout-keys` markers — to the keys
  `soc help`'s `approved` line names, in the same order.

That help line is itself pinned to the rows `soc approved` really prints by
`test/soc-campaign-lifecycle.test.mjs`. So the chain is: the printed row, then `soc help`, then this
document. The rest of this file is prose that nothing pins automatically: it was checked by
measuring `soc` against a scratch database. The `approved` help line names the row's keys and the
`--addon` refusals, not the campaign's lifecycle or its limits, so a change to those stops moves no
table here and turns no example red: it has to be re-measured, and the prose above rewritten to
match.

`test/soc-contract.test.mjs` pins `soc contract` itself: it runs without `DATABASE_URL`, its
`commands` equal the first table of this document and `CONTRACT_FLAGS`, its `contract_version`
equals the integer in this document's title and, with a database, its `handout_keys` equal the keys
of a real `soc approved` row.
