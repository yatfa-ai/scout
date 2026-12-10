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
              CHECK (stage IN ('candidate','commented','connected','talking','client','dead')),
  source_url  text,
  pain        text,        -- their words about the problem, verbatim or close to it
  next_step   text,
  created_at  timestamptz NOT NULL DEFAULT now(),
  updated_at  timestamptz NOT NULL DEFAULT now()
);
CREATE UNIQUE INDEX IF NOT EXISTS leads_person_uniq ON leads(person);

-- Add-ons: the programs that do the sending and report back. One row per add-on,
-- keyed by the name the add-on passes as `soc approved --addon <name>`. The name IS
-- the key: an add-on identifies itself by it, so a surrogate id would need a second
-- lookup to answer the only question asked here ("may this caller have work?").
--
-- Identity plus one flag, and nothing else: `enabled` is the operator's central stop
-- for a misbehaving add-on, read at the one place work leaves Scout
-- (bin/soc.mjs#commands.approved). `note` is one line of operator prose about what
-- the add-on does, `disabled_reason`/`disabled_at` say why it is paused and since
-- when (written when `enabled` goes false, cleared when it goes true again).
--
-- NO credential column of any kind, by decision: an add-on's keys live with the
-- add-on, never in this database and never in git. Per-day and per-gap limits are
-- deliberately absent too -- they are the next slice, and they hang on this table as
-- columns plus a check inside commands.approved.
CREATE TABLE IF NOT EXISTS addons (
  name            text PRIMARY KEY,
  enabled         boolean NOT NULL DEFAULT true,
  note            text,        -- what this add-on does, one line, for the operator
  disabled_reason text,        -- why it is paused (written when enabled goes false)
  disabled_at     timestamptz,
  created_at      timestamptz NOT NULL DEFAULT now()
);

-- Who filed the report. Declared after `addons` because both columns reference it.
-- One nullable column per report table: `interactions.addon` on the row a report
-- creates (out for `soc sent`, in for `soc inbound`), `ledger.addon` on the send
-- log row. NULL is the honest reading twice over -- for every row written before
-- attribution existed, and for every report filed with no `--addon` (the flag is
-- optional, so the add-on that names nobody keeps working) -- and no backfill can
-- invent an identity Scout never recorded. The reference to addons(name) is what
-- makes a typo impossible to store as history; the refusal that keeps it from
-- being hit lives in bin/soc.mjs#commands.sent / #commands.inbound.
--
-- This is what makes the per-day and per-gap limits named in the block above
-- countable: `select addon, count(*) from ledger group by addon` has an answer.
-- It records a CLAIM, not an authenticated identity: an add-on states its own
-- name, exactly as on `soc approved --addon`. No credential enters this file.
ALTER TABLE interactions ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);
ALTER TABLE ledger       ADD COLUMN IF NOT EXISTS addon text REFERENCES addons(name);

-- One-time data migration: the status literal used to be Russian ("watching" in Russian).
-- Written with a Unicode escape so this file stays ASCII. Safe to repeat: it matches nothing once migrated.
ALTER TABLE people ALTER COLUMN status SET DEFAULT 'watching';
UPDATE people    SET status = 'watching' WHERE status = U&'\043d\0430\0431\043b\044e\0434\0430\0435\043c';
UPDATE questions SET status = 'watching' WHERE status = U&'\043d\0430\0431\043b\044e\0434\0430\0435\043c';
