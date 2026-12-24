# Email from zero, and moving from an add-on

Scout reads a mailbox and sends approved `email` drafts by itself, as background jobs on Postgres
(Procrastinate). No add-on and no cron line are involved. This guide is the order in which to switch the
pieces on, and how to move over from an add-on or an external sender without sending anything twice. The
reference for each pass is in the README ("Scheduled inbox pass", "Scheduled Sent-folder pass", "Scheduled
send pass") and in `mail/README.md`; this page does not repeat it.

Everything below goes in the environment of the worker (or in the repo-root `.env`, which the worker reads;
`SCOUT_ENV_FILE` names another file). Settings are read when the worker starts, so restart it after a change.

## Email from zero

### 1. Mailbox settings

Read side (the inbox pass and the Sent pass share it):

| Setting | Meaning |
| --- | --- |
| `SCOUT_IMAP_HOST`, `SCOUT_IMAP_USER` | the mailbox. Without the host both read passes do nothing (`not_configured`). |
| `SCOUT_IMAP_PASSWORD`, or `SCOUT_IMAP_TOKEN`, or `SCOUT_IMAP_TOKEN_COMMAND` | exactly one of them. The command is for an OAuth token that expires: it runs once per connection. |
| `SCOUT_IMAP_PORT`, `SCOUT_IMAP_SECURITY` | defaults follow the security (`ssl`, `starttls`, `none`). |
| `SCOUT_IMAP_MAILBOX` | the inbox folder, default `INBOX`. |
| `SCOUT_IMAP_SENT_MAILBOX` | the Sent folder, default `Sent`. It **must differ** from the inbox folder, otherwise the Sent pass records `config_error` and reads nothing. |

Send side (needed only when you turn sending on, step 5):

| Setting | Meaning |
| --- | --- |
| `SCOUT_SMTP_HOST`, `SCOUT_SMTP_USER` | the relay. |
| `SCOUT_SMTP_PASSWORD`, or `SCOUT_SMTP_TOKEN`, or `SCOUT_SMTP_TOKEN_COMMAND` | exactly one of them. |
| `SCOUT_SMTP_PORT`, `SCOUT_SMTP_SECURITY` | as for IMAP. |
| `SCOUT_MAIL_FROM` | the sender of every message. Required when sending is on. |
| `SCOUT_MAIL_SUBJECT` | the one subject of every message. Required when sending is on. |

A `drafts` row carries no subject and no sender, so every message uses these two settings. Taking them
from the draft or a campaign is a data-model change that is not part of this (scout-95). Until then, one
mailbox sends one subject.

### 2. Start the worker

```sh
node bin/soc.mjs migrate                       # creates the job tables (idempotent)
cd web-django && python manage.py jobs_worker  # runs until Ctrl+C / SIGTERM
```

The worker schedules three passes, each with its own cron expression (defaults shown):

| Setting | Pass | Default |
| --- | --- | --- |
| `SCOUT_MAIL_INBOX_CRON` | reads the inbox, files replies | `*/15 * * * *` |
| `SCOUT_MAIL_SENT_CRON` | reads the Sent folder | `*/15 * * * *` |
| `SCOUT_MAIL_SEND_CRON` | sends approved drafts | `*/5 * * * *` |

Nothing happens while the worker is stopped, and it comes back to no backlog: passes never overlap and at
most one waits in the queue. Run it under whatever keeps processes alive on your machine.

### 3. Say where to start reading

Set `SCOUT_MAIL_START_SINCE=YYYY-MM-DD` (UTC): the first day to read. It is **required for the first
pass**. With no cursor and no start date a pass fetches nothing and reports `needs_start`, so a mailbox is
never read from its beginning by accident. It is used once; afterwards the cursor decides, and a later
change of the date does not move it. The inbox and the Sent folder each have their own cursor but share
this date.

### 4. Read the first passes, and only then trust them

Open `/queue/mail/` (the *Email* tab) and look at the *Mail passes* card: how many replies it filed, how many it
held and why. The same facts are in the database:

```sql
select * from mail_cursors;   -- last_pass_at, last_status, last_error, one row per folder
select * from mail_held;      -- what no pass could file, with the reason
```

Read `last_status`: `ok` is a pass that ran; `not_configured`, `needs_start`, `config_error`,
`uidvalidity_changed`, `fetch_error` and `error` each say what to fix. A failed pass moves nothing, so it
is read again the next time. A changed `UIDVALIDITY` stops the pass and is never restarted from UID 0 on
its own.

Then check the Sent pass the same way: its cursor is the `mail_cursors` row for the Sent folder. It files
what you answered by hand and **flags** other hand-sent messages in `unrecorded_sends` for you to confirm or
dismiss on `/queue/mail/` (nothing is filed on a guess). Messages Scout sent itself are skipped.

Take your time here. Inbox and Sent passes only read the mailbox and write to the base; they cannot send.

### 5. Turn sending on

Sending is **off by default**. Set `SCOUT_MAIL_SEND_ENABLED=true` (and the send-side settings from step 1)
only when the two read passes look right. While it is not `true`, the send pass reports `disabled`, reads no
SMTP setting and sends nothing. The pass then sends what `soc approved` hands out for the `email` network
(an approved draft of an active campaign, inside its send window and daily cap, with the minimum gap), at
most 25 per pass.

Your stop lever is the *Pause sending* button on `/queue/mail/`: it takes effect before the next message
of a running pass, and *Resume sending* clears it. A message already taken up is not recalled. Pausing
does not stop the two read passes. Unsetting `SCOUT_MAIL_SEND_ENABLED` (and restarting the worker) is the
install-level off switch.

### 6. When something is stuck

- **A send that may or may not have left**: `select * from mail_outbox where state <> 'sent'`, or the
  Outbox card on `/queue/mail/`. A `sending` or `failed` row is held for you, and the draft is not offered
  again. Look at the mailbox's Sent folder first, then press **It went out** or **It did not go out** (the
  latter lets the next pass send the draft again under a new Message-ID, so the recipient gets two if the
  first did leave). The send pass reports such rows as `stuck`.
