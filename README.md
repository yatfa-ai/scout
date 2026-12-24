# Yatfa Scout

A human-in-the-loop approval queue for social-media posts and replies. An agent (or a person)
drafts the texts, a human approves each one individually, and only approved texts are meant to
be sent. Scout keeps the queue, the send log, inbound replies, market questions and a small
lead funnel in Postgres.

Scout is the bookkeeping and the gate. It never talks to a social network itself.

## How it works

```
Postgres  <--  soc   (CLI: queue, drafts, send log; used by the agent)
    ^
    '--------- web   (localhost:4177: the approval screen for the human)
```

- **`soc`** reads the queue, files drafts and records outcomes. It publishes nothing:
  `soc sent <id>` refuses any draft that is not in status `approved`.
- **`web`** is a single screen for the approver: the queue with approve / edit / skip buttons,
  the send log, market questions, replies, leads and people.
- **Sending happens outside the app**, by the operator, and only for approved rows.

## Draft lifecycle

```
draft -> waiting -> approved -> sent
                \-> skipped
```

`waiting` → (approver clicks *Send*) → `approved` → (sender posts, then `soc sent`) → `sent`.
On the web screen, approving changes **exactly one row**; no other draft is touched. One text,
one approval. An approved card says «held» instead of «the agent will send it» while its campaign is
paused or done, its send window is closed, or its daily cap or minimum gap leaves no room for it
(the same rule `soc approved` applies); a waiting card of a paused or done campaign, or of one whose send window is closed, carries one warning before the click («Campaign is paused», «Send window closed»), and the help line says the same exception. Every card also says who it is for and what happened with that person before: the recipient («for Ann (linkedin)», or «for Ann (email, linkedin)» when the person is reached on more than one channel — the filed network plus every contact point's channel), and, when there is something beyond this draft to say, one line under the note — «Earlier with this person: 1 sent (Alpha), 1 reply; also open: 1 draft in Beta». The replies pane says what each reply answers as well — *in reply to* — read from the message's own `in_reply_to`, the parent's own label (`ts network direction/kind`, the same string the admin pane shows); a reply that threads to nothing names nothing. The waiting pane can be narrowed to the drafts waiting on the operator (*only those waiting on you*, with an «N of M» count) — the approved drafts, which the agent will send, drop out of the list. A *templates* tab approves a template's text the same way the Django page `/queue/templates/` does: *Approve* moves one waiting template to approved, *Withdraw approval* returns it, a draft template is not listed, and nothing is created or sent. A read-only *campaigns* tab lists each campaign with its seven progress figures (*drafts*, *waiting on you*, *sent*, *skipped*, *people contacted*, *people replied*, *needs a reply* — the same counts as the admin's columns; *waiting on you* counts drafts, *needs a reply* counts people whose latest interaction is inbound with no open draft of ours); a second line per campaign carries its sending policy and pace state (*daily cap*, *ramp (days)*, *cap now*, *minimum gap*, *send window*, *sent, last 24h*, *last sent* — the admin's pace columns, read from the same SQL `soc approved` enforces, so a campaign held by its cap or gap can be told from a healthy one; the window is the rule, not whether it is open right now); it has no button and no filter. The *people* tab says, per person, whose turn it is (*needs a reply*, *reply being written*, *waiting on them*, *no messages yet* — the admin's four `turn` states) and when we last sent to them (*last sent*, `-` when never), read from the same definitions the admin's columns and `soc needs-reply` / `soc waiting-on-them` use; it too is read-only. A *reached on* select above the table (*all channels* plus one option per served channel, with an «N of M» count) narrows the rows client-side: the twin of the Django *reached on* filter and `soc people --network`, same rule (filed on that channel or holding a contact point on it, any status). A *same name* select beside it (*all people* / *on another network* / *on any network*) keeps the people another person row shares a normalised name with (trimmed, runs of whitespace collapsed, case ignored), computed over every served person and ANDed with the channel select: the twin of the Django *same name* filter and of `soc same-person` (*on another network* is its default groups, *on any network* is `--include-same-network`); a match is a candidate only and merging stays `soc merge-person`; nothing is written or sent. A *contact point* select (*all people* / *own network has none*) keeps the people with no contact point on their own network (a contact point of any status counts as present), ANDed with the other two selects: the Node twin of `soc people --no-contact-point` and of the Django *contact point* filter.

## Quick start

Requires Node 20+ and a Postgres database.

```sh
npm install
cp .env.example .env            # set DATABASE_URL
node bin/soc.mjs migrate        # apply schema.sql (idempotent; also backfills one contact point per existing person on their network (`soc person`, `bin/import.mjs` and the Django admin's People add form file it for each new person), see "Contact points")
npm run web                     # http://127.0.0.1:4177
node bin/soc.mjs help           # CLI reference (incl. `pace`: last send and sends in 24h, for add-ons that pace themselves)
node bin/soc.mjs queue          # the drafts of one status (`--status waiting|approved|sent|skipped|draft|all`), one row each; the last key, `skip_reason`, is the stored decline reason cut to 200 characters, and `null` means none is stored, never that the draft was not declined
node bin/soc.mjs queue --unaddressed   # only the drafts with no `target_person` (ANDed with `--status`)
node bin/soc.mjs address <draft-id> --person <person-id>   # attach an existing draft to a person; see "Addressing a draft"
node bin/soc.mjs campaigns      # the campaigns: id, name, purpose, status and limits (`soc campaign --name …` creates or changes one)
node bin/soc.mjs templates      # the stored message templates (`soc template …` stores one; see Templates)
```

## Configuration

| Variable         | Default            | Purpose                                              |
|------------------|--------------------|------------------------------------------------------|
| `DATABASE_URL`   | read from `.env`   | Postgres connection string                           |
| `PORT`           | `4177`             | Port of the web screen (always bound to `127.0.0.1`) |
| `SCOUT_DATA_DIR` | `./data`           | Where `soc export` writes and `import` reads JSONL   |
| `SECRET_KEY`     | read from `.env`   | Django secret key (`web-django/` only), never committed |
| `DEBUG`          | off                | Django debug mode (`web-django/` only)               |
| `SCOUT_ENV_FILE` | `./.env`           | Which dotenv file `web-django/` and `mail/` read     |
| `SCOUT_SMTP_HOST`, `SCOUT_SMTP_PORT`, `SCOUT_SMTP_SECURITY`, `SCOUT_SMTP_USER`, `SCOUT_SMTP_PASSWORD` | empty | SMTP settings (`mail/` only, see `mail/README.md`); the password is a secret |

## Tests

```sh
npm test
```

Built-in `node:test`, no extra dependencies. The web tests and the `soc` CLI usage checks need no
database, and neither do the usage checks of the `lead` CLI, the `soc revise` help check or the
`soc add --status` refusals. The import tests, the `lead` funnel checks, the `soc revise` status
guard and the `soc add` row checks need a real Postgres: set `TEST_DATABASE_URL` (they create and
drop a scratch database) — without one those tests are skipped.

The email package in `mail/` (Python stdlib only, no database) has its own tests, run from the
repository root and separate from `npm test` and the Django suite:

```sh
python3 -m unittest discover -s mail/tests -t mail
```

## mail

`mail/` holds `scout_mail`, the first slice of the email channel: a Python-stdlib-only package that
builds an RFC 5322 message, renders it in a dry run that never opens a socket, and holds an SMTP
transport, and `python3 -m scout_mail send` runs a send pass over a batch of approved items (a dry run
unless `--send`; tested against a fake server; the opt-in `--append-sent` files a Sent copy by IMAP). It sits
outside `web-django/` on purpose and is not packaged: only the scheduled inbox pass in `web-django/mailflow`
reaches it, by path (see *Background jobs* and `mail/README.md`).

## web-django

The Django 5 rebuild (v2) lives in `web-django/` and adopts this same `social` database: every
model is unmanaged, so it issues no DDL and changes no data. What it serves today:

- **`/` and `/queue/` — the approval queue**, the only surface that writes `drafts`: approve,
  unapprove, edit and skip, each a form POST through the same guarded transitions as the Node
  web app (`web/server.mjs`, the parity reference). `/` redirects there, and for a visitor who
  is not logged in it ends at the admin login and comes back to the queue afterwards. An approved
  draft is stamped *held* instead of *agent will send* while its campaign is paused or done, and
  also while an active campaign's send window is closed (judged by the database's own clock with
  the rule `soc approved` applies, so the stamp and the hand-out agree); Approve stays allowed.
- **`/queue/templates/` — template approval**, on its own page (the *Templates* link in the
  queue's nav): *Approve* / *Withdraw approval* for a stored message template's text, one guarded
  `UPDATE` of one `templates` row each. It approves the text once, creates no draft and sends
  nothing — see *Templates* below.
- **`/queue/addons/` — the add-on pause lever**, the operator's central stop for a misbehaving
  add-on from the web (staff only, like the queue). One card per registry row, ordered by name,
  with its note, Active or Paused (the reason and the time when paused) and its two limits.
  **Set limits** writes the daily cap and the minimum gap together, one guarded `UPDATE` of those
  two columns (blank or `none` clears a limit, `0` is a measured zero, anything that is not a
  non-negative whole number is refused and writes neither); it works on a paused add-on without
  resuming it and leaves the same two columns `soc addon --daily-cap --min-gap-min` leaves.
  **Pause** takes an optional reason and **Resume** clears it: each is one guarded
  `UPDATE` with the add-on's current state in its `WHERE` clause, so pausing a paused add-on or
  resuming an active one is refused (`nothing changed (wrong status)`) and changes nothing, and
  both leave the same row `soc addon --enabled false --reason` / `--enabled true` leave. A paused
  add-on is handed nothing by `soc approved --addon <name>`; pausing does not recall anything
  already handed out, and reports from a paused add-on are still accepted. An add-on is not
  registered here, and its note is not edited here: both stay with `soc addon`.
- **The admin over the twelve models** — one per table, the `channels` table (the `network` vocabulary) included, which is listed view-only because `soc channel` writes it: the pane shows each channel's name, label and created stamp and how many people, contact points, drafts, interactions and templates sit on it (real zeros for a channel with nothing on it), and no `network` field is a foreign key to it on the Django side. Six of its panes are on the queue's tab row: campaigns, the send
  log (*Sent*), leads, market questions, the replies to us (`direction = in`) and people. Its
  changelists carry the content the Node screen puts in front of the operator, so each pane is
  readable without opening a detail page. The interactions changelist — the record of what
  actually went out — also names the campaign each message belongs to, read from the message's own
  `campaign_id`, and its sidebar filters by one; a reply names its parent's campaign, an imported
  past contact the `campaign` it was written with, and a message with none (an unlinked reply,
  anything written before campaigns existed) names none and says so. It names the add-on each report was filed by as well, and
  its sidebar filters by one, so the figures the `addons` pane shows can be traced to the rows
  behind them; a report filed with no `--addon` names none and says so. It says what each reply
  answers as well — *in reply to* — read from the message's own `in_reply_to`, the thread link
  every writer fills: a reply names the message it threads to by that message's own label
  (`ts network direction/kind`, locatable in this same newest-first list), and a message that
  threads to nothing (every out row, an unlinked reply, a row imported before threading was
  written) names none and says so. The people changelist says
  whose turn it is with each person — *needs a reply*, *reply being written* (an open draft
  waits in the queue), *waiting on them* or *no messages yet* — and filters by it, so a person
  who replied and was never answered no longer looks like one still waiting on us. A *follow-up due* filter (any age, or quiet 7, 14 or 30 days or more) and a *last sent* column on that changelist read the same definition as `soc waiting-on-them [--quiet-days N]`, aged by the database-clocked `drafts.sent_at`. `drafts` is
  listed
  there too, but view-only — the queue owns its writes, and it shows which campaign each draft
  belongs to. For a draft whose last send attempt came back failed it also says when and which
  add-on reported it (*last failure*), and its sidebar filters by that add-on and by *a failure
  on record*, so the `addons` pane's "N failures" can be traced to the messages behind it; a
  failure reported with no `--addon` names none and says so. It is a record of the last
  attempt that nothing clears when the draft is approved again, not a sign the draft is failing
  now. `campaigns` is listed there as well, and it is one of the two surfaces that create one (the admin form here, and `soc campaign`'s upsert on the console); the primary web screen lists campaigns read-only, a *campaigns* tab with each campaign's drafts / waiting on you / sent / skipped / people contacted / people replied / needs a reply figures and its pace line (daily cap / ramp (days) / cap now / minimum gap / send window / sent, last 24h / last sent), all the admin's own, and creating or moving a campaign stays on the admin form and `soc campaign`. A campaign's sending policy is `daily_cap`, `min_gap_min` and `ramp_days`, set on its form or with `soc campaign --daily-cap/--min-gap-min/--ramp-days <n>|none` and enforced in the `soc approved` hand-out, plus an optional send window (`send_tz`, `send_from_hour`, `send_until_hour`, `send_days`, set on its form (a `send window` column reads it back) or with `soc campaign --send-tz <IANA zone> --send-hours 9-17 --send-days mon-fri`, each `none` to clear; campaign-local, no window without a zone; `docs/add-ons.md` has the rule); `ramp_days` makes the cap reach `daily_cap` in 24-hour steps over that many days from the campaign's first send (30 over 5 days is 6, 12, 18, 24, 30; `docs/add-ons.md` has the rule). Its pane shows `ramp (days)` and `cap now` beside `daily cap`: `cap now` is the cap `soc approved` applies today (6 on day 1 of that example, 30 once the ramp is over), before the sends in the last 24 hours are subtracted, so a ramped campaign reading *sent, last 24h* 6 is held by its cap and not broken. Its pane also counts *skipped* (the campaign's drafts the approver declined; a positive figure opens the Drafts list filtered to them, and that list's *rejection reason* column, which is searchable, says why) and *people contacted* (distinct people addressed by a sent draft of the campaign or by an outbound message that names it, so an imported past contact counts) and *people replied* (those of them with an inbound interaction attributed to the campaign): a reply naming a campaign counts in that campaign only, and a reply naming none counts in every campaign its sender was contacted in, since an inbound message need not name a draft or a campaign; a reply naming a campaign its sender was not contacted in counts nowhere. *Needs a reply* is still attributed by person, so a person contacted in two campaigns counts in both. `addons` is listed
  there too, view-only as well: its levers live on `/queue/addons/` (below) — pause, resume and the two limits — and registering stays with `soc addon`. It is the one
  surface that shows the full reason an add-on gave for a failed send, and that gathers what it
  has reported back — its failure count and last failure, and the replies it filed — beside its
  sends in the last 24 hours and its last send. The failure and reply counts link, when above
  zero, to the drafts and the incoming interactions behind them; the 24-hour send count does not,
  because the interactions list has no such window. `templates` is listed there too, view-only: it shows
  each stored message text with its campaign, network, kind and status, and has no approve
  button, because a template is approved on `/queue/templates/` — see *Templates* below.
  `contact_points` is listed there too, view-only: contact points are read in the admin and
  written by `soc contact`, and deleting a person who still has one is refused in the admin,
  naming the rows, instead of failing in the database. `posts` is listed there too, view-only,
  the same way: posts are read in the admin and written by `soc post`, which owns the
  upsert-on-url and add-on rules, and a person who still has one is refused with the post
  named. A date or a count nobody observed is blank there, and a measured `0` shows as `0`.
  The eleven columns `schema.sql` gives a `DEFAULT now()` —
  `created_at` on `people`,
  `drafts`, `campaigns`, `leads`, `addons`, `templates`, `channels` and `contact_points`, plus `leads.stage_at`, `leads.updated_at` and
  `posts.collected_at` — are the database's to
  fill, so adding a person, a campaign or a lead needs no hand-typed timestamp, a correction
  leaves `created_at` exactly as it was, and advancing a lead bumps `updated_at` the way
  `bin/lead.mjs` does on both of its write paths — which is what makes the just-advanced lead
  the first row of a changelist ordered by `-updated_at`. Eight of the eleven stay changelist
  columns, where they are scanned, and are no longer on the detail pages; `addons.created_at`,
  `templates.created_at` and `contact_points.created_at` are the exceptions — the add-on changelist
  gives its row to those figures and the template and contact-point changelists to their own
  columns, so each stamp is read on the detail page instead (`posts.collected_at` and `channels.created_at` are changelist columns
  and, being read-only, are on the detail page as well).

**The Node app (`npm run web`, port 4177) remains the primary UI** until the acceptance-parity
slice of the rebuild is done.

```sh
python3 -m venv .venv && . .venv/bin/activate
pip install -r web-django/requirements.txt
cp .env.example .env                 # set DATABASE_URL and SECRET_KEY
cd web-django && python manage.py runserver 127.0.0.1:8000   # http://127.0.0.1:8000/
```

Settings read `DATABASE_URL`, `SECRET_KEY` and `DEBUG` from the environment, or from the
repo-root `.env` that `lib/db.mjs` already reads. `DATABASE_URL` and `SECRET_KEY` have no
fallbacks: a missing value is a boot failure, the same way `loadEnv()` throws. `DEBUG` is off
unless set, and the run above is the whole command: the project serves the admin's own CSS and
JS itself, from `socweb/urls.py`, so the ops surface comes up styled and with its JavaScript
alive without `DEBUG` and without any `runserver` flag. What that route exposes is Django's
admin asset directory and nothing else — no project `static/` directory, no `STATIC_ROOT` and no
`collectstatic` step — on the loopback interface the settings already pin. A request that fails
prints its traceback — the exception, its message and the path — to that same console, so
`DEBUG=1` is not needed to find out why a page answered «Server Error (500)»; the response itself
stays Django's bare error page.

The admin needs a Django user, and the queue is staff-only too, so the same login gates both.
Django keeps its users, sessions and admin log in its own tables, which the `social` database
does not have yet. Creating them is a one-time

```sh
cd web-django && python manage.py migrate && python manage.py createsuperuser
```

This is safe and was verified on a copy of the schema: all twelve Scout models are unmanaged,
so `migrate` emits no DDL for them — it only adds Django's own `auth_*`, `django_*` tables, and
`people`, `campaigns`, `drafts`, `interactions`, `questions`, `ledger`, `leads`, `addons`, `templates`, `channels`, `contact_points` and `posts`
come out byte-identical, constraints, indexes and rows included. The schema still changes only
through `schema.sql`, and it covers twelve tables, one model each: the `channels` table — the
`network` vocabulary of `people`, `drafts`, `interactions` and `templates` — is modelled so its
admin pane can read it, and no `network` field is a foreign key to it on the Django side.

### Background jobs

`web-django/jobs` is a Postgres-backed job queue ([Procrastinate](https://procrastinate.readthedocs.io/),
pinned in `web-django/requirements.txt`; it is the one deliberate exception to "no Celery, no
Redis" — queue and schedule live in the same Postgres, so there is no broker to run). This slice
carries a trivial `scout.ping` task, the scheduled inbox pass `scout.mail.inbox`, the Sent-folder pass
`scout.mail.sent` and the send pass `scout.mail.send` (all below).

```sh
node bin/soc.mjs migrate                  # creates the procrastinate_* tables (schema.sql, idempotent)
cd web-django && python manage.py jobs_worker          # runs until Ctrl+C / SIGTERM
cd web-django && python manage.py jobs_worker --once   # exits when the queue is drained
```

- The job tables come from `schema.sql`, like every other table, and **not** from
  `manage.py migrate`: `procrastinate.contrib.django` is deliberately not installed (its
  migrations would re-run the same non-idempotent DDL). The block in `schema.sql` is vendored from
  the pinned package; a version bump needs a deliberate migration block there, because Procrastinate
  keeps no schema-version table and a re-run of `schema.sql` never upgrades an existing install.
- The worker runs under Django, so later tasks can use the ORM. It reads the same `DATABASE_URL`
  as the web app. `--queue <name>` (repeatable) limits it to some queues.
- The web app never needs the worker running: deferring a job is one `INSERT`.
- Python 3.10 or newer, the floor `mail/README.md` states: Procrastinate is pinned to 3.11.0
  because 3.12.0 requires Python 3.11+.
- The job tables are transient work state, not records: `soc export` and `bin/import.mjs` do not
  carry them (see *Backup and restore*).

#### Scheduled inbox pass (`scout.mail.inbox`)

With the worker running (`manage.py jobs_worker`, the lines above) Scout reads its own mailbox every
15 minutes: no add-on and no cron line. The task reads the inbox read-only with `scout_mail`
(`web-django/mailflow`), matches each reply to a sent email draft by its Message-ID headers
(`In-Reply-To` / `References` against `drafts.sent_url`, `mid:<Message-ID>`; never by address), files
it as an inbound interaction (the row `soc inbound` writes, `in_reply_to` the draft's out-interaction,
campaign copied) and keeps everything it cannot file (unmatched or ambiguous replies, auto-replies,
bounces) in the `mail_held` table, with the reason. A permanent bounce is also held, and in the same
transaction sets the matching `email` contact point from `active` to `bounced` (the reason `soc bounced`
uses; an `opted_out` or already `bounced` one is left as it is, and an address with no contact point
is not created); a delayed bounce only is held. Unrelated mail is not kept. The cursor lives in `mail_cursors`
(`select * from mail_cursors` shows `last_pass_at`, `last_status`, `last_error`); the pass and the
cursor move in one transaction, so a failed pass is simply read again.

| Setting | Meaning |
| --- | --- |
| `SCOUT_IMAP_HOST`, `SCOUT_IMAP_USER`, `SCOUT_IMAP_PASSWORD` (or `SCOUT_IMAP_TOKEN`, or `SCOUT_IMAP_TOKEN_COMMAND` for an OAuth token that expires: run once per connection), `SCOUT_IMAP_PORT`, `SCOUT_IMAP_SECURITY`, `SCOUT_IMAP_MAILBOX` | the mailbox, as `mail/README.md` describes (environment or the `.env` file the worker reads). Without `SCOUT_IMAP_HOST` the task does nothing (`last_status = 'not_configured'`). |
| `SCOUT_MAIL_START_SINCE` | `YYYY-MM-DD` (UTC): the first day to read. **Required for the first pass**: with no cursor and no start date nothing is fetched (`last_status = 'needs_start'`), so a mailbox is never read from the beginning by accident. Used once; afterwards the cursor decides. |
| `SCOUT_MAIL_INBOX_CRON` | the schedule, a cron expression, default `*/15 * * * *` (read when the worker starts). |

The worker must be running for any of this to happen. Passes never overlap and at most one waits in
the queue, so a stopped worker does not come back to a backlog. A changed `UIDVALIDITY` stops the pass
and is recorded (`last_status = 'uidvalidity_changed'`); it never restarts from UID 0, and neither does
anything else here. The Sent folder is read by its own pass (below). The screen `/queue/mail/` (the *Email* tab) shows the passes, stuck outbox rows, held mail and flagged unrecorded sends, and lets the owner confirm or dismiss the unrecorded sends dismiss held mail, and file a held reply onto a person (the form names the person, used when the field is left blank only if exactly one person has the sender's address as an `email` contact point, and optionally a draft id, whose earliest outgoing email becomes the reply's `in_reply_to` and gives it its campaign; a held auto-reply, bounce, empty reply or message without a Message-ID can only be dismissed, and the filed reply is the same `mail-` row the pass would have written). Not part of this yet: retiring `examples/mail-sync-addon.mjs` (which keeps working, and does not
double-file: both write the same `mail-` ids with `on conflict do nothing`).

#### Scheduled Sent-folder pass (`scout.mail.sent`)

The twin of the inbox pass over the Sent folder: with the worker running, Scout reads what you sent
**by hand** every 15 minutes, so it no longer depends on `examples/mail-sync-addon.mjs`. It reads the
folder read-only (`SCOUT_IMAP_SENT_MAILBOX`, default `Sent`; it must differ from `SCOUT_IMAP_MAILBOX`,
otherwise the pass records `config_error` and reads nothing) with the same IMAP settings and the same
`SCOUT_MAIL_START_SINCE` rule as the inbox pass; its own cursor is the `mail_cursors` row for the Sent
folder, and a changed `UIDVALIDITY` stops it the same way. It files, in one transaction per batch together
with the cursor:

- a message that answers something Scout sent (its `In-Reply-To` / `References` name a sent draft's
  Message-ID) as an **out** interaction, the row `soc outbound` writes (no campaign, no draft, no add-on,
  id `mailout-…` from the Message-ID, so a rerun stores nothing twice);
- any other message you sent that has a Message-ID, a recipient and a Date is **flagged** in
  `unrecorded_sends` for you to confirm or dismiss (`soc unrecorded`), never filed on a guess: a recipient
  on a free-mail domain matches a contact point by the full address, any other by its domain; exactly one
  person becomes the `candidate_person`, several leave it empty, none are not stored;
- a hand-sent reply it cannot file (its person does not exist, its address has no contact point) is kept
  in `mail_held` with `kind = 'sent'` and the reason, never dropped.

Messages Scout sent itself are skipped: the pass knows their Message-IDs from `drafts.sent_url` and from
every `mail_outbox` row, whatever its state, so a `sending` or `failed` row whose message really left is
not flagged as unrecorded. The task returns the counts (`filed`, `held`, `flagged`, `already_known`,
`already_flagged`, `no_contact_point`, `own_sends`, `omitted`). Whether an SMTP relay also files a copy in
Sent depends on the provider; the pass is correct either way.

| Setting | Meaning |
| --- | --- |
| `SCOUT_IMAP_SENT_MAILBOX` | the folder to read, default `Sent`. |
| `SCOUT_MAIL_SENT_CRON` | the schedule, default `*/15 * * * *` (read when the worker starts). |

Passes never overlap and at most one waits in the queue, as for the inbox pass; the two passes share
neither a lock nor a cursor. The screen `/queue/mail/` lists `mail_held` and `unrecorded_sends`: the owner confirms an unrecorded send (it
is filed as an out-interaction with the candidate person, or one named in the form) or dismisses it, dismisses held mail or files a held reply onto a chosen person, and settles a `sending` or `failed` outbox row of the send pass (see
below), and pauses or resumes the send pass (below). Not part of this yet: retiring the add-on.

#### Scheduled send pass (`scout.mail.send`)

With the worker running, Scout can also send the approved `email` drafts itself, every 5 minutes. It is
**off by default**: unless `SCOUT_MAIL_SEND_ENABLED=true` the task reports `disabled`, reads no SMTP
settings and sends nothing. The drafts it sends are the ones `soc approved` hands out for the `email`
network (the same hand-out as `soc mail-batch`: an `approved` draft of an active campaign, inside its
send window, within the daily cap (with its ramp) and the minimum gap, all on the database clock), and
the recipient is the one active `email` contact point of the draft's person. A draft with no person, of
kind `post` or `thread`, or whose person has no address or several, is skipped and counted with its
reason, never guessed at.

| Setting | Meaning |
| --- | --- |
| `SCOUT_MAIL_SEND_ENABLED` | `true` turns the pass on. Anything else (or nothing) is off. |
| `SCOUT_MAIL_FROM`, `SCOUT_MAIL_SUBJECT` | required when on: the sender and the one subject of every message (the interim form of `soc mail-batch --from/--subject`; a draft carries neither). |
| `SCOUT_SMTP_HOST`, `SCOUT_SMTP_USER`, `SCOUT_SMTP_PASSWORD` (or `SCOUT_SMTP_TOKEN`, or `SCOUT_SMTP_TOKEN_COMMAND`: a fresh token per message), `SCOUT_SMTP_PORT`, `SCOUT_SMTP_SECURITY` | the relay, as `mail/README.md` describes. |
| `SCOUT_MAIL_SEND_CRON` | the schedule, default `*/5 * * * *` (read when the worker starts). At most 25 messages go out per pass. |

**Once only.** Before the SMTP call a `mail_outbox` row (`sending`, with the Message-ID) is committed;
after the server accepted the message the send is recorded as `soc mail-sent` records it (the draft
`sent` with `sent_url = mid:<Message-ID>`, the `ledger` row, the out-interaction) and the row becomes
`sent`. A draft that has an outbox row is never offered again, so a crash cannot produce a second letter:
if the pass dies between the SMTP call and the record, the draft stays `approved`, its row stays
`sending`, and every later pass reports it as `stuck` in the task result (`select * from mail_outbox where
state <> 'sent'`). A delivery that ends ambiguously (a broken conversation) is marked `failed` with the
scrubbed error and held for you the same way, and the pass stops. Only a delivery the server refused
outright (every recipient refused, nothing accepted) deletes the row, so that draft is tried again.
Look at the mailbox's Sent folder first, then settle such a row on `/queue/mail/` (the Outbox card): **It
went out** records the send as the pass would have (the draft `sent`, the ledger row, the out-interaction,
the row `sent`, all under the row's own Message-ID); **It did not go out** deletes the row, so the next pass
offers the draft again and sends it under a NEW Message-ID (if the first letter did leave, the recipient
gets two). A `sending` row younger than 30 minutes may still belong to a live pass, so it shows neither
button until it is older (a `failed` row can be settled at once). (`soc mail-sent` and a hand-deleted row
still work.) The task returns `{status, sent, skipped: {reason: n},
failed, stuck}`; its log lines carry counts only, never a body, an address or a secret.

`mail_outbox` is not part of the backup (a restore of a backup taken while a send was in flight can offer
that draft again: check the Sent folder first). The screen `/queue/mail/` lists `sending` and `failed` rows with the two buttons above.

**Pause / Resume.** `SCOUT_MAIL_SEND_ENABLED` stays the install-level master switch (off by default); the *Sending*
card at the top of `/queue/mail/` is a runtime lever on top of it, so the owner can stop native sending without
editing the worker's environment. **Pause sending** (with an optional reason) stores one row in `mail_send_pause`
(no row means not paused; the row is operational state like `mail_outbox`, not part of the backup); **Resume
sending** clears it. Pausing a paused switch or resuming one that is not paused is refused and writes nothing,
and the first reason and time are kept. While paused the pass returns `{status: paused}` and sends nothing; it
reads the switch again before every message, so a pause pressed during a pass stops the sends that remain. A
message the pass already took up (its `mail_outbox` row) is not recalled. The card shows only the stored pause:
it cannot read the worker's `SCOUT_MAIL_SEND_ENABLED`, and says the pass needs it too. Pausing does not stop the
inbox pass or the Sent pass. Not part of this yet: taking the subject from the draft or a template, and the
switch-over from the add-on.

Its tests:

```sh
cd web-django && python -m unittest discover -s tests -t .
```

They pin the environment contract and the fail-fast, that the vendored job-queue schema matches the pinned Procrastinate package and the worker runs a deferred job, the loopback-only `ALLOWED_HOSTS`, that
every model stays unmanaged, that no HTTP client is imported anywhere under `web-django/`, that
`.env` stays git-ignored with no secrets in tracked files, that `drafts` stays view-only in the
admin, that the admin's add forms ask for no machine timestamp while the three operator-supplied
ones stay required, that the admin's own CSS and JS answer 200 with `DEBUG` off while nothing
outside Django's admin asset directory is reachable through that route, and the front door: `/`
goes to the queue, "View site" in the admin goes there too, and the queue's tab row goes to
the right admin pane. The configuration half of all
that needs neither a database nor a configured variable. The half that renders pages — the
queue's transitions, the changelist columns, what an admin add or edit does to the timestamps and
to the leads ordering, where a URL actually lands — needs a real Postgres: those
checks build and drop a scratch database from `schema.sql`, the way the JS tests do, so set
`TEST_DATABASE_URL`. Without one they are skipped and say so, and the rest of the suite still
runs. `npm test` is untouched: `node --test` discovers JS tests only.

## Backup and restore

```sh
node bin/soc.mjs export         # channels, addons, people, posts, contact_points, campaigns, templates, interactions, questions, drafts, ledger, leads -> data/*.jsonl
node bin/import.mjs             # load them all back, campaigns before the templates and drafts naming them (safe to re-run)
```

Each interaction carries its own `campaign_id`: `soc sent` copies its draft's campaign onto the
out row, and a reply (`soc inbound`) inherits its parent's campaign when it links one. A restore keeps which campaign every message
belongs to; a dump written before that column existed restores it from the message's draft, or from
the parent a reply answers, wherever that one names a campaign.

The `network` vocabulary of `people`, `drafts`, `interactions` and `templates` is the `channels`
table, and it rides the same backup: `soc export` writes `channels.jsonl` and the restore brings it
back before the people that point at it, so a channel that exists only in the dump comes back with
it. A channel is a row, not a schema edit — add one with
`soc channel --name mastodon --label Mastodon` (idempotent: a re-run without `--label` changes
nothing, with `--label` it relabels; `soc channels` lists them) or with plain SQL,
`insert into channels (name, label) values ('mastodon', 'Mastodon')`, which is the same row — and
Scout still sends nothing on any channel: a channel is a place a record belongs to, never a promise
that something can send there.

The background-job tables (`procrastinate_*`, see *Background jobs*) are not part of the backup: a
queue is transient work state, so `soc export` skips them and a restore does not bring them back. The
inbox pass's `mail_cursors` and `mail_held` are not either: after a restore the first pass needs
`SCOUT_MAIL_START_SINCE` again, and what had been held is read from the mailbox once more.

`data/` is git-ignored: it contains real contacts and message text, so it does not belong in
this repository. Keep backups somewhere private.

## Importing your own records

`node bin/import.mjs` reads the same JSONL files for two jobs: restoring a full `soc export`
backup, and loading records you wrote yourself. A dump carries every column; your own file may
carry only the keys marked required below, and the rest take the stated defaults. Every file is
optional (a missing one is reported and skipped), and the whole import is one transaction: a bad
record rolls back everything and exits 1.

| File | Required | Optional keys, and what an absent one becomes |
|------|----------|-----------------------------------------------|
| `people.jsonl` | `id`, `name`, `network` | `status` → `watching`; `attributes` → `{}` (a JSON object of string values, see *Templates*); `profile`, `headline`, `followers`, `segment`, `relevance`, `first_seen` → NULL; `location`, `timezone`, `role`, `company` (text), `job_hunting` (boolean), `researched_at` (timestamp) → NULL (*not researched*; a dump's `researched_at` is restored as it was, never filled with now; a value of the wrong JSON type, e.g. `"job_hunting":"maybe"`, is refused by Postgres and rolls the whole import back); `addon` → NULL (an add-on name; must be in `addons.jsonl` or already registered, else the import rolls back naming the line); `created_at` → now (a dump's value is restored as it was); a person this run inserts also gets their network contact point (address = trimmed `profile`, else the `id`; skipped when that address is already another person's on the channel, and when the dump's `contact_points.jsonl` already holds one for it), see *Contact points* |
| `contact_points.jsonl` | `person` (must already be in `people`), `channel` (a channel name from the `channels` table; one it lacks rolls the import back naming the line), `address` | `id` — carry it only for a dump's own row (a dump row whose channel `channels.jsonl` lacks, e.g. an old backup holding `phone`, registers that channel first, so the backup restores whole). `label`, `status_reason` → NULL; `status` → `active` (or `bounced`, `opted_out`); `created_at` → now; `addon` → NULL (an add-on name; must be in `addons.jsonl` or already registered, else the import rolls back naming the line). Keyed by (`channel`, address ignoring case): a re-run inserts nothing, and an address already stored for **another** person rolls the whole import back naming both |
| `campaigns.jsonl` | `name` | `id` — carry it only for a dump's own campaign. Without it the campaign is keyed by its name, and a re-run keeps the one already in the database. `purpose`, `daily_cap`, `min_gap_min`, `ramp_days`, `send_tz`, `send_from_hour`, `send_until_hour`, `send_days` → NULL; `status` → `active`; `created_at` → now |
| `templates.jsonl` | `campaign` (the campaign **name**), `name`, `network`, `kind`, `body` | `id` — carry it only for a dump's own template. `status` → `waiting` (only `draft` or `waiting` without an `id`). `campaign_id` may ride beside `campaign` and must agree with it. `approved_at` → NULL; `created_at` → now |
| `drafts.jsonl` | `network`, `kind`, `body` | `id` — see below. `campaign` — the campaign **name**, resolved to `campaign_id`: the campaigns file is read first, so the name may be one you import in the same run or one already in the database. `status` → `waiting`; `created_at` → now; every other column → NULL |
| `interactions.jsonl` | `network` (a channel name from the `channels` table), `direction` (`in` or `out`), `kind`, `ts` | `id` — carry it only for a dump's own row. `person` (must already be in `people`), `post_url`, `parent_url`, `text`, `note` → NULL. `campaign` — the campaign **name**, resolved to `campaign_id` exactly as for drafts, so the past contact shows under that campaign; absent → NULL |
| `posts.jsonl` | `person` (must already be in `people`), `url`, `kind` (`post`, `comment` or `repost`) | `id` — carry it only for a dump's own post. Without it the post is keyed by its `url`, and a re-run keeps the one already in the database. `text`, `published_at`, `reactions`, `comments`, `parent_url` → NULL (a missing date stays missing, it is never filled with now); `addon` → NULL (an add-on name; must be in `addons.jsonl` or already registered, else the import rolls back naming the line); `collected_at` → now |

Contact points (`soc contact`, `soc contacts`) are storage only as far as sends go: the channel must be a row of the `channels` table (`soc contact --channel emial` is exit 2 listing the table's rows, and a new channel is `soc channel` first (or `insert into channels`), as for drafts and templates), one address belongs to one person, and
nothing reads them to approve or send. `soc migrate` backfills one contact point for every person already stored, and `soc person`, `bin/import.mjs` and the Django admin's People add form file one for each person they add (the importer: each person it actually inserts from `people.jsonl`, filed after the `contact_points.jsonl` leg, so a restore's own contact points are kept as dumped and none is doubled; a person already in the database is left alone, and a restore of a dump from which an operator deliberately removed a person's network contact point re-files it for a newly inserted person), on the person's own network (`people.network`, which is left untouched): the address is the trimmed `profile`, else the person's `id`, `status` is `active`, and a contact point already filed on that channel for the person is kept as filed. So `soc contacts` lists those rows; `soc contact --person B` with an address already backfilled for person A is refused by the duplicate guard (exit 3, naming both), which is the intended identity behaviour; and `soc suppressed` (which reads only `bounced` and `opted_out`) is unchanged. Two people sharing a profile (or differing only in case) get one contact point between them: the second keeps `people.network` and has none, which a later change that drops the column must resolve first. An importer names itself with `soc contact --addon <name>` (a
registered name, else exit 3 with nothing written; a trailing `--addon` is exit 2; a paused add-on is
still accepted); the last add-on to name a contact point re-attributes it, a run with no `--addon` keeps
the stored name, and every row of `soc contacts` ends with an `addon` key (the name, or `null`); `soc contacts --addon <name>` keeps only that add-on's contact points (same refusals as `soc posts --addon`, ANDed with the other filters before `--limit`). The one read is `soc suppressed [--channel <c>]` (default `email`),
for suppression only: it prints the `bounced` and `opted_out` addresses, lowercase, sorted, one per line,
the file `scout_mail send --suppress-file` reads (see `mail/README.md`); `soc approved` and the queue are
unchanged.
The reverse is `soc bounced --file <path|-> [--channel <c>] [--reason <text>]`: it sets the matching `active`
contact points to `bounced` from the file `scout_mail sync --suppress-out` wrote (an `opted_out` one is never
overwritten, an unknown address is reported and not created); it prints `{channel, count, updated, already, opted_out, unknown}`. Collecting addresses stays outside Scout.

**Merging a person filed twice** (`soc merge-person --from <id> --into <id>`, next to `soc contact`): one human reached on LinkedIn and by email is one person row with two contact points and one history, and a human who already exists twice is put back together with this command. In one transaction every contact point, draft (`target_person`), interaction, question (`asker`), post and the lead of `--from` move to `--into`, `--from`'s `attributes` are laid under `--into`'s (an `--into` key wins a collision), and `--from`'s row is deleted; `--into`'s name, profile, status, research columns and add-on are kept, and `--from`'s other column values are dropped with its row. `--from`'s network contact point is filed on `--into` first (the `soc person` address rule) unless that address is already held. If both people have a lead the merge is exit 3 naming both leads and their stages and nothing is written (which funnel position wins is your call: remove or change one and re-run); a missing flag or `--from` equal to `--into` is exit 2, an unknown person is exit 3, and a re-run is exit 3 `no such person <from>` (not idempotent). It prints `{from, into, moved: {contact_points, drafts, interactions, questions, posts, leads}, attributes_merged}`. Console only: it is not part of the add-on contract (`contract_version` is untouched) and nothing is sent. Interaction ids already minted keep their value; because they are content hashes that include the person, a re-sent identical report naming the old id is refused as an unknown person rather than deduped.

**Finding people who may be the same human** (`soc same-person [--include-same-network] [--limit <n>]`, the finder for `soc merge-person`): read-only, one JSON array of groups `{name, count, people: [...]}`, each a set of two or more `people` rows whose normalised name (`lower(regexp_replace(btrim(name), '\s+', ' ', 'g'))`: case and runs of whitespace ignored, nothing fuzzier) is equal. A match is a CANDIDATE only: common names collide between different humans, so nothing is merged; read the rows, then run `soc merge-person --from <id> --into <id>`. By default a group is kept only when its rows have at least two distinct `people.network` values; `--include-same-network` keeps a human filed twice on one channel too. A person row carries `id`, `name`, `network`, `channels`, `status`, `profile`, `company`, `role`, `lead_stage` (null with no lead), `interactions` and `drafts` (counts), so you can pick `--into` and see the one-lead-per-person collision (two rows holding a lead, which makes `merge-person` exit 3) before merging. Groups are ordered by count descending then name, people by `id`; `--limit` is the number of groups (default 50, 1 to 500, exit 2 otherwise) and an unknown flag is exit 2. Console only: not part of the add-on contract (`contract_version` is untouched).

A draft you write yourself has no `id`: it is inserted as a new row unless a draft with the same
`network`, `kind`, `target_person`, `body` and `campaign_id` already exists (NULL matches NULL), in
which case it is skipped and the count is reported — re-running the same file inserts nothing. Such
a draft may only be `draft` or `waiting`: the import is a bulk path and never creates an `approved`
or `sent` draft, because approval is one click on one draft in the queue (`soc approved` hands out
only what a person approved). A draft that carries an `id` is a restore and keeps its status and its
timestamps exactly as written.

An unknown `campaign` name, or a `campaign` and a `campaign_id` that disagree (on a draft or an
interaction), rolls the whole
import back with a message naming the line and the name — never a silently empty `campaign_id`.

A template you write yourself has no `id` either, and names its campaign by `campaign` the same
way (the campaigns file is read first). It is checked before it is written: `network` and `kind`
must be the vocabularies `soc template` takes, the `body` must have well-formed `{{field}}`
placeholders, and `status` may only be `draft` or `waiting` — `approved` rolls the whole import back,
naming the line, because the bulk path never manufactures an approval. It is inserted by
(campaign, name) and **never overwrites**: re-running the same file inserts nothing, and a template
you have since revised in the database is kept (unlike `soc template`, which updates it); the count
of skipped templates is reported. A template that carries an `id` is a restore, exactly as before.

An interaction you write yourself — past contact history — has no `id` either: the id is derived
from the row's content, `<net2>-<in|out>-<ts digits>-<digest>`. `ts` is kept as written, so an
approximate stamp (`~2026-03`) is fine. It is checked before it is written (`network`, `direction`,
the required keys, and that a `person` exists), so a bad row rolls the whole import back naming the
`interactions.jsonl` line. `draft_id`, `in_reply_to`, `addon` and `stats` are refused on such a row,
and so is a `campaign` name that is not in `campaigns.jsonl` or the database (or one that disagrees
with a `campaign_id` beside it).
An `in` row gets exactly the id `soc inbound` would give the same reply, so a later report of it is a
no-op and not a duplicate. Re-running the same file inserts nothing and the skipped count is reported;
a row that carries an `id` is a restore, exactly as before.

```jsonl
# people.jsonl
{"id":"ann","name":"Ann","network":"x"}
# campaigns.jsonl
{"name":"Alpha","purpose":"find design partners"}
# templates.jsonl
{"campaign":"Alpha","name":"intro","network":"linkedin","kind":"connect","body":"Hi {{first_name}}, saw your post on {{topic}}."}
# drafts.jsonl
{"network":"linkedin","kind":"comment","target_person":"ann","body":"Hello Ann — …","campaign":"Alpha"}
# interactions.jsonl
{"network":"linkedin","direction":"out","kind":"comment","ts":"2026-03-02 09:30","person":"ann","text":"Nice post, Ann.","campaign":"Alpha"}
```

`node bin/import.mjs` prints `imported:` with the row counts per table, then the number of skipped
duplicate drafts, templates, interactions and posts when there were any.

## Templates

A message written once for a campaign and meant for many targets can be **stored** as a
template: one `templates` row per (campaign, name) with a network, a kind (the same vocabularies
as a draft), a `body` and a status of `draft`, `waiting` or `approved`.

```sh
node bin/soc.mjs template --campaign Alpha --name intro --network linkedin --kind connect \
  --body "Hi {{first_name}}, saw your post on {{topic}}."      # or --body-file f.txt; --status draft|waiting
node bin/soc.mjs templates [--campaign Alpha]                   # the list, the body shortened
```

`--campaign` takes the campaign's id or its name, and an unknown one is refused (exit 3). Running
`soc template` again with the same campaign and name revises that template. A template is created
and revised as `draft` or `waiting` only (any other `--status` is refused, exit 3), and revising
one that is `approved` puts it back to `waiting` and clears `approved_at`, as `soc revise` does for
a draft. A placeholder is `{{field}}` with `field` matching `[a-z][a-z0-9_]*`; a body with an
unbalanced or malformed `{{…}}` is refused (exit 2) naming the token. The `templates` rows are
exported and restored with everything else, and the Django admin lists them view-only.

**A template's text is approved once, by a person, on `/queue/templates/` (or on the Node screen's
*templates* tab, which runs the same two guarded updates).** The page (staff-only,
in the Django app: *Templates* in the queue's nav) lists the `waiting` and `approved` templates
with the whole body, `{{field}}` placeholders visible, and one button per card: *Approve*
(`waiting` → `approved`, stamping `approved_at` in the database) or *Withdraw approval* (back to
`waiting`, clearing the stamp). Each is a single guarded `UPDATE` of that one row; a refusal (a
`draft` or already-approved template, an unknown id) changes nothing and says so. This approves the
**text** only: it creates no draft and sends nothing, and approving a draft is still one `drafts`
row at a time in the queue. `soc template` revising an approved template returns it to `waiting`,
so the approval always names the stored text. There is no `soc` command that approves a template.
Nothing creates a draft from a template yet. There is also a
**read-only preview**, which writes nothing:

```sh
node bin/soc.mjs template render --campaign Alpha --name intro --person ann [--person bob ...]   # or --all
```

It prints a JSON array, one `{person, complete, text, missing}` per person: every `{{field}}` is
filled from that person's `people.attributes` in a single pass (a value that itself contains
`{{x}}` is inserted literally), `missing` lists the placeholders the person has no attribute for,
and `text` is the filled body only when `complete` is true (`null` otherwise, never a partly filled
text). An unknown person id is `{complete: false, text: null, missing: null, error: "no such
person"}`. `--all` is every person, ordered by id. Exit 0 when every entry is complete, 3 when any
is incomplete or unknown (and for an unknown campaign or template); missing `--name`, or neither
`--person` nor `--all`, is exit 2.

Templates can be loaded from a file too: see *Importing your own records* (`templates.jsonl`).

**Per-target values** — the `Hi {{first_name}}` a template leaves open — live in `people.attributes`,
a JSON object of string values on each person (`{}` when there are none). Keys follow the
placeholder syntax `[a-z][a-z0-9_]*`. The only reader is the read-only
`soc template render` preview above; no draft is created from them, so "one text, one approval" for
what is sent is unchanged.

```sh
node bin/soc.mjs person --id ann --name Ann --network linkedin --attr first_name=Ann --attr topic=approvals
node bin/soc.mjs person --id ann --name Ann --network linkedin --attrs '{"company":"Acme"}'   # a JSON object of strings
node bin/soc.mjs person --id ann --name Ann --network linkedin --unset topic                  # remove a key
```

Supplied attributes **merge** over the stored ones (an earlier key survives a later call that does
not name it); `--attr topic=` stores an empty string, and `--unset topic` is how a key is cleared. A
bad key, a non-string value, malformed `--attrs` or a key both set and unset is refused (exit 2)
naming the token, before anything is written. Giving attributes without `--status` leaves an existing
person's status alone; a bare `soc person` still resets it to `watching`, as before. They are exported
and restored with everything else (an old dump, or a record you wrote yourself without the key,
restores as `{}`), and the Django admin shows them on a person's page as a JSON box.

## Posts

What a person has published, one row per post, comment or repost (`posts`). **Storage only:**
nothing reads it to render, approve or send anything, and collecting posts stays in the private
add-on — this is just where they land and how you read them back.

```sh
node bin/soc.mjs post --person ann --url https://example.com/p/1 --kind post \
  --text "…" --published-at 2026-12-01T09:30:00Z --reactions 12 --comments 3   # or --text-file f.txt, --parent-url u
node bin/soc.mjs posts [--person ann] [--kind comment] [--since 2026-12-01] [--limit 50]
```

An importer or enricher names itself with `soc post --addon <name>` (a registered name, else exit 3; a paused
add-on is still accepted); `soc posts --addon <name>` lists only its posts, and every post row says which add-on
filed it in its last key, `addon` (the registered name, or `null` when unattributed). See `docs/add-ons.md`, "Importers and
enrichers".

`soc post` is keyed by `--url`: running it again refreshes `text`, the two counts, `published_at` and
`parent_url`, each only when you give it, and prints `inserted: false`. It never changes a post's
person or kind — the same url under another person or kind is refused (exit 3), as is an unknown
`--person`. A missing flag, a `--kind` other than `post`, `comment` or `repost`, a count that is not a
non-negative whole number or an unparseable `--published-at` (ISO 8601; no zone means UTC) is a usage
refusal (exit 2). `published_at` stays empty when you do not know it — it is never filled with now.
`soc posts` is read-only and prints eleven keys per post (`id`, `person`, `url`, `kind`, `text`, `published_at`,
`reactions`, `comments`, `parent_url`, `collected_at`, `addon`), newest `published_at` first, undated posts last; `--since` is an
inclusive lower bound and leaves out undated posts; `--limit` defaults to 50 (at most 500). A post's
`url` is the join key to `interactions.post_url` (plain text, no foreign key). The posts are in
`soc export` and `bin/import.mjs` restores them; neither command is part of the add-on contract.

## Addressing a draft

`soc address <draft-id> --person <person-id>` sets `drafts.target_person` on an existing draft, which until now was
written only when `soc add --person` created the row. `soc queue --unaddressed` lists the drafts that have none (ANDed
with `--status`; the row shape is unchanged) and `soc funnel` counts the waiting and approved ones as
`unaddressed_open_drafts`. It is a single UPDATE and prints `{id, status, target_person, previous}` (`previous` is the
old addressee, `null` for a draft that had none). A missing draft id or `--person` is exit 2; an unknown draft or
person is exit 3 and nothing is written. Only a draft in `draft`, `waiting` or `approved` can be addressed: a `sent` or
`skipped` draft is history (the interaction `soc sent` wrote already names the person) and is exit 3. Naming the person
the draft already has is exit 0 with `already: true` and no write. **An `approved` draft whose addressee changes goes
back to `waiting` with `approved_at` cleared**, as `soc revise` does for a changed text: the approver approved the card
without this recipient, so they approve it again knowing who it is for. It is a console command, not part of the add-on
contract (`contract_version` is unchanged), and it sends nothing.

## Person research

What we learned about a person, one optional column each on `people`: `location`, `timezone`, `role`,
`company`, `job_hunting` and `researched_at`. **Storage only:** nothing reads them to render, approve or
send anything, and collecting them stays in the private add-on. NULL means *not researched / not
observed* — `job_hunting` NULL (never looked) and `false` (looked, not job hunting) are different facts.
`researched_at` is when *we* last researched the person, not when they published anything (that is
`posts.published_at`; activity freshness stays derived from posts).

Research is written by `soc person` and only read in the Django admin (shown read-only, with `researched` and `job hunting` filters; saving the person form never rewrites it). The People and Contact points lists also end with an add-on column (who filed the row, empty when none was named) and an add-on filter; the person's add-on is read-only too and the form never rewrites it. The People search box also finds a person by the address or label of any of their contact points (case-insensitive, any status), so an email held only as a contact point is not a dead end. The People list's read-only *reached on* column, beside *network*, prints every channel the person is reached on (their network plus their contact points' channels, sorted, distinct, any status), the same union the *reached on* filter matches. A *contact point* filter (*own network has none*) lists the people with no contact point on their own network, a contact point of any status counting as present: the Django twin of `soc people --no-contact-point`. A *same name* filter (*on another network* / *on any network*) lists the people another person row shares a normalised name with (case and runs of whitespace ignored), the Django twin of `soc same-person` and `--include-same-network`; a match is a candidate only (names collide), nothing is merged, and merging stays `soc merge-person`.

```sh
node bin/soc.mjs person --id ann --name Ann --network linkedin \
  --location "Berlin, DE" --timezone Europe/Berlin --role CTO --company Acme --job-hunting false
node bin/soc.mjs person --id ann --name Ann --network linkedin --researched-at 2026-12-01T09:30:00Z   # looked, found nothing
node bin/soc.mjs people [--network linkedin] [--status watching] [--unresearched | --researched-before 2026-12-01] [--published-since 2026-12-01] [--no-contact-point] [--limit 50]
```

On an existing person each flag you give refreshes only its own column; there is no flag that clears
one. Giving any of the six without `--status` leaves an existing person's status alone (a bare
`soc person` still resets it to `watching`; a new person is created `watching`). If you give any of the
five value flags and no `--researched-at`, `researched_at` is set to now; `--researched-at` alone stamps
just that column. `--timezone` must be an IANA name such as `Europe/Berlin` (stored as typed; a numeric
offset such as `+03:00` is refused). An empty value, a flag with no value, an unknown timezone, a
`--job-hunting` other than `true` or `false` or an unparseable `--researched-at` (ISO 8601; no zone means
UTC) is a usage refusal (exit 2) before anything is written.

An importer or enricher names itself with `soc person --addon <name>` (a registered name, else exit 3 with
nothing written; a trailing `--addon` is exit 2; a paused add-on is still accepted). The last add-on to name
a person re-attributes them, and a run with no `--addon` keeps the stored name. See `docs/add-ons.md`,
"Importers and enrichers".

`soc people` is read-only and prints a JSON array (`id`, `name`, `network`, `channels` (every channel the person is reached on: `network` plus their contact points' channels, sorted, distinct, any contact point status, never `null`), `status`, `segment`, the six
columns, `last_published_at`, then `addon`: the add-on that attributed the person, or `null`), least recently researched first: never-researched people come first,
then by `researched_at` ascending. `--unresearched` keeps only the never-researched; `--researched-before` is an exclusive upper
bound on `researched_at` and therefore leaves them out; giving both is exit 2. `last_published_at` is the
newest `published_at` over all of the person's stored posts, comments and reposts included (as `soc dossier`
defines it), and `null` when the person has no dated post. `--published-since <ISO 8601>` keeps only people
whose `last_published_at` is at or after the bound (inclusive, like `soc posts --since`; people with no dated
post never match) and combines by AND with the other filters, `--limit` applying after it; a missing or
unparseable value is exit 2. It is a storage readout only: nothing reads it to approve or send, and it is not
part of the add-on contract. `--addon <name>` keeps only the people that add-on attributed (as `soc posts --addon`: a trailing flag is exit 2, an unregistered name exit 3, a paused add-on is accepted; ANDed with the other filters, `--limit` applying after it; unattributed people never match). `--network <n>` keeps the people filed on that network (`people.network`) or holding a contact point on that channel, whatever its status; the `network` key still prints `people.network` and `channels` lists every channel the person is reached on, so a row shows why it matched. `--no-contact-point` keeps only the people whose own network has no contact point (a contact point of any status counts as present): the people the contact-point backfill could not file for because two people share a profile and the later one collided on the unique address. It is the read that must print `[]` before `people.network` can be dropped; it ANDs with the other filters, `--limit` applying after it, and adds no key to the row. To see who holds the address a listed person collides with, run `soc contacts --channel <network> --address <profile>`; `soc merge-person` resolves a collision. `--limit` defaults to 50 (at most 500). The columns are in `soc export` and `bin/import.mjs` restores them; neither command is part
of the add-on contract.

`soc progress [--campaign <id|name>]` is read-only and prints a JSON array, one row per campaign in id order (`id`, `name`, `status`, `drafts`, `waiting`, `approved`, `sent`, `skipped`, `sent_24h`, `last_sent_at`, `contacted`, `replied`, `needs_reply`): the lifetime figures of the Django admin's Campaigns pane, copied from its definitions; an unknown campaign is exit 3, any other flag exit 2. Storage readout only; not part of the add-on contract.

`soc needs-reply [--campaign <id|name>] [--network <n>] [--limit <n>]` is read-only and prints a JSON array,
one row per person who needs a reply (`id`, `name`, `network`, `channels` (as in `soc people`), `status`, then `last_in_ts`, `last_in_id`,
`campaign_id` and `text` of their latest message), oldest waiting first. A person needs a reply when their
latest interaction is inbound and no `waiting` or `approved` draft is addressed to them (a `draft`-status row
does not count). It is the same list as the Django admin's "needs a reply" filter on People, and
`--campaign` keeps only people contacted in that campaign, the figure the Campaigns pane's "needs a reply"
column counts. `--network <n>` keeps a person filed on that network (`people.network`) or holding a contact point
on that channel, whatever its status (as `soc people --network`); the `network` key still prints `people.network` and `channels` lists every channel the person is reached on.
"Latest" is a text sort on `ts`, so an approximate `~` stamp sorts last. `--limit` defaults to
50 (at most 500; exit 2 otherwise), an unknown campaign is exit 3. Storage readout only; not part of the
add-on contract.

A person answered BY HAND leaves this list once the answer is filed with `soc outbound` (below): an `out`
interaction dated after their inbound message makes the latest interaction outbound. Nothing else records
a hand answer, so without it the person stays listed forever.

`soc outbound --network <channel> (--person <id> | --address <a>) --text "..." [--kind <k>] [--ts "YYYY-MM-DD HH:MM"] [--url <u>] [--note <n>] [--campaign <id|name>] [--id <key>]`
files a message you wrote and sent yourself (a channel with no sender is ordinary): an `out` interaction
with no draft. It prints `{id, inserted}`, and the same report twice is one row (`inserted: false`; `--id`
is your own idempotency key). The person is named as in `soc inbound`: `--person` must exist (exit 3) or
`--address` is resolved through their contact points (exit 3 for none, nothing written); giving both, or
neither, is exit 2. `--network` must be a row of `channels` (exit 2), `--kind` is a draft kind (default
`dm`), `--ts` must be a real minute stamp (`T` accepted; default the current UTC minute; an approximate `~`
stamp is exit 2, because `soc funnel` never counts one: approximate history stays on the importer) and
`--campaign` is resolved as elsewhere (unknown is exit 3). It only records the message: no lead stage
changes and no draft, ledger row or add-on attribution is written. It is a console command, not part of the
add-on contract (`contract_version` is unchanged). It is what makes a hand-sent message count as written-to
in `soc funnel` and `soc leads --untouched`.

`soc outbound --file <path|->` files a JSONL batch of them in one transaction: each line is the flag names without
dashes (`network` and `text`, exactly one of `person` or `address`, and optionally `ts`, `kind`, `url`, `note`, `id`;
no campaign, no draft and no add-on). The whole file is validated before the first statement and written in one
transaction (`on conflict (id) do nothing`, so a re-run answers `inserted: 0`); it answers `{count, inserted,
results}`. A malformed line (bad JSON, an unknown key, a bad `kind`, an approximate `ts`, both or neither of
`person`/`address`) is exit 2; a `network` that is not a channel, a person that does not exist and an `address` with no
contact point are exit 3; either way the line is named on stderr and NOTHING is stored. It cannot be combined with the
per-message flags (exit 2). It is the door for the file `scout_mail sent-sync --hand-out` writes (`mail/README.md`,
"Sent-folder pass"), which reads the owner's Sent folder, so a message answered in a mail client reaches the base
without being typed again. Still a console command: not part of the add-on contract, `contract_version` is unchanged.

`soc unrecorded` is the flag list for the hand-sent messages that file cannot place: `scout_mail sent-sync
--unrecorded-out` writes one JSONL line per Sent message no thread header matches, `soc unrecorded --file <path|->`
stores each in `unrecorded_sends` (status `flagged`) when its recipients match email contact points (a free-mail domain
by the full address, any other domain by the domain; one person is the `candidate_person`, several persons are flagged
with none, no contact point is not stored and counted), and nothing is filed on a guess: `soc unrecorded` lists the
flagged ones, `soc unrecorded confirm <id> [--person <id>]` files ONE out interaction (the same `mailout-` id) and
`soc unrecorded dismiss <id>` retires it. A replay never re-flags a dismissed or filed item. Console only,
`contract_version` is unchanged (`mail/README.md`, "Unrecorded sends"). `examples/mail-sync-addon.mjs` runs the flagging
unattended with `MAIL_UNRECORDED_OUT` (only with its Sent-folder pair) and prints how many await you; confirming and
dismissing stay yours.

`soc waiting-on-them [--campaign <id|name>] [--network <n>] [--quiet-days <n>] [--limit <n>]` is the other half of
that worklist: read-only, a JSON array with one row per person WE wrote to who went quiet (`id`, `name`,
`network`, `channels` (as in `soc people`; a bounced address is still listed there), `status`, then `last_out_ts`, `last_out_id` and `campaign_id` of our latest message, `last_sent_at`
and `days_quiet`), longest quiet first. A person is listed when their latest interaction is outbound, no
`waiting` or `approved` draft is addressed to them (a `draft`-status row does not hide them) and none of their
contact points is `bounced` or `opted_out`. That last rule is deliberately wider than the Django admin's
«waiting on them» filter on People, which has no age, does not hide people with a follow-up already queued and
ignores contact points; the admin filter is unchanged, and chasing an opt-out is never invited. `last_sent_at` is
the newest `sent_at` over the person's `sent` drafts of any campaign (printed as `soc progress` prints it) and
`days_quiet` the whole days since it, counted on the database clock; both are `null` for a person whose
outbound message came from `soc import` with no sent draft. The age is never taken from `interactions.ts`, which
is free text. `--quiet-days <n>` (a whole number from 1 to 3650, else exit 2) keeps only people whose
`last_sent_at` is at least `n` days old, so a person with no sent draft (unknown age) is excluded with it and is
listed after every dated row without it. `--campaign` and `--network` behave as in `soc needs-reply` (`--network`
matches a person filed on that network or holding a contact point on that channel, whatever its status; the
`bounced`/`opted_out` exclusion above still applies; an unknown campaign is exit 3), `--limit` defaults to 50 (at most 500; exit 2 otherwise) and trims after the order
`last_sent_at`, `last_out_ts`, `last_out_id`. A person with a later inbound message is not listed (that is
`needs-reply`'s). "Latest" is a text sort on `ts`, so an approximate `~` stamp sorts last and can mask a real
later reply. Storage readout only; not part of the add-on contract. The People changelist's *follow-up due* filter and `last sent` column (`PeopleAdmin`) read this same definition, so the admin and this command list the same people at the same age.

## Person dossier

```sh
node bin/soc.mjs dossier <person-id> [--posts 10]
```

Everything stored about one person in one call, so it need not be read back from four places. **Storage
readout only:** nothing reads it to approve or send anything, it writes nothing, and it is not part of the
add-on contract (`contract_version` is unchanged, `soc contract` does not list it). It prints one JSON
object:

- `person`: the whole `people` row (`id`, `name`, `network`, `profile`, `headline`, `followers`, `segment`,
  `relevance`, `first_seen`, `status`, `attributes`, `location`, `timezone`, `role`, `company`,
  `job_hunting`, `researched_at`, then `addon`: the add-on that attributed the person, or `null`). A NULL stays `null`; nothing is derived or defaulted.
- `posts`: `count` (every stored post of the person), `last_published_at` (the latest `published_at` over
  every kind, comments and reposts included; `null` when no post is dated), `last_collected_at`, and
  `recent`: the newest `--posts` posts (default 10, 1 to 100, otherwise exit 2) in the `soc posts` order,
  undated last. Each has the `soc posts` keys (without `person`, so ending in `addon`: the add-on's registered name
  or `null`) plus `touches`, which stays last.
- `touches`: our `interactions` rows (both directions) whose `post_url` **equals the post's `url` exactly**,
  as `{id, ts, direction, kind, draft_id}`, ordered by `ts` then `id`. Matching is plain string equality: a
  trailing slash or a tracking parameter makes a post and an interaction *not* match, and no normalization
  is added. `ts` is text and sometimes approximate (`~`), so it is never cast: it is ordered (and the
  maximum taken) as text in the byte-wise `C` collation.
- `interactions`: `out_count`, `in_count` and `last_out_ts` over the interactions whose `person` is the id;
  `last_out_ts` is the maximum by text.
- `drafts`: every **unsent** draft addressed to the person (`drafts.target_person` is the id)
  whose status is `draft`, `waiting` or `approved`; `sent` and `skipped` are left out. It shows what is
  already waiting for them before a second touch is queued. This is deliberately wider than `soc needs_reply`,
  which reads only `waiting` and `approved` and is unchanged. Each row has exactly `id`, `network`, `kind`,
  `status`, `campaign_id`, `target_url`, `target_note`, `body`, `question`, `created_at`, `approved_at`,
  `fail_reason`, `failed_at`, ordered by `created_at` then `id`; a NULL stays `null`, and `id` / `campaign_id`
  are strings (they are bigserials). A draft that `soc failed` sent back keeps status `waiting` with
  `approved_at` null and `fail_reason` / `failed_at` set. No drafts means `[]`, never `null`.
- `contacts`: the person's contact points (`contact_points.person` is the id), so one human reached on two
  channels reads as one person with their addresses and statuses. Each row has exactly `id` (a number, as
  `soc contacts` prints it), `channel`, `address`, `label`, `status`, `status_reason`, `created_at`, `addon`
  (the `soc contacts` row without `person`), ordered by `channel` then `id`. Every status is shown: a
  `bounced` or `opted_out` contact point is not hidden. A NULL stays `null`. No contact points means `[]`,
  never `null`.
- `lead`: the last key. The person's `leads` row, so one call also answers "what stage, since when": `id`
  (a string, a bigserial), `stage`, `stage_at`, `days_in_stage`, `deferred_until`, `days_until_due`, `source_url`, `pain`, `next_step`,
  `created_at`, `updated_at`; a NULL stays `null`. `stage` is one of `candidate`, `commented`, `invited`,
  `connected`, `talking`, `client`, `dead`, `deferred` (the database CHECK). `deferred_until` is the return date
  as plain `YYYY-MM-DD` text and `days_until_due` is that date minus the database's current date (negative =
  overdue); both are `null` unless the lead is deferred with a return date. `soc due-back` is the windowed read;
  these two only show the date beside the stage. `stage_at` is since when the lead has been at
  this stage: it moves only when the stage changes, never on a same-stage save. `days_in_stage` is whole days
  since `stage_at`, counted on the database clock (the same figure `soc leads` prints). A person with no
  lead row gets `lead: null` (the key is never omitted and never `{}`). Sent counts and waiting drafts are not
  repeated here: `soc leads` and `drafts` own those. The key order of the object (`person`, `posts`,
  `interactions`, `drafts`, `contacts`, `lead`) is part of this contract.

An unknown person id is exit 3 (`no such person ...` on stderr, nothing on stdout). A missing id, a second
positional or a bad `--posts` is exit 2 before any query.

## Person messages

```sh
node bin/soc.mjs messages <person-id> [--campaign <id|name>] [--limit 50]
```

The rows behind `soc dossier`'s `interactions` counts: one JSON array of the person's `interactions` rows
(`interactions.person` is the id), **both directions, oldest first**. Each row has exactly these keys in this
order: `id`, `ts`, `direction`, `network`, `kind`, `campaign_id`, `in_reply_to`, `draft_id`, `post_url`, `addon`,
`text`, `note`. A NULL stays `null`; `campaign_id` and `draft_id` are strings (bigserials). `in_reply_to` is the
id of the message a reply is threaded to, so this is where a reply's thread link can be read. The order is
`ts` then `id` as text in the byte-wise `C` collation, never cast: an approximate `~` stamp sorts last.
`--limit` defaults to 50 (1 to 500, otherwise exit 2) and keeps the **newest** n messages, printed oldest first.
`--campaign` (id or name; an unknown campaign is exit 3) keeps only messages whose own `campaign_id` is that
campaign, so a message naming no campaign is excluded when it is given. An unknown person is exit 3 (`no such
person ...` on stderr, nothing on stdout); a person with no messages is `[]`; a missing or extra id, an unknown
flag or a bad `--limit` is exit 2. It runs in one read-only snapshot and writes nothing. Storage readout only;
not part of the add-on contract (`soc contract` does not list it, `contract_version` is unchanged).

## Lead funnel

`people` holds contacts; `leads` holds one row per person (`leads.person` is unique) with a
stage, in order: `candidate` → `commented` (we commented, waiting for their move) → `invited`
(connection request sent, not accepted yet) → `connected` (connection accepted) → `talking`
(they wrote first) → `client` | `dead` — or parked as `deferred` when the answer is a date
("come back in March"): filed `dead` such a lead would be lost, left where it was it would rot.

`leads.deferred_until` holds the day a deferred lead gave for coming back, set with
`lead.mjs stage --until`. The database clears it: the trigger on `leads` nulls it whenever the
stage moves off `deferred` — a `stage` command, an `add` re-add, a Django admin save — so a
due-back date never outlives its stage, and `deferred_until` can never be stored on a lead in
another stage (the `leads_deferred_until_check`). The Django Leads pane shows the date (read-only) in a
"due back" column, with a due-back filter, as `soc due-back` lists it; the web screen's Leads tab
shows a "Due back" line on the lead card (the date and "in N d", "today" or "N d overdue", counted by the database). When the person is reachable on more than one channel (their network plus every contact point, in any status), the card also shows a "Reached on" line naming them. The Django Leads changelist has the same read-only "reached on" column (the person's network plus every contact point's channel, distinct and sorted), matching the Node "Reached on" line; a *reached on* filter beside it keeps the leads whose person is filed on a channel or holds a contact point on it (any status, one row per lead), the Django twin of `soc leads --network` and `soc due-back --network`. The Node Leads tab has the same "reached on" select over the served channels (with an "N of M" count), the Node twin of `soc leads --network` and the Django Leads filter, with the same rule: a lead is kept when it is filed on that channel or holds a contact point on it, in any status. Beside it a "due back" select (*all leads* / *due today or overdue* / *due in the next 30 days* / *later* / *deferred, no date*) is the Node twin of the Django `DueBackFilter` and `soc due-back`: it reads the served `days_until_due` (database clock; the browser computes no dates), buckets `<= 0`, `1` to `30` and `> 30` days, and *deferred, no date* is a deferred lead with no date; it ANDs with the "reached on" select, the "N of M" count follows both, and nothing is written.

`leads.stage_at` says since when the lead has been at its current stage; `lead.mjs list` shows it, and so do `soc leads`, the `lead` key of `soc dossier`, the
in-stage column of the Django Leads pane and the web screen's Leads tab.
`lead.mjs list` also prints a `channels` key beside `network`: the person's network plus every contact point's channel (any status), distinct and sorted, as `soc leads` prints it; `network` still prints `people.network` alone.
The database sets it (a trigger on `leads`): it moves when the stage changes and at no other time,
so re-running `add` with the same stage, saving a lead in the Django admin, or editing `pain` /
`next_step` leaves it alone, and no writer can set it by hand. For leads that existed before the
column, it starts as their `updated_at` (an upper bound, not a measurement). It is a single date, not
a history: it keeps no earlier stages, so the date a connection request was sent is lost once the
lead is `connected`. Remembering every stage change would need a history table, which does not exist yet.

```sh
node bin/lead.mjs list                                      # leads by funnel stage (with `channels`: network + contact points)
node bin/lead.mjs add --person <people-id> [--stage --url --pain --next]
node bin/lead.mjs stage <id> --stage <stage>                # move a lead to another stage
node bin/lead.mjs stage <id> --stage deferred --until 2027-03-01   # park until the day they gave
```

`add` is an upsert: calling it again updates the lead; without `--stage` the stage returns to
`candidate` — which also clears `deferred_until`, like any stage change — and `--pain` / `--next`
overwrite only when given. `--until` belongs to `--stage deferred` only and must be a real
calendar date (`2027-02-30` is refused, not rolled into March).

`soc leads [--stage <s>] [--stage-before <ISO 8601>] [--untouched] [--network <n>] [--limit <n>]` is read-only and prints a JSON
array, one row per lead, oldest stage first (`stage_at`, then `id`): `id` (the lead id, a string), `person`, `name`,
`network`, `channels` (every channel the person is reached on: `network` plus their contact points' channels, sorted, distinct, a bounced address included), `stage`, `stage_at`, `days_in_stage` (whole days on the database clock), `deferred_until` (the return date as `YYYY-MM-DD`
text; `null` unless the lead is deferred with a date), `days_until_due` (that date minus the database's current
date, negative = overdue; `null` with no date; `soc due-back` is the windowed read, these two only show the date
beside the stage), `open_drafts` (drafts addressed
to the person with status `draft`, `waiting` or `approved`, the set `soc dossier` shows under `drafts`),
`sent_since_stage` (their `sent` drafts with `sent_at >= stage_at`), `hand_sent_since_stage` (their `out` interactions with no draft and a minute-precision `ts` at or after `stage_at`), `last_sent_at` (the newest `sent_at` of their
sent drafts, any time; `null` with none) and `suppressed` (a contact point of the person is `bounced` or
`opted_out`). `--stage` takes one of the seven stages (else exit 2), `--stage-before` is an exclusive upper bound on
`stage_at` (missing or unparseable is exit 2), `--limit` defaults to 50 (at most 500; exit 2 otherwise) and trims
after the order; the filters are ANDed. `--network <n>` keeps a person filed on that network (`people.network`) or holding a contact point on that channel, whatever its status (as `soc needs-reply --network`); the `network` key still prints `people.network` and `channels` lists every channel the person is reached on, an unused channel prints `[]`, and a trailing `--network` is exit 2. `--untouched` keeps only leads with no open draft, nothing sent since
`stage_at` (sent draft or hand-sent interaction) and no suppressed contact point, so `soc leads --stage connected --untouched` is "accepted and not
written to"; a lead with a bounced or opted-out contact point is listed without it (`suppressed: true`) so that
an opt-out is never offered for a first message. A draft sent before the lead reached its current stage (a connection request, for a `connected`
lead) is not a touch of this stage. **Limit:** "written to" is `drafts.sent_at` plus `hand_sent_since_stage`. **Hand-sent messages:** a message sent by hand is seen ONLY if it was recorded as an `out` interaction with no draft (written by `soc outbound`, in a batch by `soc outbound --file` from `scout_mail sent-sync`, or by import); a hand-sent message that was never recorded is invisible to any database read. Only a real stamp counts (`YYYY-MM-DD`, a space or `T`, `HH:MM`): an approximate `~` stamp is never counted. `ts` is read as the UTC stamp the console itself writes, minute precision and inclusive, so an operator who imports local-time stamps shifts the boundary. Storage readout only; not part of the add-on contract.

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

`soc due-back [--from YYYY-MM-DD] [--until YYYY-MM-DD] [--network <n>] [--limit <n>]` is read-only and answers "who is due back in
this window" with one JSON array, earliest first (`deferred_until`, then `id`): `id` (the lead id, a string), `person`,
`name`, `network`, `channels` (as in `soc leads`), `stage_at`, `deferred_until` (plain `YYYY-MM-DD` text), `days_until_due` (`deferred_until` minus
the database's current date; negative means overdue), `pain`, `next_step` and `suppressed` (a contact point of the
person is `bounced` or `opted_out`; the lead is still listed). `--from` and `--until` are inclusive real calendar
dates (`2027-02-30` is exit 2, as is `--from` after `--until`). With neither flag the window is "due today or
overdue" (`deferred_until <= current_date` on the database clock); with one flag the other side is open.
`--network <n>` keeps a person filed on that network (`people.network`) or holding a contact point on that channel, whatever its status (as `soc needs-reply --network`); the `network` key still prints `people.network` and `channels` lists every channel the person is reached on, an unused channel prints `[]`, and a trailing `--network` is exit 2.
`--limit` defaults to 50 (at most 500) and trims after the order. **A deferred lead with no return date is not
listed**: it was parked with `--stage deferred` and no `--until`, so nothing says when it is due; that is the rule,
not a bug (`soc leads --stage deferred` shows them all). Storage readout only; not part of the add-on contract.

The funnel is built around inbound interest: comment on their post, wait for a reaction, send a
connection note if the thread goes quiet, message directly only after the connection is
accepted. Texts for the funnel go through the same draft queue as everything else, as the
draft kinds `connect` (connection request with a note) and `dm` (message after they reacted):
same `waiting → approved` cycle. Scout has no bulk-messaging feature.

## Design rules

- The approval screen works per draft: there is no bulk approve.
- The app makes no outbound calls to social networks.
- The web server binds to `127.0.0.1` only and has no authentication — keep it on localhost.
- Secrets and personal data are kept out of the repository (`.env` and `data/` are git-ignored).
- The schema changes only through `schema.sql`, which is idempotent.

## Extending Scout

Scout stays a queue and a record. Anything that connects to a platform lives in a separate add-on
outside this repository, maintained by whoever runs it and following the terms of the platforms it
connects to. An add-on talks to Scout only through `soc` — it takes approved work with
`soc approved`, records the outcome with `soc sent` or `soc failed`, and reports replies with
`soc inbound` (which names who replied by `--person <id>`, or by `--address <mailbox>` resolved through their contact points), never through the database — under the contract described in
[`docs/add-ons.md`](docs/add-ons.md): the commands, what withholds work, and the exit codes.

To write one, read [`docs/writing-an-add-on.md`](docs/writing-an-add-on.md): a short guide — where
an add-on lives, how it finds `soc` and its database, the loop it runs, and what stays its own
responsibility — that walks through [`examples/outbox-addon.mjs`](examples/outbox-addon.mjs), the
whole cycle in one file, with a folder for its channel.

## Layout

```
bin/soc.mjs      agent console
bin/lead.mjs     lead funnel
bin/import.mjs   restore from JSONL
lib/db.mjs       shared Postgres access
lib/cli.mjs      flag parsing and error helpers shared by the CLIs
schema.sql       database schema
web/server.mjs   HTTP API + static page
web/index.html   approval screen
test/            node:test suites
web-django/      Django 5 rebuild (v2): unmanaged models over the same database + admin
examples/        teaching add-ons, each complete in one file (documentation: never installed or run by Scout)
docs/            the add-on contract and the authoring guide: docs/add-ons.md, docs/writing-an-add-on.md
```

The interface and CLI messages are currently in Russian.
