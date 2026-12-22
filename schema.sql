-- Yatfa Scout schema. Idempotent: safe to run repeatedly.

CREATE TABLE IF NOT EXISTS people (
  id          text PRIMARY KEY,
  name        text NOT NULL,
  network     text NOT NULL CHECK (network IN ('linkedin','x','reddit')),
  profile     text,
  headline    text,
  followers   text,
  segment     text,          -- free-form audience segment, e.g. founder / eng-leader / engineer / researcher / vendor
  relevance   text,
  first_seen  date,
  status      text NOT NULL DEFAULT 'watching',
  created_at  timestamptz NOT NULL DEFAULT now()
);

-- A draft is the unit of work: everything the agent intends to send passes through this table.
-- waiting  -> awaits the approver; approved -> the approver clicked "send" (applies to THIS row only);
-- sent -> posted; skipped -> the approver declined; draft -> the agent is still writing.
CREATE TABLE IF NOT EXISTS drafts (
  id            bigserial PRIMARY KEY,
  network       text NOT NULL CHECK (network IN ('linkedin','x','reddit')),
  kind          text NOT NULL CHECK (kind IN ('post','comment','reply','thread')),
  status        text NOT NULL DEFAULT 'waiting'
                CHECK (status IN ('draft','waiting','approved','sent','skipped')),
  target_person text REFERENCES people(id),
  target_url    text,        -- where to post: link to the post or comment
  target_note   text,        -- who this is and what the post is about, one or two lines
  body          text NOT NULL,           -- text to send; for a thread, tweets separated by a --- line
  facts         text,        -- where the claims come from and what is verified (links to code / production)
  question      text,        -- question for the approver about this text
  created_at    timestamptz NOT NULL DEFAULT now(),
  approved_at   timestamptz,
  sent_at       timestamptz,
  sent_url      text,        -- link to what actually went out
  skip_reason   text
);
CREATE INDEX IF NOT EXISTS drafts_status_idx ON drafts(status);

-- Draft kinds added later: connect (connection request with a note) and dm (message after they reacted).
ALTER TABLE drafts DROP CONSTRAINT IF EXISTS drafts_kind_check;
ALTER TABLE drafts ADD CONSTRAINT drafts_kind_check
  CHECK (kind IN ('post','comment','reply','thread','connect','dm'));

-- A send attempt that did not go out. Written by `soc failed <id> --reason "..."`:
-- the draft goes back to `waiting` (the same "this needs the approver again" state
-- `soc revise` and both edit routes already use), and these two columns say why the
-- last attempt failed and when. Nullable with no default -- an adoption, so every
-- draft written before this existed reads exactly as it did.
--
-- Deliberately NOT a sixth `status` value and deliberately not `skip_reason`:
-- `drafts_status_check` is unchanged, so nothing that branches on status has to
-- learn a new one, and `skipped`/`skip_reason` is the approver's own decline,
-- written only by the two human queue routes. A failed attempt is not a decline.
--
-- Two columns rather than one: the stamp is what makes a reason that is still
-- here after a re-approval read as history ("last send attempt failed") rather
-- than as a live state. Nothing clears them -- that is out of scope by decision.
-- The trio's third column, who reported it, is `drafts.fail_addon`, declared
-- after the `addons` table below because it references addons(name).
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS fail_reason text;
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS failed_at timestamptz;

-- Campaigns: the outreach a draft belongs to. One row per campaign, named once
-- (campaigns_name_uniq) so an operator can say "which campaign" about a draft.
-- The key is a surrogate `bigserial`, not the name: a name is exactly the value
-- an operator later wants to correct, and with a surrogate id that is an
-- ordinary column edit while every draft keeps pointing at the right campaign.
-- `status` is the campaign's OWN lifecycle, not a per-target state.
CREATE TABLE IF NOT EXISTS campaigns (
  id          bigserial PRIMARY KEY,
  name        text NOT NULL,
  purpose     text,
  status      text NOT NULL DEFAULT 'active' CHECK (status IN ('active','paused','done')),
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS campaigns_name_uniq ON campaigns(name);

-- Every draft may name its campaign. Nullable with no default: this is an
-- adoption rather than a replacement, so the drafts written before campaigns
-- existed keep reading exactly as they did. No ON DELETE, like every other
-- REFERENCES in this file: the database's answer to deleting a campaign a
-- draft points at is `refuse`.
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS campaign_id bigint REFERENCES campaigns(id);
CREATE INDEX IF NOT EXISTS drafts_campaign_idx ON drafts(campaign_id);

-- Messages: ours (out) and addressed to us (in).
CREATE TABLE IF NOT EXISTS interactions (
  id           text PRIMARY KEY,
  ts           text NOT NULL,          -- kept as-is: timestamps are sometimes approximate (~)
  network      text NOT NULL CHECK (network IN ('linkedin','x','reddit')),
  direction    text NOT NULL CHECK (direction IN ('out','in')),
  kind         text NOT NULL,
  person       text,
  post_url     text,
  parent_url   text,
  in_reply_to  text REFERENCES interactions(id),
  text         text,
  draft_id     bigint REFERENCES drafts(id),
  draft_ref    text,                   -- legacy reference to a draft file (history only)
  stats        jsonb,
  note         text
);

-- The campaign a message belongs to, on the message itself. Until this column a message reached a
-- campaign only through `draft_id` -> `drafts.campaign_id`, and the two kinds of row that answer
-- "what came back, in which campaign" have no draft: a reply (`direction = 'in'`, `soc inbound`)
-- and a hand-written past-contact row (bin/import.mjs). Written by every writer in the same
-- statement as the row: `soc sent` copies the draft's campaign onto the out row, `soc inbound`
-- copies its parent out-row's campaign onto a reply it links (--reply-to / --draft / a file's
-- keys) and leaves NULL for one it does not, and bin/import.mjs carries it on the restore leg and
-- takes an optional `campaign` NAME on the id-less operator leg. Nullable with no default: NULL is
-- the honest reading of a message that names no campaign (a drafted-before-campaigns row, an
-- unlinked reply, a history row with no `campaign`). No ON DELETE, like every other REFERENCES in
-- this file: deleting a campaign a message points at is refused by the database.
ALTER TABLE interactions ADD COLUMN IF NOT EXISTS campaign_id bigint REFERENCES campaigns(id);
CREATE INDEX IF NOT EXISTS interactions_campaign_idx ON interactions(campaign_id);