- **A reply nothing could file**: `mail_held` and the *Held mail* card. File it onto a person, or dismiss it. Auto
  replies, bounces, empty replies and messages without a Message-ID can only be dismissed.
- **A message you sent that Scout did not send**: `unrecorded_sends`, `soc unrecorded`, and the *Unrecorded sends*
  card; confirm or dismiss.
- **A pass that does nothing**: read its `last_status` in `mail_cursors` (the read passes) or the task result
  of `scout.mail.send` (`disabled`, `paused`, `config_error`).

`mail_outbox` is not part of the backup. After restoring one, check the Sent folder before the first send
pass, because a restored base can offer a draft that already went out.

## Moving from an add-on or an external sender

Do this in order. The point is that no draft is ever offered to two senders and that nothing the old sender
already sent is missing from the base when Scout starts offering drafts.

1. **Stop the old sender first**: its cron line, its timer, the add-on process. Let it finish, or wait until
   it has. Do not start the worker's send pass while it can still run.

2. **Let what it already sent land in the base.** If it ran `scout_mail send --sent-out sent.json`, record
   that journal:

   ```sh
   node bin/soc.mjs mail-sent --file sent.json
   ```

   For each entry `soc mail-sent` marks the draft named by `ledger.draft` as sent (with the journal's
   `sent_at` and `sent_url = mid:<Message-ID>`), so `soc approved` stops offering it. A replay is `already`
   and writes nothing. An entry it cannot place is listed under `refused` (exit 3) and never guessed; the
   others are still recorded.

3. **Start the worker with `SCOUT_MAIL_SEND_ENABLED` unset**, so the inbox and the Sent pass run alone, and
   follow steps 1 to 4 above. They write the same `mail-` ids with `on conflict do nothing` as an add-on
   would, so a reply or a hand-sent message both of them see is filed once, not twice. Keep the add-on's own
   reply reader stopped anyway; there is no reason to run two.

4. **Check that nothing waits.** The Sent pass must have run (sending still off) before you enable sending:
   it is what finds a draft the old sender sent and never marked sent (see the next section). On
   `/queue/mail/`, the held mail, the unrecorded sends and the Outbox card should show nothing you have not
   decided; an unrecorded send that is one of your approved drafts is settled with that draft's id, not
   dismissed. Run `node bin/soc.mjs approved` (or look at the approval queue)
   and read what Scout would send: every draft it offers will go out on the next pass.

5. **Then enable sending** (step 5 above).

### A draft the old sender sent and never marked sent

`soc mail-sent` records an entry only when the journal names `ledger.draft`. A journal without a `ledger`
(an external sender that did not use `soc mail-batch`) cannot be imported, and `soc mail-sent` will not
match it to a draft by Message-ID or recipient. So if the external runner **sent a draft and never marked it
sent**, that draft is still `approved` in the base, and the native send pass **would offer it and send it a
second time**.

The Sent pass catches this, provided it has run first. The message is in the mailbox's Sent folder, no draft
accounts for it, so the pass flags it in `unrecorded_sends` (when a recipient matches a person's contact
point) and the *Unrecorded sends* card on `/queue/mail/` lists it. Settle it there:

1. Find the draft it is the send of: the card names the candidate person's approved email drafts that have no
   outbox row, beside a **Draft id** field. (With no candidate person you may still type the person id and the
   draft id.)
2. Type the draft id and press **Confirm**. Scout records the send as the send pass would have: the draft
   becomes `sent` with `sent_url = mid:<the message's Message-ID>` and `sent_at` the message's own date, one
   `ledger` row and one outgoing email linked to the draft are filed. The draft is no longer offered, and later Sent passes
   see the message as known.

The draft must be `approved`, an `email` draft, addressed to the person you confirm, and have no `mail_outbox`
row (a row there is the Outbox card's *It went out*). Anything else is refused and nothing is written. Confirm
without a draft id files only a loose outgoing email and leaves any draft `approved`, so use it only for
messages that no draft was behind.

What this still cannot cover: a send the Sent folder does not hold (the old sender saved no copy, or the
mailbox is not the one Scout reads), and a send older than `SCOUT_MAIL_START_SINCE`, which the pass never reads.
For those, find the draft yourself (the output of `soc approved` against what the old sender's log shows it
sent) and mark it sent with `soc sent <id> --url mid:<Message-ID>`, or take it out of the approved state,
before you enable sending.

### Limits

- One subject and one sender for every message (see step 1).
- The send pass sends to the one active `email` contact point of a draft's person. A draft with no person,
  of kind `post` or `thread`, or whose person has none or several addresses, is skipped with its reason.
- Importing an external journal by Message-ID or recipient is not supported, on purpose.