-- Backfill for the rows written before the column existed. Idempotent: it touches only rows still
-- NULL, and only where there is a campaign to copy, so a re-run changes nothing and never
-- overwrites a campaign a writer set. Order matters: out rows first (from the draft they were
-- reported for), then replies from the parent out-row the first statement just filled.
UPDATE interactions i SET campaign_id = d.campaign_id
  FROM drafts d
 WHERE i.campaign_id IS NULL AND i.direction = 'out' AND i.draft_id = d.id AND d.campaign_id IS NOT NULL;
UPDATE interactions i SET campaign_id = p.campaign_id
  FROM interactions p
 WHERE i.campaign_id IS NULL AND i.direction = 'in' AND i.in_reply_to = p.id AND p.campaign_id IS NOT NULL;

-- Direct questions from the market: raw material for positioning.
CREATE TABLE IF NOT EXISTS questions (
  id            text PRIMARY KEY,
  date          date NOT NULL,
  network       text NOT NULL,
  asker         text REFERENCES people(id),
  asker_role    text,
  to_us         boolean NOT NULL DEFAULT false,   -- asked us directly
  question      text NOT NULL,
  context       text,
  source        text REFERENCES interactions(id),
  url           text,
  topic         text,
  yatfa_answer  text,                  -- what we actually have, with a link to code / production
  status        text
);

-- Send log: one row per publication.
CREATE TABLE IF NOT EXISTS ledger (
  id          bigserial PRIMARY KEY,
  at          text NOT NULL,
  network     text NOT NULL,
  topic       text NOT NULL,
  url         text,
  outcome     text
);

-- Leads: an acquaintance funnel. No bulk messaging:
-- comment on their post -> connection request with a note -> conversation after they react.
CREATE TABLE IF NOT EXISTS leads (
  id          bigserial PRIMARY KEY,
  person      text NOT NULL REFERENCES people(id),
  stage       text NOT NULL DEFAULT 'candidate'
              CHECK (stage IN ('candidate','commented','invited','connected','talking','client','dead','deferred')),
  source_url  text,
  pain        text,        -- their words about the problem, verbatim or close to it
  next_step   text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS leads_person_uniq ON leads(person);

-- Stage `invited` (a connection request was sent and nobody has accepted it yet) sits between
-- `commented` and `connected`, and `deferred` (the lead answered with a date: "come back in
-- March") parks a lead beside the funnel's end. Re-declared the way drafts_kind_check is: an
-- older database already has the constraint without them.
ALTER TABLE leads DROP CONSTRAINT IF EXISTS leads_stage_check;
ALTER TABLE leads ADD CONSTRAINT leads_stage_check
  CHECK (stage IN ('candidate','commented','invited','connected','talking','client','dead','deferred'));

-- leads.deferred_until: the date a deferred lead gave for coming back ("heads down until the new
-- year"), a plain calendar day, not an instant. Written only by `lead.mjs stage --stage deferred
-- --until YYYY-MM-DD` (this slice stores it; reading it back is a later slice). The CHECK ties it
-- to its stage: a due-back date is meaningful only while the lead is `deferred`, so a row may
-- carry one only there.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS deferred_until date;
ALTER TABLE leads DROP CONSTRAINT IF EXISTS leads_deferred_until_check;
ALTER TABLE leads ADD CONSTRAINT leads_deferred_until_check
  CHECK (deferred_until IS NULL OR stage = 'deferred');

-- leads.stage_at: since when the lead has been at its CURRENT stage. Added nullable, backfilled,
-- then made NOT NULL DEFAULT now(). The backfilled value is `updated_at` -- "the last time the row
-- changed" -- which is an UPPER BOUND on the real date, not a measurement (the stage may have been
-- reached earlier and the row touched since). Only the rows that exist when this runs get it.
ALTER TABLE leads ADD COLUMN IF NOT EXISTS stage_at timestamptz;
UPDATE leads SET stage_at = updated_at WHERE stage_at IS NULL;
ALTER TABLE leads ALTER COLUMN stage_at SET DEFAULT now();
ALTER TABLE leads ALTER COLUMN stage_at SET NOT NULL;

-- stage_at is set by the database, not by a writer: the Django admin saves every mapped column
-- (it maps stage_at read-only, and this trigger discards whatever value is written, so mapping
-- it is safe), and `lead.mjs add` re-writes `stage = excluded.stage`
-- on every re-add, so a writer-side rule would move the date on edits that changed no stage.
-- The trigger fires on every UPDATE (not only `UPDATE OF stage`), so an UPDATE that touches
-- stage_at alone cannot move it either: the date changes when the stage changes and at no other time.
-- The same BEFORE UPDATE row runs before this row's CHECKs are evaluated, so clearing
-- deferred_until here is what lets a lead leave `deferred` at all: every writer that moves the
-- stage on (`lead.mjs stage`, the `add` re-add, the Django admin's full-row save) would
-- otherwise hit leads_deferred_until_check with the old date still set.
CREATE OR REPLACE FUNCTION leads_set_stage_at() RETURNS trigger AS $$
BEGIN
  IF NEW.stage IS DISTINCT FROM OLD.stage THEN
    NEW.stage_at := now();
    -- A due-back date never outlives its stage: any stage change off `deferred` clears it.
    IF NEW.stage <> 'deferred' THEN
      NEW.deferred_until := NULL;
    END IF;
  ELSE
    NEW.stage_at := OLD.stage_at;
  END IF;
  RETURN NEW;
END;
$$ LANGUAGE plpgsql;
DROP TRIGGER IF EXISTS leads_stage_at ON leads;
CREATE TRIGGER leads_stage_at BEFORE UPDATE ON leads
  FOR EACH ROW EXECUTE FUNCTION leads_set_stage_at();

-- Add-ons: the programs that do the sending and report back. One row per add-on,
-- keyed by the name the add-on passes as `soc approved --addon <name>`. The name IS
-- the key: an add-on identifies itself by it, so a surrogate id would need a second
-- lookup to answer the only question asked here ("may this caller have work?").
--
-- Identity, one flag and two limits, and nothing else: `enabled` is the operator's
-- central stop for a misbehaving add-on and `daily_cap`/`min_gap_min` (declared just
-- below) are the dial between that stop and all the work, all three read at the one
-- place work leaves Scout (bin/soc.mjs#commands.approved). `note` is one line of
-- operator prose about what the add-on does, `disabled_reason`/`disabled_at` say why
-- it is paused and since when (written when `enabled` goes false, cleared when it
-- goes true again).
--
-- NO credential column of any kind, by decision: an add-on's keys live with the
-- add-on, never in this database and never in git. The per-day and per-gap limits
-- hang on this table as the two columns declared right below, read at that same
-- single path: two integers, so that rule is untouched by them.
CREATE TABLE IF NOT EXISTS addons (
  name            text PRIMARY KEY,
  enabled         boolean NOT NULL DEFAULT true,
  note            text,        -- what this add-on does, one line, for the operator
  disabled_reason text,        -- why it is paused (written when enabled goes false)
  disabled_at     timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- Who filed the person: the add-on (an importer or enricher) that named itself with
-- `soc person --addon <name>`. NULL = no --addon given, or stored before attribution existed. Same
-- rules as `posts.addon`: a CLAIM, not an authenticated identity; the REFERENCES makes a typo
-- impossible to store (the refusal lives in bin/soc.mjs#commands.person). A run naming another
-- registered add-on re-attributes; a run naming none keeps the stored name.
ALTER TABLE people ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);

-- Per-add-on rate limits: the operator's dial between "all the work" and the central
-- stop above, which is all-or-nothing. Two nullable integers, generic and with NO
-- defaults -- the numbers an add-on keeps in its own environment today (scout-ext's
-- RUNNER_DAILY_CAP / RUNNER_MIN_GAP_MIN) stay there; these are the operator's own
-- ceiling, set in Scout and enforced at bin/soc.mjs#commands.approved.
--
-- Three states per column, all distinct and all meant:
--   NULL -> no limit of this kind. What every add-on registered before this reads as,
--           and the cooperative default the registry is built on: Scout withholds
--           nothing it was not told to withhold.
--   0    -> a MEASURED zero. `daily_cap = 0` is "hand this add-on nothing";
--           `min_gap_min = 0` is "no waiting between sends". Deliberately NOT the
--           same value as NULL.
--   n    -> the ceiling itself.
-- The CHECKs refuse a negative, so a nonsense limit cannot be stored even by hand.
--
-- ⚠️ The figure these are compared against comes from `drafts.sent_at` (timestamptz),
-- joined to the add-on through `interactions.addon` -- NEVER from a cast of
-- `ledger.at` or `interactions.ts`. Both of those are text holding a UTC-naive stamp
-- (`commands.sent` writes `new Date().toISOString()` cut to the minute), so a cast is
-- read in the SERVER's timezone: one ledger row holding '2026-12-10 01:50' cast to
-- timestamptz measured 01:50+00 under Etc/UTC and 01:50+02 under Europe/Kyiv -- two
-- different instants -- while the same send's `drafts.sent_at` read 01:50+00 and
-- 03:50+02, i.e. one instant under either. A 24-hour window built on the text column
-- would be off by the server's offset at its boundary, and a TEN-MINUTE gap wrong by
-- hours. `drafts.sent_at` is also the clock `commands.pace` already reports, so the
-- fleet figure and the per-add-on one are commensurable.
ALTER TABLE addons ADD COLUMN IF NOT EXISTS daily_cap   int CHECK (daily_cap >= 0);
ALTER TABLE addons ADD COLUMN IF NOT EXISTS min_gap_min int CHECK (min_gap_min >= 0);

-- Who filed the report. Declared after `addons` because all three columns reference it.
-- One nullable column per report table: `interactions.addon` on the row a report
-- creates (out for `soc sent`, in for `soc inbound`), `ledger.addon` on the send
-- log row -- and `drafts.fail_addon` for the third report, `soc failed`, which
-- writes no row of its own at all: it un-approves the draft and stamps
-- `fail_reason`/`failed_at`, so its author lives on the draft beside those two
-- (the ALTER just below). NULL is the honest reading twice over -- for every row
-- written before attribution existed, and for every report filed with no `--addon`
-- (the flag is optional, so the add-on that names nobody keeps working) -- and no
-- backfill can invent an identity Scout never recorded. The reference to
-- addons(name) is what makes a typo impossible to store as history; the refusal
-- that keeps it from being hit lives in bin/soc.mjs#commands.sent /
-- #commands.inbound / #commands.failed.
--
-- This is what makes the per-day and per-gap limits above countable. The limits read
-- `interactions.addon` and not `ledger.addon`, because the out-interaction carries
-- `draft_id`: it joins to `drafts.sent_at`, the one timestamptz clock in this chain
-- (the limit block above says why the two text stamps cannot serve as one).
-- It records a CLAIM, not an authenticated identity: an add-on states its own
-- name, exactly as on `soc approved --addon`. No credential enters this file.
ALTER TABLE interactions ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);
ALTER TABLE ledger       ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);

-- Who reported the failed attempt. The third report the contract names writes no history row at
-- all -- it un-approves the draft and stamps fail_reason/failed_at, a LAST-ATTEMPT record rather
-- than history -- so its author belongs beside those two columns and not on a table of its own.
-- Overwritten by the next attempt's report, exactly as fail_reason is.
ALTER TABLE drafts ADD COLUMN IF NOT EXISTS fail_addon text REFERENCES addons(name);

-- One-time data migration: the status literal used to be Russian ("watching" in Russian).
-- Written with a Unicode escape so this file stays ASCII. Safe to repeat: it matches nothing once migrated.
ALTER TABLE people ALTER COLUMN status SET DEFAULT 'watching';
UPDATE people    SET status = 'watching' WHERE status = U&'\043d\0430\0431\043b\044e\0434\0430\0435\043c';
UPDATE questions SET status = 'watching' WHERE status = U&'\043d\0430\0431\043b\044e\0434\0430\0435\043c';

-- The campaign's own sending policy: how much of its outreach may leave Scout per day, and how
-- long Scout waits between two of its sends. The same two columns, the same three states and the
-- same clock as `addons.daily_cap` / `addons.min_gap_min` above, one table over -- so the
-- operator has a ceiling for a CAMPAIGN as well as a stop for an ADD-ON, and two add-ons working
-- one campaign are held to the campaign's own pace as well as to their own. Both are enforced at
-- bin/soc.mjs#commands.approved, the one path that hands approved work to an add-on.
--
-- Three states per column, all distinct and all meant:
--   NULL -> no limit of this kind. What every campaign created before this reads as, and the
--           cooperative default the ledger is built on: Scout withholds nothing it was not told to
--           withhold.
--   0    -> a MEASURED zero. `daily_cap = 0` is "hand this campaign nothing";
--           `min_gap_min = 0` is "no waiting between sends". Deliberately NOT the same value as
--           NULL.
--   n    -> the ceiling itself.
-- The CHECKs refuse a negative, so a nonsense limit cannot be stored even by hand.
--
-- As with the add-on limits, the figure these are compared against comes from `drafts.sent_at`
-- (timestamptz) -- here through `drafts.campaign_id`, the campaign the send was filed into --
-- NEVER from a cast of `ledger.at` or `interactions.ts`. Both of those are text holding a
-- UTC-naive stamp, so a cast is read in the SERVER's timezone: a 24-hour window built on the text
-- column would be off by the server's offset at its boundary, and a TEN-MINUTE gap wrong by hours.
--
-- Unlike the add-on gate, which refuses the WHOLE call once an add-on is at its cap, a campaign's
-- cap hands out the BALANCE, oldest approved first: at 5 sends in the last 24 hours against a cap
-- of 7 the hand-out returns the two oldest approved drafts, not the whole queue and not nothing. A
-- spent cap withholds every one of the campaign's rows, `daily_cap = 0` hands out none, and
-- `min_gap_min` is SKIPPED for a campaign that has never sent (its `max(sent_at)` is NULL) rather
-- than read as "0 minutes ago". Withholding is an empty queue at exit 0, never a refusal, and
-- nothing is written: the reports (`soc sent`, `soc failed`, `soc inbound`) are never gated,
-- because a send that already happened must stay recordable.
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS daily_cap   int CHECK (daily_cap >= 0);
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS min_gap_min int CHECK (min_gap_min >= 0);

-- The campaign's RAMP: how many 24-hour steps `daily_cap` takes to be reached from the campaign's
-- first send, so a new campaign is not allowed its full quota in its first hour. Nullable with no
-- default: NULL is no ramp (what every campaign created before this reads as), and a ramp only
-- LOWERS the cap -- it does nothing while `daily_cap` is NULL. 0 is refused (a ramp has at least
-- one day); there is no measured-zero state here.
--
-- The rule is enforced at bin/soc.mjs#commands.approved, on the DATABASE clock and without any
-- timezone: first_sent_at is the earliest `sent_at` among the campaign's drafts with status 'sent';
-- ramp_day = greatest(1, floor(seconds since first_sent_at / 86400) + 1), and a campaign that has
-- never sent is on day 1; effective_cap = ceil(daily_cap * least(ramp_day, ramp_days) / ramp_days)
-- in integer arithmetic (a cap of 30 over 5 days is 6, 12, 18, 24, 30). `daily_cap = 0` stays 0.
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS ramp_days int CHECK (ramp_days >= 1);

-- The campaign's SEND WINDOW: WHEN it may be handed out, in the campaign's own zone. All four are
-- nullable with no default, and NULL everywhere is no rule (what every campaign created before this
-- reads as): no global default zone is invented, so a campaign with no `send_tz` sends at any hour
-- on any day exactly as before. `send_tz` is an IANA name (the CLI checks it against
-- pg_timezone_names; a CHECK cannot read a view); `send_from_hour` / `send_until_hour` are whole
-- LOCAL hours, [from, until) with until EXCLUSIVE (9 and 17 is open 09:00-16:59, until = 24 runs to
-- midnight); the window does not wrap midnight, which `soc campaign` enforces with from < until;
-- `send_days` is a subset of mon..sun, NULL = every day. Hours and days mean nothing without a zone
-- and `soc campaign` refuses to store them without one.
--
-- Enforced at bin/soc.mjs#commands.approved (CAMPAIGN_SEND_WINDOW_SQL), on the DATABASE clock read
-- in this zone: outside the window the campaign's approved drafts are withheld (an empty queue at
-- exit 0, nothing written); the reports are never gated. `soc pace --campaign` reports the same
-- predicate as send_window_open.
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS send_tz         text;
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS send_from_hour  int CHECK (send_from_hour BETWEEN 0 AND 23);
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS send_until_hour int CHECK (send_until_hour BETWEEN 1 AND 24);
ALTER TABLE campaigns ADD COLUMN IF NOT EXISTS send_days       text[];

-- Templates: a place to STORE the text of an outreach message that is written once for a
-- campaign and meant for many targets. Nothing reads this table to build a draft and nothing
-- substitutes a placeholder. A human approves a template's TEXT, once, on the web page
-- /queue/templates/ (web-django/social/queue.py#approve_template, one guarded single-row update)
-- or on the Node screen's templates tab (web/server.mjs, the same guarded update);
-- that creates no draft and sends nothing, so `drafts` is still the only table whose rows are
-- approved, one text at a time, to be sent (web-django/social/queue.py#approve).
--
-- `network` and `kind` take exactly the vocabularies `drafts` takes, so a template is a draft
-- text that has not been addressed to anyone yet. `body` may carry placeholders spelled
-- `{{field}}`, `field` matching [a-z][a-z0-9_]*; only that SYNTAX is defined here (and checked
-- by `soc template` before it writes), nothing is ever filled in.
--
-- `status` is the template's own review state: `soc template` creates a template as `draft` or
-- `waiting`, and only the web sets `approved`, on the page /queue/templates/ or the Node screen's
-- templates tab (waiting -> approved, and back again on "Withdraw approval"; a `draft` is not approvable). Revising the body of an
-- `approved` template with `soc template` puts it back to `waiting` and clears `approved_at`,
-- the rule `soc revise` applies to a draft.
--
-- A template belongs to ONE campaign (`campaign_id` is NOT NULL, a plain foreign key like
-- `drafts.campaign_id`: deleting a campaign that still has templates is refused by the database),
-- and its name is unique WITHIN that campaign (templates_campaign_name_uniq), which is the key
-- `soc template` upserts on.
CREATE TABLE IF NOT EXISTS templates (
  id          bigserial PRIMARY KEY,
  campaign_id bigint NOT NULL REFERENCES campaigns(id),
  name        text NOT NULL,
  network     text NOT NULL CHECK (network IN ('linkedin','x','reddit')),
  kind        text NOT NULL CHECK (kind IN ('post','comment','reply','thread','connect','dm')),
  body        text NOT NULL,
  status      text NOT NULL DEFAULT 'waiting' CHECK (status IN ('draft','waiting','approved')),
  approved_at timestamptz,
  created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS templates_campaign_name_uniq ON templates(campaign_id, name);

-- Channels: the vocabulary the `network` column of people, drafts, interactions and templates
-- takes, one row per channel, named once. The `name` is the value those four columns store and the
-- token an operator speaks (lowercase, the same shape `contact_points.channel` already takes); the
-- `label` is its human-readable form, which a screen can show without re-deriving one from the
-- name. Nothing sends anything on any channel: the table is vocabulary STORAGE, and its
-- writers are `soc channel` (an idempotent add or relabel), the operator's SQL (a channel is a
-- row, `insert into channels`, which is the whole point: the vocabulary stopped being a schema
-- edit) and the backup restore, which carries channels.jsonl back. The four seed rows are the
-- networks the CHECK used to hold, so a database migrated from any earlier schema reads exactly as
-- it did. The seed
-- re-runs on every migrate and is the definition of those four names: it is a no-op once they are
-- there, and a seed channel removed outright (only possible while nothing references it) comes
-- back on the next migrate.
CREATE TABLE IF NOT EXISTS channels (
  name       text PRIMARY KEY CHECK (name ~ '^[a-z][a-z0-9_-]*$'),
  label      text NOT NULL,
  created_at timestamptz NOT NULL DEFAULT now()
);
INSERT INTO channels (name, label) VALUES
  ('linkedin', 'LinkedIn'),
  ('x',        'X'),
  ('reddit',   'Reddit'),
  ('email',    'Email')
ON CONFLICT (name) DO NOTHING;

-- The four `network` CHECKs the CREATE TABLE statements above still write (people, drafts,
-- interactions, templates) become foreign keys to channels(name). The swap is drop-then-add, twice
-- guarded, because schema.sql is idempotent: the CHECK's auto name
-- (`<table>_network_check`) is dropped wherever it exists and a constraint of the target name is
-- dropped before it is re-added, so a database migrated from any earlier schema and a fresh one end
-- with the same constraint set -- named `<table>_network_fkey`, like every other REFERENCES in
-- this file. The seed rows above exist by the time these run, so every value the four columns can
-- already hold (exactly the three the CHECK admitted) resolves against them. questions.network and
-- ledger.network stay unconstrained: they are older free-text columns, and widening the enforced
-- vocabulary stops here. The inline CHECKs stay in the CREATE TABLE text above -- this block is
-- what retires them, on every database the file is applied to.
ALTER TABLE people DROP CONSTRAINT IF EXISTS people_network_check;
ALTER TABLE people DROP CONSTRAINT IF EXISTS people_network_fkey;
ALTER TABLE people ADD CONSTRAINT people_network_fkey FOREIGN KEY (network) REFERENCES channels(name);
ALTER TABLE drafts DROP CONSTRAINT IF EXISTS drafts_network_check;
ALTER TABLE drafts DROP CONSTRAINT IF EXISTS drafts_network_fkey;
ALTER TABLE drafts ADD CONSTRAINT drafts_network_fkey FOREIGN KEY (network) REFERENCES channels(name);
ALTER TABLE interactions DROP CONSTRAINT IF EXISTS interactions_network_check;
ALTER TABLE interactions DROP CONSTRAINT IF EXISTS interactions_network_fkey;
ALTER TABLE interactions ADD CONSTRAINT interactions_network_fkey FOREIGN KEY (network) REFERENCES channels(name);
ALTER TABLE templates DROP CONSTRAINT IF EXISTS templates_network_check;
ALTER TABLE templates DROP CONSTRAINT IF EXISTS templates_network_fkey;
ALTER TABLE templates ADD CONSTRAINT templates_network_fkey FOREIGN KEY (network) REFERENCES channels(name);

-- Per-target values: a free-form string-valued object on each person (`first_name`, `topic`, ...),
-- the place a template's `{{field}}` placeholder would one day take its value from. STORAGE ONLY.
-- Nothing reads this column to render, approve or send anything: no template is filled in from it,
-- and "one text, one approval" (web-django/social/queue.py#approve updates exactly one `drafts`
-- row) is untouched. Keys follow the placeholder syntax `[a-z][a-z0-9_]*` and values are strings;
-- `soc person --attr/--attrs` checks both before it writes. The database itself only requires the
-- column to be a JSON object (NOT NULL, default `{}`), so an old row reads as `{}`, never NULL.
ALTER TABLE people ADD COLUMN IF NOT EXISTS attributes jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attributes) = 'object');

-- Person research: what WE learned about a person, one nullable column each. STORAGE ONLY, like
-- `attributes` above: nothing reads these to render, approve or send, and collecting them stays in
-- the private add-on (`soc person --location/--timezone/--role/--company/--job-hunting/--researched-at`
-- writes them, `soc people` reads them, `soc export` / bin/import.mjs back them up and restore them).
-- All are NULL-able with no default: NULL means "not researched / not observed", and `job_hunting`
-- NULL (never looked) is a different fact from false (looked, not job hunting). `timezone` is an IANA
-- name as typed. `researched_at` is when WE last researched the person, a different fact from
-- posts.published_at (when they published something); a person's activity freshness stays derived
-- from posts.
ALTER TABLE people ADD COLUMN IF NOT EXISTS location text;
ALTER TABLE people ADD COLUMN IF NOT EXISTS timezone text;
ALTER TABLE people ADD COLUMN IF NOT EXISTS role text;
ALTER TABLE people ADD COLUMN IF NOT EXISTS company text;
ALTER TABLE people ADD COLUMN IF NOT EXISTS job_hunting boolean;
ALTER TABLE people ADD COLUMN IF NOT EXISTS researched_at timestamptz;

-- Posts: what a person has published, one row per post, comment or repost. STORAGE ONLY. Nothing
-- reads this table to render, approve or send anything, "one text, one approval" is untouched, and
-- no credentials live here: how the rows are collected stays in the private add-on, this is only
-- where they land (`soc post` writes one, `soc posts` reads them, `soc export` / bin/import.mjs
-- back them up and restore them).
--
-- `url` is the post's own address and the key `soc post` upserts on (posts_url_uniq): the same post
-- seen twice is one row. It is also the join key to `interactions.post_url`, which is plain text with
-- no foreign key, so a post and a message about it meet on equal strings only. `person` is a real
-- foreign key to people(id), like every other REFERENCES in this file with no ON DELETE: deleting a
-- person who still has posts is refused by the database. `kind` is this table's OWN vocabulary
-- (post, comment, repost), deliberately independent of the kind sets `drafts` and `templates` take;
-- widening it is one CHECK edit.
--
-- `published_at` is nullable ON PURPOSE and is never filled with now(): a post whose date was not
-- observed has no date, and NULL says so (`collected_at` is when WE stored it, a different fact).
-- `reactions` and `comments` are the counts as last seen (NULL = not observed, 0 = observed zero).
-- `parent_url` is what a comment or repost answers or repeats, when known.
CREATE TABLE IF NOT EXISTS posts (
  id           bigserial PRIMARY KEY,
  person       text NOT NULL REFERENCES people(id),
  url          text NOT NULL,
  kind         text NOT NULL CHECK (kind IN ('post','comment','repost')),
  text         text,
  published_at timestamptz,
  reactions    integer CHECK (reactions >= 0),
  comments     integer CHECK (comments >= 0),
  parent_url   text,
  collected_at timestamptz NOT NULL DEFAULT now()
);
-- Who filed the post: the add-on (an importer or enricher) that named itself with
-- `soc post --addon <name>`. NULL = no --addon given, or stored before attribution existed. Same
-- rules as `interactions.addon` above: a CLAIM, not an authenticated identity; the REFERENCES makes a
-- typo impossible to store (the refusal lives in bin/soc.mjs#commands.post). A re-run naming another
-- registered add-on re-attributes; a re-run naming none keeps the stored name.
ALTER TABLE posts ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);
CREATE UNIQUE INDEX IF NOT EXISTS posts_url_uniq ON posts(url);
CREATE INDEX IF NOT EXISTS posts_person_published_idx ON posts(person, published_at);

-- Contact points: where a person can be reached, one row per (channel, address). STORAGE ONLY.
-- Nothing reads this table to render, approve or send anything, it holds no credentials, and
-- address collection stays outside Scout: a row exists because an operator (or an importer they
-- wrote) filed it with `soc contact`, or because `soc migrate` backfills one per person already
-- stored and `soc person`, `bin/import.mjs` and the Django admin's People add form file one for each person they add, on the person's own network from what
-- the person row already holds (the backfill below), never because Scout looked anything up.
--
-- `channel` takes its vocabulary from the `channels` table, like the `network` columns of people,
-- drafts, interactions and templates: a foreign key (`contact_points_channel_fkey`, added after the
-- backfill below) means a typo (`emial`) is refused by the database instead of quietly becoming a
-- new channel, and the same mailbox cannot be filed under two spellings. A new contact-point
-- channel is therefore a row, `soc channel` (or `insert into channels`), first. The lowercase-token CHECK stays (the
-- foreign key is additive, and `channels.name` carries the same shape). `address` is stored as
-- given (trimmed by `soc contact`); the database only refuses a blank one.
--
-- ONE ADDRESS BELONGS TO ONE PERSON: contact_points_channel_address_uniq is unique on
-- (channel, lower(address)), so the same address under another person is refused by the database
-- and not only by the console (the duplicate-contact guard). Case is folded because an address
-- differing only in case is the same mailbox for every practical purpose.
--
-- `status` is the contact point's own state: `active` (the default), `bounced` or `opted_out`,
-- with `status_reason` for why. Nothing sets it automatically. No ON DELETE, like every other
-- REFERENCES in this file: deleting a person who still has contact points is refused.
CREATE TABLE IF NOT EXISTS contact_points (
  id            bigserial PRIMARY KEY,
  person        text NOT NULL REFERENCES people(id),
  channel       text NOT NULL CHECK (channel ~ '^[a-z][a-z0-9_-]*$'),
  address       text NOT NULL CHECK (btrim(address) <> ''),
  label         text,
  status        text NOT NULL DEFAULT 'active' CHECK (status IN ('active','bounced','opted_out')),
  status_reason text,
  created_at    timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS contact_points_channel_address_uniq ON contact_points(channel, lower(address));
CREATE INDEX IF NOT EXISTS contact_points_person_idx ON contact_points(person);

-- Who filed the contact point: the add-on (an importer) that named itself with
-- `soc contact --addon <name>`. NULL = no --addon given, or stored before attribution existed. Same
-- rules as `people.addon`: a CLAIM, not an authenticated identity; the REFERENCES makes a typo
-- impossible to store (the refusal lives in bin/soc.mjs#commands.contact). A run naming another
-- registered add-on re-attributes; a run naming none keeps the stored name.
ALTER TABLE contact_points ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);

-- BACKFILL: every person already stored has a contact point on their own network. One idempotent
-- statement, re-run on every `soc migrate` like the `channels` seed: once a person has a contact point
-- on their `people.network` it matches nothing, so a re-run adds no row. A person filed AFTER the
-- migrate gets theirs from `soc person` (same statement), from `bin/import.mjs` (for each person the
-- import inserts, after its contact_points leg) or from the Django admin's People add form
-- (`PeopleAdmin.save_model`, ON CONFLICT DO NOTHING through `bulk_create(ignore_conflicts=True)`),
-- by this same rule.
--   * ADDRESS is the trimmed `people.profile` when there is one, else the person's `id`. Nothing is
--     fetched or normalised.
--   * ONE contact point per (person, network), guarded by NOT EXISTS: a contact point an operator
--     already filed on that channel (`soc contact`, a restore) is left exactly as filed.
--   * COLLISIONS LOSE NOTHING: two people sharing a profile (or differing only in case) hit
--     contact_points_channel_address_uniq, and the later row (by created_at, then id) is skipped by
--     ON CONFLICT DO NOTHING.
--     That person keeps `people.network`, which this statement never touches -- a later change that
--     drops the column has to resolve such people first. `soc people --no-contact-point` lists exactly
--     them (no contact point on their own network, any status) and must print `[]` before the column is dropped.
--   * `status` stays `active`, `label` and `addon` NULL, `created_at` is the person's own.
--   * NO trigger on `people`: it would file a contact point with a fresh id before a restore's
--     contact_points leg and trip the unique index, rolling the restore back. The live paths are the console
--     command (`soc person`), the importer's post-contact_points step and the admin's add form instead. No new table or column either, so `soc export` and the importer's
--     contact_points leg need no change.
--   * The regex guard is the `channel` CHECK's own shape (`channels.name` carries the same CHECK, so
--     today it always holds); a network that could not satisfy it is skipped, never aborts a migrate.
INSERT INTO contact_points (person, channel, address, created_at)
SELECT p.id, p.network, coalesce(nullif(btrim(p.profile), ''), p.id), p.created_at
FROM people p
WHERE p.network ~ '^[a-z][a-z0-9_-]*$'
  AND NOT EXISTS (SELECT 1 FROM contact_points cp WHERE cp.person = p.id AND cp.channel = p.network)
ORDER BY p.created_at, p.id
ON CONFLICT DO NOTHING;

-- CHANNEL FOREIGN KEY: `contact_points.channel` references channels(name), the same vocabulary the
-- four `network` columns take (see the swap after the channels table). Last in the file because the
-- backfill above must have run first. Two statements, both idempotent:
--   * REGISTER what is already stored. Every channel a contact point already holds (e.g. `phone`,
--     filed while the column was free text) becomes a `channels` row, label = name, so the foreign key
--     can never fail on, or change the meaning of, stored data. DO NOTHING keeps an existing row's
--     label, the seeds' included.
--   * drop-then-add, the pattern of the four `*_network_fkey` constraints: a constraint of the target
--     name is dropped before it is re-added, so a fresh database and an upgraded one end with the same
--     constraint set.
INSERT INTO channels (name, label)
SELECT DISTINCT channel, channel FROM contact_points
ON CONFLICT (name) DO NOTHING;
ALTER TABLE contact_points DROP CONSTRAINT IF EXISTS contact_points_channel_fkey;
ALTER TABLE contact_points ADD CONSTRAINT contact_points_channel_fkey FOREIGN KEY (channel) REFERENCES channels(name);

-- UNRECORDED SENDS: a message the owner sent BY HAND that no thread header ties to a journal message
-- (`scout_mail sent-sync --unrecorded-out`, ingested by `soc unrecorded --file`). It is a flag, not
-- a record: nothing here is an interaction until the owner runs `soc unrecorded confirm <id>`, which
-- files ONE out-interaction under the same id (`mailout-<hex>`, so a later header-matched
-- `soc outbound --file` of the same message is a no-op) and sets status `filed`; `dismiss` sets
-- `dismissed`. `id` is the primary key and the ingest is `on conflict (id) do nothing`, so a re-run
-- never re-flags a dismissed or filed item. `candidate_person` is only a suggestion (the one person
-- whose contact points match a recipient); it is NULL when several persons match.
-- people, channels and contact_points are untouched.
CREATE TABLE IF NOT EXISTS unrecorded_sends (
  id               text PRIMARY KEY,
  message_id       text NOT NULL,
  to_addrs         text[] NOT NULL,
  subject          text,
  text             text,
  ts               text NOT NULL,
  candidate_person text REFERENCES people(id),
  status           text NOT NULL DEFAULT 'flagged' CHECK (status IN ('flagged','dismissed','filed')),
  created_at       timestamptz NOT NULL DEFAULT now(),
  decided_at       timestamptz
);
CREATE INDEX IF NOT EXISTS unrecorded_sends_status_idx ON unrecorded_sends(status, ts);
