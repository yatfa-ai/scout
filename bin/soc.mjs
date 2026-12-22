#!/usr/bin/env node
// soc — the agent console. Reads the queue, records outcomes. Publishes NOTHING to any network:
// sending happens elsewhere, and only for a draft row whose status is approved.
import fs from 'node:fs';
import path from 'node:path';
import { calendarDate, makeFlag, makeGuards } from '../lib/cli.mjs';
import { inboundId, interactionId } from '../lib/interaction-id.mjs';
import { POST_KINDS } from '../lib/posts.mjs';
import { placeholderProblem, renderTemplate, TEMPLATE_KINDS } from '../lib/template.mjs';
import { channelNames } from '../lib/channels.mjs';
import { domainOf, isFreeMailDomain } from '../lib/free-mail.mjs';

// lib/db.mjs opens a connection pool at module load and throws without a DATABASE_URL, so it is
// imported lazily, in the dispatch at the bottom, and only for a command that touches the database.
// `soc contract` and `soc help` are answered without one (NO_DATABASE below).
let db = null;
const q = (text, params) => db.q(text, params);
const one = (text, params) => db.one(text, params);
const close = () => (db ? db.close() : undefined);
const NO_DATABASE = new Set(['help', 'contract']);

const [cmd, ...rest] = process.argv.slice(2);
const flag = makeFlag(rest);
const { need, out } = makeGuards('exit');

// The per-add-on rate figure. ONE constant, read by BOTH commands.approved (which enforces the
// limits) and commands.pace (which reports them), so the number Scout acts on and the number it
// shows an add-on can never disagree.
//
// ⚠️ The clock is `drafts.sent_at` (timestamptz), reached through the out-interaction's `draft_id`.
// Not `ledger.at` and not `interactions.ts`: both are text holding a UTC-naive stamp, so a cast is
// read in the SERVER's timezone (one row holding '2026-12-10 01:50' cast to timestamptz measured
// 01:50+00 under Etc/UTC and 01:50+02 under Europe/Kyiv -- two different instants). A 24-hour
// window would be off by the server offset at its boundary and a ten-minute gap wrong by hours.
// This is also the column bare `soc pace` already reports, so the fleet figure and the per-add-on
// one are commensurable. The join is one-to-one: commands.sent mints exactly one out-interaction
// per draft (deterministic id, `on conflict do nothing`).
//
// Every figure, the elapsed minutes included, is computed by the DATABASE, so the add-on host's
// own clock never enters the decision. `mins_since_last` is NULL for an add-on that has never
// sent -- the state the gap check must skip rather than treat as zero.
const ADDON_PACE_SQL = `
  select count(*) filter (where d.sent_at > now() - interval '24 hours')::int as sent_24h,
         max(d.sent_at) as last_sent_at,
         floor(extract(epoch from (now() - max(d.sent_at))) / 60)::int as mins_since_last
    from drafts d
    join interactions i on i.draft_id = d.id and i.direction = 'out'
   where i.addon = $1`;

// The per-CAMPAIGN rate figure: one row per campaign that has sent at least once, grouped by
// `drafts.campaign_id`. ONE constant, read by BOTH commands.approved (whose windowed trim enforces
// the campaign's `daily_cap` / `min_gap_min` against it) and commands.pace (`soc pace --campaign
// <id>`, which reports it), so the figure a campaign is held to and the figure an add-on can read
// are one query. Same clock and same reasoning as ADDON_PACE_SQL above: `drafts.sent_at`, never a
// text stamp, and every figure computed by the database. Every send of the campaign's drafts
// counts, whoever reported it -- the campaign's policy is about the campaign, not about a caller.
//
// A campaign that has never sent has NO row here. commands.approved reads that as `coalesce(
// sent_24h, 0)` and a skipped gap; commands.pace turns it into `sent_24h: 0` with null for the
// other two. `last_sent_at` is not read by the hand-out (it selects its keys explicitly) and rides
// along for the report. `first_sent_at` is read ONLY by the hand-out (the campaign's ramp clock:
// `campaigns.ramp_days` counts 24-hour steps from it, see CAMPAIGN_EFFECTIVE_CAP_SQL) and
// `commands.pace` does not print it.
const CAMPAIGN_PACE_SQL = `select campaign_id,
         count(*) filter (where sent_at > now() - interval '24 hours')::int as sent_24h,
         max(sent_at) as last_sent_at,
         min(sent_at) as first_sent_at,
         floor(extract(epoch from (now() - max(sent_at))) / 60)::int as mins_since_last
    from drafts
   where status = 'sent' and campaign_id is not null
   group by campaign_id`;

// The campaign's EFFECTIVE daily cap: the figure `commands.approved` trims the hand-out on and
// `commands.pace --campaign` reports, written once so the two cannot drift. A fragment, not a
// query: it reads `c.daily_cap`, `c.ramp_days` (the campaigns row) and `p.first_sent_at`
// (CAMPAIGN_PACE_SQL, left-joined as `p`, so a campaign that never sent has no `p` row), and has no
// alias -- each caller names it.
//
// THE RAMP (campaigns.ramp_days; NULL = no ramp, and a ramp does nothing while daily_cap is NULL,
// because NULL stays NULL through the arithmetic). ramp_day counts 24-hour steps of the DB clock
// from the campaign's first send; a never-sent campaign (no row in p) is on day 1. The cap is
// ceil(daily_cap * least(ramp_day, ramp_days) / ramp_days), in bigint integer arithmetic:
// (a * b + n - 1) / n. daily_cap = 0 stays 0. The result is bigint on a ramped campaign, so a
// caller that returns it to node-postgres casts it `::int` (a bigint would arrive as a string).
const CAMPAIGN_EFFECTIVE_CAP_SQL = `case when c.ramp_days is null then c.daily_cap
                                     else (c.daily_cap::bigint
                                           * least(greatest(1, coalesce(floor(extract(epoch from (now() - p.first_sent_at)) / 86400)::int + 1, 1)),
                                                   c.ramp_days)
                                           + c.ramp_days - 1) / c.ramp_days
                                end`;

// The campaign's SEND WINDOW: WHEN it may be handed out, a boolean SQL fragment shared by
// commands.approved (the hand-out's `where`) and commands.pace (`soc pace --campaign`'s
// `send_window_open`), so the rule a campaign is held to and the answer an add-on can read are one
// expression. Like CAMPAIGN_EFFECTIVE_CAP_SQL it reads the campaigns row as `c` and has no alias.
//
// THE ZONE IS DATA. A campaign with no `send_tz` has no window: the fragment is true, and so it is
// for a campaign-less draft (the left join leaves `c.send_tz` NULL). No global default exists.
// With a zone, the clock is the DATABASE's `now()` read in that zone (`now() at time zone
// c.send_tz`, a local timestamp), never the add-on host's clock, so two campaigns in different
// zones are judged against the same instant.
//   * HOURS: the local hour is in [send_from_hour, send_until_hour) -- until is EXCLUSIVE, so 9-17
//     is open at 16:59 and shut at 17:00, and `send_until_hour = 24` runs to midnight. A window does
//     not wrap midnight. A NULL bound reads as the day's own edge (0 / 24); `soc campaign` writes
//     both or neither, so this only matters for a row written some other way.
//   * DAYS: the local ISO weekday (1 = Monday) mapped to its three-letter name is in `send_days`;
//     NULL days = every day, an empty array = no day. The weekday is the CAMPAIGN-local one, which
//     is not the UTC one for part of every day.
// Both rules apply when both are set. Nothing is written by a withheld hand-out.
const CAMPAIGN_SEND_WINDOW_SQL = `(c.send_tz is null
                                   or ((extract(hour from now() at time zone c.send_tz) >= coalesce(c.send_from_hour, 0)
                                        and extract(hour from now() at time zone c.send_tz) < coalesce(c.send_until_hour, 24))
                                       and (c.send_days is null
                                            or (array['mon','tue','wed','thu','fri','sat','sun'])[extract(isodow from now() at time zone c.send_tz)::int] = any(c.send_days))))`;

// The RECIPIENT'S local hour, for `soc funnel` only (a READ; the hand-out above is unchanged and
// still judges a campaign's window in the CAMPAIGN's own zone). `people.timezone` is unvalidated
// when written by bin/import.mjs, and `at time zone <unknown name>` RAISES, so the zone is tested
// against pg_timezone_names inside a CASE and the conversion is never evaluated for an unknown
// name: the hour is then NULL. The clock is the database now(). Expects the alias `p` (people).
const RECIPIENT_LOCAL_HOUR_SQL = `(case when exists (select 1 from pg_timezone_names z where z.name = p.timezone)
                                        then extract(hour from now() at time zone p.timezone)::int end)`;

// RECIPIENT_HELD_DRAFT_SQL: the one fragment that decides "an approved draft is HELD for the
// recipient". True when the draft's campaign (`c`, joined through drafts.campaign_id) has BOTH
// send_from_hour and send_until_hour and the recipient's local hour (RECIPIENT_LOCAL_HOUR_SQL, so
// a valid zone is required) is OUTSIDE [send_from_hour, send_until_hour), until EXCLUSIVE as in
// CAMPAIGN_SEND_WINDOW_SQL. send_days is NOT applied. A draft with no campaign, a campaign without
// both hours, or an unknown zone is never held (no global default). Expects aliases `p` and `c`.
// If a per-person working-hours band is ever wanted, only this fragment changes.
const RECIPIENT_HELD_DRAFT_SQL = `(c.send_from_hour is not null and c.send_until_hour is not null
                                   and ${RECIPIENT_LOCAL_HOUR_SQL} is not null
                                   and not (${RECIPIENT_LOCAL_HOUR_SQL} >= c.send_from_hour
                                            and ${RECIPIENT_LOCAL_HOUR_SQL} < c.send_until_hour))`;

// A limit flag on `soc addon`: `--daily-cap 20`, `--min-gap-min 10`, or the literal `none` to
// clear one. THREE answers, because the column carries three states:
//   undefined -> the flag was not given: leave whatever is stored ALONE. This is the scout-41 trap
//                that `--enabled` already avoids, and here the field that would reset is the
//                operator's own ceiling, so `soc addon --name x --note "..."` must not lift it.
//   null      -> `none`: clear this limit (back to "no limit of this kind").
//   n         -> the new ceiling.
// ⚠️ `rest.includes` and not `flag(name)` alone: lib/cli.mjs#makeFlag returns undefined for a
// TRAILING flag, so the naive form makes `--daily-cap` with its value missing look exactly like
// the flag being absent -- i.e. a typo would silently leave the old cap in place. Asking whether
// the token is present and then insisting on a value makes that a usage refusal (exit 2), the
// shape commands.approved and commands.sent already use for `--addon`.
const limitFlag = name => {
  if (!rest.includes('--' + name)) return undefined;
  const v = need(flag(name), `--${name} <n> or none`);
  if (v === 'none') return null;
  if (!/^\d+$/.test(v)) {
    console.error(`--${name} "${v}": expected a non-negative whole number, or none`);
    process.exit(2);
  }
  return Number(v);
};

// The three SEND-WINDOW flags of `soc campaign` (schema.sql, `campaigns.send_tz` and its three
// siblings). Each has limitFlag's three answers -- undefined (flag absent: leave the stored value
// alone), null (`none`: clear it) or a value -- and every malformed value is a usage refusal
// (exit 2) BEFORE anything is written. `rest.includes` first, for the reason limitFlag states: a
// TRAILING flag must not read as an absent one.
const SEND_DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];

// `--send-hours <from>-<until>|none`: whole local hours, from 0..23 and until 1..24, from < until.
// The window does not wrap midnight, and `until` is exclusive (9-17 is open until 16:59).
const sendHoursFlag = () => {
  if (!rest.includes('--send-hours')) return undefined;
  const v = need(flag('send-hours'), '--send-hours <from>-<until> or none');
  if (v === 'none') return null;
  const m = /^(\d{1,2})-(\d{1,2})$/.exec(v);
  const from = m ? Number(m[1]) : NaN;
  const until = m ? Number(m[2]) : NaN;
  if (!m || from > 23 || until < 1 || until > 24 || from >= until) {
    console.error(`--send-hours "${v}": expected <from>-<until> in whole hours (from 0-23, until 1-24, from before until, no wrap past midnight), e.g. 9-17, or none`);
    process.exit(2);
  }
  return { from, until };
};

// `--send-days <list|range>|none`: day names mon..sun, as a comma list (mon,wed,fri), a range
// (mon-fri; fri-mon wraps through the weekend) or a mix (mon-wed,sat). Stored deduplicated, in week
// order, so the same set always reads the same.
const sendDaysFlag = () => {
  if (!rest.includes('--send-days')) return undefined;
  const v = need(flag('send-days'), '--send-days <list|range> or none');
  if (v === 'none') return null;
  const picked = new Set();
  for (const raw of v.split(',')) {
    const part = raw.trim().toLowerCase();
    const ends = part.split('-');
    const idx = ends.map(d => SEND_DAYS.indexOf(d));
    if (ends.length > 2 || idx.some(i => i < 0)) {
      console.error(`--send-days "${v}": "${raw}" is not a day: expected names from ${SEND_DAYS.join(', ')} as a list (mon,wed), a range (mon-fri) or none`);
      process.exit(2);
    }
    for (let i = idx[0]; ; i = (i + 1) % 7) {
      picked.add(SEND_DAYS[i]);
      if (i === idx[idx.length - 1]) break;
    }
  }
  return SEND_DAYS.filter(d => picked.has(d));
};

// The add-on contract's version, the integer in the title of docs/add-ons.md ("version 1").
const CONTRACT_VERSION = 1;

// `soc contact` vocabularies (schema.sql, contact_points): the channel is a lowercase token that must
// also be a row of `channels` (checked in commands.contact against lib/channels.mjs#channelNames, the
// table's own rows rather than a list here), the status one of three. The token shape is checked here
// before any query so a bad value is exit 2, not a CHECK error.
const CONTACT_CHANNEL = /^[a-z][a-z0-9_-]*$/;
const CONTACT_STATUSES = ['active', 'bounced', 'opted_out'];

// THE KEYS OF A `soc approved` ROW, in order. ONE constant, read by the SELECT in commands.approved
// (both its inner and outer select lists), by `soc help`'s approved line and by `soc contract`, so
// the list an add-on is told about cannot disagree with the rows it receives. Adding a key means
// appending it here at the END (docs/add-ons.md, "What the version number is"); every key must be a
// column of `drafts`.
const HANDOUT_KEYS = ['id', 'network', 'kind', 'target_person', 'target_url', 'target_note', 'body', 'campaign_id'];

// THE CONTRACT'S FLAG TABLE, checked once before a contract command runs.
//
// lib/cli.mjs#makeFlag is a LOOKUP (`rest.indexOf('--' + name)`) and never looks at any other
// token, so before this check a flag NAME nobody read was the same as no flag at all: `soc approved
// --addonn runner-a` handed out the queue at exit 0 with a PAUSED add-on, and `soc sent <id> --url …
// --addonn runner-a` stored the send with `ledger.addon` NULL, counted against no add-on's cap. A
// misspelled VALUE was already refused (exit 3, unregistered), so the asymmetry was the defect: the
// name was unchecked and the value was not.
//
// The eight commands below are the add-on contract (docs/add-ons.md, its `contract:commands`
// table). Each accepts exactly the flags its `soc help` line names, in that line's order, and
// test/soc-unknown-flag.test.mjs reads BOTH and compares them, so this table cannot drift from the
// help an add-on author reads. Everything else `soc help` lists -- filing and editing drafts,
// campaigns, the operator's queue, question, person, export, migrate, help -- stays lenient: that
// is the operator's console, not the contract, and out of this check's scope.
//
// EVERY FLAG IN THE TABLE TAKES A VALUE. There is no boolean among them (`--enabled` is spelled
// `--enabled true|false`), and that is what makes the walk below sound: the token after an accepted
// flag is that flag's VALUE whatever it looks like, so `--reason "--addonn"` is a reason and
// `--text "--not-a-flag"` is a text. Any other token beginning `--` is unknown, and an unknown flag
// is a usage refusal -- exit 2, the code every other malformed call in this file already uses: one
// line on stderr naming the flag and the flags the command does accept, NOTHING on stdout, no
// database access and nothing written. The check runs in the dispatch below, before the command
// function, so it can only ever refuse.
const CONTRACT_FLAGS = {
  approved: ['--addon'],
  show: [],
  pace: ['--network', '--addon', '--campaign'],
  sent: ['--url', '--outcome', '--addon'],
  failed: ['--reason', '--addon'],
  inbound: ['--network', '--text', '--id', '--person', '--address', '--url', '--reply-to', '--draft', '--kind', '--ts', '--note', '--file', '--addon'],
  addon: ['--name', '--note', '--enabled', '--reason', '--daily-cap', '--min-gap-min'],
  addons: [],
};

// The one-line usage refusal for an unknown flag on a contract command, or null when the call
// carries none. A token that follows an accepted flag is consumed as that flag's value and is never
// inspected itself; a positional token (a draft id) is not a flag and is skipped.
function unknownFlagMessage(name) {
  // `contract` is not one of the eight (it describes them) but takes no flags either.
  if (name !== 'contract' && !Object.hasOwn(CONTRACT_FLAGS, name)) return null;   // not a contract command: stay lenient
  const accepted = name === 'contract' ? [] : CONTRACT_FLAGS[name];
  for (let i = 0; i < rest.length; i++) {
    if (accepted.includes(rest[i])) { i += 1; continue; }  // the flag, then its value
    if (rest[i].startsWith('--')) {
      return `unknown flag ${rest[i]} for ${name}; accepted: ${accepted.length ? accepted.join(' ') : 'none'}`;
    }
  }
  return null;
}

// ---- soc post / soc posts: the parts the two commands share ------------------------------------
//
// `posts` (schema.sql) is storage only. The kind vocabulary is the table's own (post, comment,
// repost) and is NOT drafts' or templates': the CHECK in schema.sql and this list are the two
// places to edit to widen it (the list lives in lib/posts.mjs, which bin/import.mjs reads too).
// An ISO 8601 date or date-time is checked HERE, before any query, so a typo is a usage refusal
// (exit 2) and never a raw database error at exit 1. A value with no zone is read as UTC, so the
// result does not depend on the database session's timezone; a date alone is midnight UTC. The
// calendar is checked too (2026-02-30 is refused, not rolled into March).
const ISO_8601 = /^(\d{4})-(\d{2})-(\d{2})(?:[T ](\d{2}):(\d{2})(?::(\d{2})(?:[.](\d{1,9}))?)?)?(Z|[+-]\d{2}(?::?\d{2})?)?$/i;
function parseIso8601(v) {
  const m = ISO_8601.exec(v);
  if (!m) return null;
  const [, y, mo, d, h = '0', mi = '0', s = '0'] = m;
  if (m[4] === undefined && m[8] !== undefined) return null;      // a zone needs a time
  const probe = new Date(Date.UTC(+y, +mo - 1, +d, +h, +mi, +s));
  if (probe.getUTCFullYear() !== +y || probe.getUTCMonth() !== +mo - 1 || probe.getUTCDate() !== +d
      || +h > 23 || +mi > 59 || +s > 59) return null;
  let zone = 'Z';
  if (m[8] !== undefined && m[8].toUpperCase() !== 'Z') {
    const z = /^([+-])(\d{2}):?(\d{2})?$/.exec(m[8]);
    if (!z || +z[2] > 23 || +(z[3] ?? 0) > 59) return null;
    zone = `${z[1]}${z[2]}:${z[3] ?? '00'}`;
  }
  const frac = m[7] ? '.' + m[7] : '';
  return `${y}-${mo}-${d}T${h.padStart(2, '0')}:${mi.padStart(2, '0')}:${s.padStart(2, '0')}${frac}${zone}`;
}

// A flag that must carry a value when present. `rest.includes` and not `flag()` alone: makeFlag
// returns undefined for a trailing flag, which would make a valueless flag look absent.
const optionalValue = (name, what) => (rest.includes('--' + name) ? need(flag(name), `--${name} ${what}`) : null);
const usage = msg => { console.error(msg); process.exit(2); };

// A non-negative whole number that fits the `integer` column, or a usage refusal naming the flag.
const countFlag = name => {
  const v = optionalValue(name, '<n>');
  if (v === null) return null;
  if (!/^\d{1,10}$/.test(v) || Number(v) > 2147483647) usage(`--${name} "${v}": expected a non-negative whole number`);
  return Number(v);
};

// The lead stages of schema.sql `leads_stage_check`; test/soc-leads.test.mjs pins this list to the
// constraint's definition in the database.
const LEAD_STAGES = ['candidate', 'commented', 'invited', 'connected', 'talking', 'client', 'dead', 'deferred'];

// The blockers `soc funnel` can name, in the order its counts are listed (the precedence table in the
// comment above `funnel`; waiting_on_them is one value, placed where the table first yields it).
const FUNNEL_BLOCKERS = ['dead_end', 'none', 'deferred', 'suppressed', 'waiting_on_them', 'not_researched', 'no_timezone',
  'draft_unfinished', 'waiting_for_approval', 'waiting_for_recipient_hours', 'approved_not_sent', 'needs_reply', 'no_text'];

const isoFlag = name => {
  const v = optionalValue(name, '<ISO 8601>');
  if (v === null) return null;
  const iso = parseIso8601(v);
  if (iso === null) usage(`--${name} "${v}": expected an ISO 8601 date or date-time, e.g. 2026-12-01 or 2026-12-01T09:30:00Z`);
  return iso;
};

const kindFlag = required => {
  const v = required ? need(flag('kind'), '--kind post|comment|repost') : optionalValue('kind', 'post|comment|repost');
  if (v !== null && !POST_KINDS.includes(v)) usage(`--kind "${v}": expected ${POST_KINDS.join(', ')}`);
  return v;
};

// ---- soc person: the research flags ---------------------------------------------------------------
//
// `--timezone` must be an IANA zone name. Node's Intl.DateTimeFormat throws RangeError on a zone it
// does not know, and (newer Node) also ACCEPTS a numeric offset such as +03:00, which is not a zone
// name, so the shape check refuses those first. The value is stored as typed, not canonicalised.
function timezoneFlag() {
  const v = optionalValue('timezone', '<IANA name>');
  if (v === null) return null;
  if (/^[+-]/.test(v) || /^\d/.test(v)) usage(`--timezone "${v}": expected an IANA zone name such as Europe/Berlin, not a numeric offset`);
  try { new Intl.DateTimeFormat('en', { timeZone: v }); }
  catch { usage(`--timezone "${v}": not a known IANA zone name (e.g. Europe/Berlin)`); }
  return v;
}

function jobHuntingFlag() {
  const v = optionalValue('job-hunting', 'true|false');
  if (v === null) return null;
  if (v !== 'true' && v !== 'false') usage(`--job-hunting "${v}": expected true or false`);
  return v === 'true';
}

// ---- soc inbound: the parts the single report and the --file batch share ------------------------
//
// The default id of a reply is derived in lib/interaction-id.mjs (`inboundId`), used by both doors,
// so the same report filed by flags and by file lands on the SAME id and the second is a no-op. The id
// is `<net2>-in-<ts digits>-<digest>`; bin/import.mjs derives the same one for an operator-written row.

// The default `ts`: the current UTC minute.
const currentMinute = () => new Date().toISOString().slice(0, 16).replace('T', ' ');

// The one INSERT of a reply (the caller appends `returning id`), shared by both doors.
//
// `campaign_id` is the parent's, read in the same statement: a reply that names what it answers
// (in_reply_to $7, however it was named -- --reply-to, --draft or a file's keys) lands in that
// out-interaction's campaign, and one that names nothing, or a parent with no campaign, writes
// NULL. No new flag: the campaign is never typed on a report, only inherited.
const INBOUND_INSERT = `insert into interactions (id, ts, network, direction, kind, person, post_url, in_reply_to, text, note, addon, campaign_id)
             values ($1,$2,$3,'in',$4,$5,$6,$7,$8,$9,$10,(select p.campaign_id from interactions p where p.id = $7::text))
             on conflict (id) do nothing`;

// A line of an inbound --file uses the per-report flag names without dashes, `reply-to` spelled
// `reply_to`. `addon` is not one of them: one call, one reporter, and that is the --addon flag.
const INBOUND_LINE_KEYS = ['network', 'text', 'id', 'person', 'address', 'url', 'reply_to', 'draft', 'kind', 'ts', 'note'];

// `--draft <id>` / a line's `draft`: "this reply answers draft <id>". It is only a way to NAME the
// out-interaction `--reply-to` takes: the draft id is resolved to that interaction's id, and the
// resolved id is used exactly where --reply-to is used (the row's in_reply_to, and the inboundId
// derivation input), so `--draft 7` and `--reply-to <that id>` are ONE row and a retry stays a no-op.
// The inbound row's own draft_id stays NULL: ADDON_PACE_SQL and the admin read draft_id with
// `direction = 'out'` filters, and an in-interaction carrying one would be a second claim on the draft.
// A draft id is a bigserial: digits only, at most 18 of them, so it always fits a bigint.
const DRAFT_ID_SHAPE = /^[0-9]{1,18}$/;
const normalizeDraftId = v => String(BigInt(v));

// Resolves a set of draft ids to the out-interaction id each one names, with ONE select on `client`
// (the pool, or the transaction's connection). commands.sent mints one out-interaction per draft; if
// there were ever more, the earliest (ts, id) is taken. Returns { missing: [ids with no draft],
// unsent: [ids with a draft and no out-interaction], map: Map(id -> interaction id) }.
async function resolveDraftReplies(client, ids) {
  const found = (await client.query(
    `select d.id::text as draft_id,
            (select i.id from interactions i where i.draft_id = d.id and i.direction = 'out'
              order by i.ts, i.id limit 1) as out_id
       from drafts d where d.id = any($1::bigint[])`, [ids])).rows;
  const byId = new Map(found.map(r => [r.draft_id, r.out_id]));
  return {
    missing: ids.filter(id => !byId.has(id)),
    unsent: ids.filter(id => byId.has(id) && byId.get(id) === null),
    map: byId,
  };
}

// The three writes that make a draft `sent`, shared by `soc sent` and `soc mail-sent` so the two cannot
// drift: the drafts update, the ledger row and the out-interaction (`on conflict (id) do nothing`).
// `cli` is the caller's transaction connection and `d` the draft row it already locked `for update`;
// the status guard and the retry check stay with the caller, which knows what a repeat means for it.
// `sentAt` is the moment the message went out as a Date, and BOTH `drafts.sent_at` and the minute stamp
// (ledger.at, the interaction's ts and its id date) are taken from it. `null` means "now": `drafts.sent_at`
// is then the database's now() and the stamp the process clock, exactly what `soc sent` has always
// written. `id` is the draft id as the caller spelled it (default: the row's own), kept so `soc sent`'s
// interaction id stays byte-identical. Returns the interaction id.
async function recordSent(cli, d, { id = d.id, url, sentAt, outcome, addon }) {
  await cli.query(`update drafts set status = 'sent', sent_at = coalesce($3::timestamptz, now()), sent_url = $2 where id = $1`,
    [id, url, sentAt === null ? null : sentAt.toISOString()]);
  const stamp = (sentAt ?? new Date()).toISOString().slice(0, 16).replace('T', ' ');
  await cli.query(`insert into ledger (at, network, topic, url, outcome, addon) values ($1,$2,$3,$4,$5,$6)`,
    [stamp, d.network, (d.target_note || d.body).slice(0, 140), url, outcome, addon]);
  const iid = `${d.network.slice(0, 2)}-${stamp.slice(0, 10).replaceAll('-', '')}-d${id}`;
  // `campaign_id` is the draft's own (`d` is the locked row), written in this statement so the out row
  // names its campaign without a join through `draft_id`; NULL for a draft filed before campaigns existed.
  await cli.query(`insert into interactions (id, ts, network, direction, kind, person, post_url, parent_url, text, draft_id, addon, campaign_id)
           values ($1,$2,$3,'out',$4,$5,$6,$7,$8,$9,$10,$11) on conflict (id) do nothing`,
    [iid, stamp, d.network, d.kind, d.target_person, url, d.target_url, d.body, id, addon, d.campaign_id ?? null]);
  return iid;
}

// `soc mail-sent`: the sent_url of a message scout_mail sent, `mid:` + its Message-ID with the angle
// brackets stripped (RFC 2392 message-id URL). A convention chosen here; change it in this one line.
// The journal's `sent_at` is exactly YYYY-MM-DDTHH:MM:SSZ (scout_mail's format_sent_at); anything else,
// or a date that does not exist (Feb 30), is null.
const mailSentUrl = messageId => 'mid:' + messageId.trim().replace(/^<|>$/g, '');
function parseMailSentAt(v) {
  if (typeof v !== 'string' || !/^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$/.test(v)) return null;
  const t = new Date(v);
  return Number.isNaN(t.getTime()) || t.toISOString().slice(0, 19) + 'Z' !== v ? null : t;
}

// `--address <a>` / a line's `address`: "this reply came from <a> on the report's network". It is only
// a way to NAME the person `--person` takes: the (network, address) pair is resolved through
// `contact_points` (one person per (channel, lower(address)), so at most one row), and the resolved
// id is used exactly where --person is used -- the row's `person` and the inboundId derivation input
// -- so `--address a@x` and `--person <that id>` are ONE row and a retry stays a no-op. A contact
// point's status (bounced, opted_out) only gates sending, so it still resolves. Scout never invents
// a person from a mailbox: an address with no contact point is exit 3 and nothing is written.
// resolveAddressPersons resolves [{ network, address }] pairs with ONE select on `client`; it returns
// Map(addressKey -> person id or null), keyed by the pair exactly as given.
const addressKey = (network, address) => `${network}\0${address}`;
async function resolveAddressPersons(client, pairs) {
  const rows = (await client.query(
    `select t.n, t.a, (select cp.person from contact_points cp
                        where cp.channel = t.n and lower(cp.address) = lower(t.a)) as person
       from unnest($1::text[], $2::text[]) as t(n, a)`,
    [pairs.map(p => p.network), pairs.map(p => p.address)])).rows;
  return new Map(rows.map(r => [addressKey(r.n, r.a), r.person]));
}
const INBOUND_PER_REPORT_FLAGS = CONTRACT_FLAGS.inbound.filter(f => f !== '--file' && f !== '--addon');

// The whole file, parsed and checked, BEFORE the first statement: every non-blank line is a JSON
// object with only known keys, string values, and a non-empty `network` and `text` (and `id`, when
// given). Returns [{ line, ... }] with the 1-based physical line number; the first failure is a usage
// refusal (exit 2, one line on stderr naming the line), so a bad file writes nothing.
function parseInboundFile(raw) {
  const refuse = (n, msg) => { console.error(`--file line ${n}: ${msg}`); process.exit(2); };
  const reports = [];
  raw.replace(/^\uFEFF/, '').split(/\r?\n/).forEach((text, i) => {
    const n = i + 1;
    if (!text.trim()) return;                    // blank lines (a trailing newline included) are skipped
    let obj;
    try { obj = JSON.parse(text); } catch (e) { refuse(n, `not valid JSON (${e.message})`); }
    if (obj === null || typeof obj !== 'object' || Array.isArray(obj)) refuse(n, 'expected a JSON object');
    for (const [k, v] of Object.entries(obj)) {
      if (k === 'addon') refuse(n, 'a line cannot carry "addon": one call, one reporter -- pass --addon <name> on the command');
      if (!INBOUND_LINE_KEYS.includes(k)) refuse(n, `unknown key "${k}"; accepted: ${INBOUND_LINE_KEYS.join(' ')}`);
      if (typeof v !== 'string') refuse(n, `"${k}" must be a string, got ${JSON.stringify(v)}`);
    }
    for (const k of ['network', 'text', 'id']) {
      if (Object.hasOwn(obj, k) && obj[k] === '') refuse(n, `"${k}" must not be empty`);
    }
    if (Object.hasOwn(obj, 'address')) {
      if (obj.address.trim() === '') refuse(n, '"address" must not be empty');
      if (Object.hasOwn(obj, 'person')) refuse(n, '"person" and "address" both name who the reply is from: give one');
    }
    if (Object.hasOwn(obj, 'draft')) {
      if (Object.hasOwn(obj, 'reply_to')) refuse(n, '"draft" and "reply_to" both name what the reply answers: give one');
      if (!DRAFT_ID_SHAPE.test(obj.draft)) refuse(n, `"draft" must be a draft id (digits), got ${JSON.stringify(obj.draft)}`);
      obj.draft = normalizeDraftId(obj.draft);
    }
    for (const k of ['network', 'text']) {
      if (!Object.hasOwn(obj, k)) refuse(n, `"${k}" is required`);
    }
    reports.push({ line: n, ...obj });
  });
  return reports;
}

// soc inbound --file <path|-> [--addon <name>]: the JSONL batch. Everything is validated first (see
// parseInboundFile) and the add-on resolved (exit 3 when unregistered) before the first statement;
// then every report is written in ONE transaction, each `on conflict (id) do nothing`, so a database
// refusal rolls the whole file back and the retry of a whole file answers `inserted: 0`.
// ⚠️ Inside the transaction every statement goes through the dedicated `cli`, never q()/one(), which
// run on another pooled connection and would wrap nothing (the frame commands.sent uses).
async function inboundBatch() {
  const refuse = msg => { console.error(msg); process.exit(2); };
  const file = flag('file');
  if (file == null || file === '') refuse('required: --file <path|->');
  const clash = rest.filter(t => INBOUND_PER_REPORT_FLAGS.includes(t));
  if (clash.length) refuse(`--file cannot be combined with ${clash[0]}: each line of the file carries its own report (only --addon applies to every line)`);
  const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;

  let raw;
  try { raw = fs.readFileSync(file === '-' ? 0 : file, 'utf8'); }
  catch (e) { refuse(`--file ${file === '-' ? '(stdin)' : file}: ${e.message}`); }
  const reports = parseInboundFile(raw);

  if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
    console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
    process.exit(3);
  }
  if (!reports.length) return out({ count: 0, inserted: 0, results: [] });

  // Every distinct draft id the file names, resolved with ONE select before `begin`, so a draft that
  // does not exist or was never sent is exit 3 with nothing written and the file stays all-or-nothing.
  const draftIds = [...new Set(reports.filter(r => r.draft !== undefined).map(r => r.draft))];
  let draftReplies = new Map();
  if (draftIds.length) {
    const res = await resolveDraftReplies(db.pool, draftIds);
    const bad = reports.find(r => r.draft !== undefined && (res.missing.includes(r.draft) || res.unsent.includes(r.draft)));
    if (bad) {
      console.error(res.missing.includes(bad.draft)
        ? `--file line ${bad.line}: no such draft ${bad.draft} (nothing was written)`
        : `--file line ${bad.line}: draft ${bad.draft} has no out-interaction: it was never reported sent (nothing was written)`);
      process.exit(3);
    }
    draftReplies = res.map;
  }

  // Every distinct (network, address) the file names, resolved with ONE select before `begin`, so an
  // address with no contact point is exit 3 with nothing written and the file stays all-or-nothing.
  const addressPairs = [...new Map(reports.filter(r => r.address !== undefined)
    .map(r => [addressKey(r.network, r.address), { network: r.network, address: r.address }])).values()];
  let addressPersons = new Map();
  if (addressPairs.length) {
    addressPersons = await resolveAddressPersons(db.pool, addressPairs);
    const bad = reports.find(r => r.address !== undefined && addressPersons.get(addressKey(r.network, r.address)) == null);
    if (bad) {
      console.error(`--file line ${bad.line}: no contact point for ${bad.network} address ${JSON.stringify(bad.address)} (nothing was written)`);
      process.exit(3);
    }
  }

  const defaultTs = currentMinute();               // once per run: every line without a ts shares it
  const results = [];
  const cli = await db.pool.connect();
  let line = null;
  try {
    await cli.query('begin');
    for (const r of reports) {
      line = r.line;
      const ts = r.ts ?? defaultTs;
      const kind = r.kind ?? 'reply';
      const person = r.address !== undefined ? addressPersons.get(addressKey(r.network, r.address)) : (r.person ?? null);
      const url = r.url ?? null;
      const replyTo = r.draft !== undefined ? draftReplies.get(r.draft) : (r.reply_to ?? null);
      const id = r.id ?? inboundId({ network: r.network, ts, kind, person, url, replyTo, text: r.text });
      const res = await cli.query(`${INBOUND_INSERT} returning id`,
        [id, ts, r.network, kind, person, url, replyTo, r.text, r.note ?? null, addon]);
      results.push({ id, inserted: res.rows.length === 1 });
    }
    await cli.query('commit');
  } catch (e) {
    await cli.query('rollback').catch(() => {});   // the connection may already be gone; the error below is the one to report
    throw new Error(line === null ? e.message : `--file line ${line}: ${e.message} (nothing was written)`);
  } finally {
    cli.release();
  }
  out({ count: results.length, inserted: results.filter(r => r.inserted).length, results });
}

// A real minute stamp, `YYYY-MM-DD HH:MM` or with a `T`, as the space form; null for anything else (an
// approximate `~` stamp, a date that does not exist). Shared by `soc outbound` and its --file batch:
// HAND_SENT_SINCE_STAGE counts only a stamp that passes this, so a row written with another is a
// row the funnel silently ignores.
function realMinuteStamp(raw) {
  const m = /^(\d{4})-(\d{2})-(\d{2})[ T](\d{2}):(\d{2})$/.exec(raw);
  const probe = m && new Date(Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5]));
  if (!m || probe.getUTCFullYear() !== +m[1] || probe.getUTCMonth() !== +m[2] - 1
      || probe.getUTCDate() !== +m[3] || probe.getUTCHours() !== +m[4] || probe.getUTCMinutes() !== +m[5]) return null;
  return `${m[1]}-${m[2]}-${m[3]} ${m[4]}:${m[5]}`;
}

// soc outbound --file <path|->: the JSONL batch of hand-sent messages, the producer's door
// (`scout_mail sent-sync --hand-out` writes the file). A line is the flag names without dashes:
// network and text, exactly one of person|address, and optionally ts, kind, url, note, id. There is
// no campaign and no draft: an out interaction filed by hand has no draft_id by contract, and which
// campaign it belongs to stays the operator's call at the console. Nor an add-on: `soc outbound`
// records addon NULL deliberately, and the producer's `mailout-` id prefix names the source.
//
// Validation is in layers, all before the first statement, so a refusal writes nothing:
//   * the file's shape (JSON objects, known keys, string values, a real minute `ts`, a kind of
//     TEMPLATE_KINDS, exactly one of person|address) is a usage refusal, exit 2, naming the line;
//   * the state (a network that is not a `channels` row, a person that does not exist, an address with
//     no contact point) is exit 3, naming the line -- the all-or-nothing refusal `soc inbound --file`
//     gives a draft it cannot resolve.
// Then every line is written in ONE transaction, each `on conflict (id) do nothing`, so a database
// refusal rolls the whole file back and a retry of a whole file answers `inserted: 0`.
// Stays out of CONTRACT_FLAGS: contract_version is untouched.
const OUTBOUND_LINE_KEYS = ['network', 'text', 'person', 'address', 'ts', 'kind', 'url', 'note', 'id'];
const OUTBOUND_PER_REPORT_FLAGS = ['--network', '--text', '--person', '--address', '--kind', '--ts', '--url', '--note', '--campaign', '--id'];

function parseOutboundFile(raw) {
  const refuse = (n, msg) => { console.error(`--file line ${n}: ${msg}`); process.exit(2); };
  const lines = [];
  raw.replace(/^\uFEFF/, '').split(/\r?\n/).forEach((text, i) => {
    const n = i + 1;
    if (!text.trim()) return;
    let obj;
    try { obj = JSON.parse(text); } catch (e) { refuse(n, `not valid JSON (${e.message})`); }
    if (obj === null || typeof obj !== 'object' || Array.isArray(obj)) refuse(n, 'expected a JSON object');
    for (const [k, v] of Object.entries(obj)) {
      if (k === 'campaign' || k === 'draft' || k === 'addon') {
        refuse(n, `"${k}" is not accepted in a batch: a hand-sent message carries no ${k} (file one with a flag-form soc outbound to attribute it)`);
      }
      if (!OUTBOUND_LINE_KEYS.includes(k)) refuse(n, `unknown key "${k}"; accepted: ${OUTBOUND_LINE_KEYS.join(' ')}`);
      if (typeof v !== 'string') refuse(n, `"${k}" must be a string, got ${JSON.stringify(v)}`);
    }
    for (const k of ['network', 'text']) {
      if (!Object.hasOwn(obj, k)) refuse(n, `"${k}" is required`);
    }
    for (const k of ['network', 'text', 'id', 'person']) {
      if (Object.hasOwn(obj, k) && obj[k] === '') refuse(n, `"${k}" must not be empty`);
    }
    if (Object.hasOwn(obj, 'address') && obj.address.trim() === '') refuse(n, '"address" must not be empty');
    if (Object.hasOwn(obj, 'address') && Object.hasOwn(obj, 'person')) {
      refuse(n, '"person" and "address" both name who the message went to: give one');
    }
    if (!Object.hasOwn(obj, 'address') && !Object.hasOwn(obj, 'person')) refuse(n, 'give "person" or "address": who the message went to');
    const kind = obj.kind ?? 'dm';
    if (!TEMPLATE_KINDS.includes(kind)) refuse(n, `"kind" ${JSON.stringify(kind)}: expected ${TEMPLATE_KINDS.join(', ')}`);
    if (Object.hasOwn(obj, 'ts')) {
      const ts = realMinuteStamp(obj.ts);
      if (ts === null) refuse(n, `"ts" ${JSON.stringify(obj.ts)}: expected a real minute stamp "YYYY-MM-DD HH:MM" (an approximate stamp is never counted by soc funnel)`);
      obj.ts = ts;
    }
    lines.push({ line: n, ...obj, kind });
  });
  return lines;
}

async function outboundBatch() {
  const refuse = msg => { console.error(msg); process.exit(2); };
  const file = flag('file');
  if (file == null || file === '') refuse('required: --file <path|->');
  const clash = rest.filter(t => OUTBOUND_PER_REPORT_FLAGS.includes(t));
  if (clash.length) refuse(`--file cannot be combined with ${clash[0]}: each line of the file carries its own message`);
  let raw;
  try { raw = fs.readFileSync(file === '-' ? 0 : file, 'utf8'); }
  catch (e) { refuse(`--file ${file === '-' ? '(stdin)' : file}: ${e.message}`); }
  const messages = parseOutboundFile(raw);
  if (!messages.length) return out({ count: 0, inserted: 0, results: [] });

  const channels = await channelNames(q);
  const badNetwork = messages.find(m => !channels.includes(m.network));
  if (badNetwork) {
    console.error(`--file line ${badNetwork.line}: network "${badNetwork.network}": expected ${channels.join(', ')} (nothing was written)`);
    process.exit(3);
  }
  const personIds = [...new Set(messages.filter(m => m.person !== undefined).map(m => m.person))];
  if (personIds.length) {
    const known = new Set((await q(`select id from people where id = any($1::text[])`, [personIds])).map(r => r.id));
    const bad = messages.find(m => m.person !== undefined && !known.has(m.person));
    if (bad) {
      console.error(`--file line ${bad.line}: no such person ${bad.person} (nothing was written)`);
      process.exit(3);
    }
  }
  const addressPairs = [...new Map(messages.filter(m => m.address !== undefined)
    .map(m => [addressKey(m.network, m.address), { network: m.network, address: m.address }])).values()];
  let addressPersons = new Map();
  if (addressPairs.length) {
    addressPersons = await resolveAddressPersons(db.pool, addressPairs);
    const bad = messages.find(m => m.address !== undefined && addressPersons.get(addressKey(m.network, m.address)) == null);
    if (bad) {
      console.error(`--file line ${bad.line}: no contact point for ${bad.network} address ${JSON.stringify(bad.address)} (nothing was written)`);
      process.exit(3);
    }
  }

  const defaultTs = currentMinute();               // once per run: every line without a ts shares it
  const results = [];
  const cli = await db.pool.connect();
  let line = null;
  try {
    await cli.query('begin');
    for (const m of messages) {
      line = m.line;
      const ts = m.ts ?? defaultTs;
      const person = m.address !== undefined ? addressPersons.get(addressKey(m.network, m.address)) : m.person;
      const url = m.url ?? null;
      const id = m.id ?? interactionId({ direction: 'out', network: m.network, ts, kind: m.kind, person, url, text: m.text });
      const res = await cli.query(
        `insert into interactions (id, ts, network, direction, kind, person, post_url, text, note, campaign_id)
         values ($1,$2,$3,'out',$4,$5,$6,$7,$8,null)
         on conflict (id) do nothing returning id`,
        [id, ts, m.network, m.kind, person, url, m.text, m.note ?? null]);
      results.push({ id, inserted: res.rows.length === 1 });
    }
    await cli.query('commit');
  } catch (e) {
    await cli.query('rollback').catch(() => {});
    throw new Error(line === null ? e.message : `--file line ${line}: ${e.message} (nothing was written)`);
  } finally {
    cli.release();
  }
  out({ count: results.length, inserted: results.filter(r => r.inserted).length, results });
}

// soc unrecorded: the hand-sent messages no thread header matches (`scout_mail sent-sync
// --unrecorded-out` writes the file). Console only, NOT in CONTRACT_FLAGS (contract_version is
// untouched), like `soc outbound --file`. Four doors:
//   soc unrecorded --file <path|->           ingest the JSONL (unrecordedBatch)
//   soc unrecorded [--status flagged|dismissed|filed]   read-only list, oldest first
//   soc unrecorded confirm <id> [--person <id>]         file ONE out interaction, status filed
//   soc unrecorded dismiss <id>                         status dismissed
// Nothing is ever filed on a guess: ingest only FLAGS (a row in `unrecorded_sends`, no interaction),
// and `confirm` is the owner's act.
const UNRECORDED_LINE_KEYS = ['id', 'message_id', 'to', 'subject', 'text', 'ts'];
const UNRECORDED_STATUSES = ['flagged', 'dismissed', 'filed'];

// The whole file, parsed and checked before the first statement (a usage refusal, exit 2, naming the
// line): JSON objects with only known keys; id, message_id and ts required; `to` a non-empty array of
// non-empty strings (stored trimmed and lowercase, repeats dropped); subject and text strings; ts a
// REAL minute stamp. Mirrors parseOutboundFile.
function parseUnrecordedFile(raw) {
  const refuse = (n, msg) => { console.error(`--file line ${n}: ${msg}`); process.exit(2); };
  const lines = [];
  raw.replace(/^\uFEFF/, '').split(/\r?\n/).forEach((text, i) => {
    const n = i + 1;
    if (!text.trim()) return;
    let obj;
    try { obj = JSON.parse(text); } catch (e) { refuse(n, `not valid JSON (${e.message})`); }
    if (obj === null || typeof obj !== 'object' || Array.isArray(obj)) refuse(n, 'expected a JSON object');
    for (const k of Object.keys(obj)) {
      if (!UNRECORDED_LINE_KEYS.includes(k)) refuse(n, `unknown key "${k}"; accepted: ${UNRECORDED_LINE_KEYS.join(' ')}`);
    }
    for (const k of ['id', 'message_id', 'ts']) {
      if (typeof obj[k] !== 'string' || obj[k].trim() === '') refuse(n, `"${k}" is required and must be a non-empty string`);
    }
    for (const k of ['subject', 'text']) {
      if (Object.hasOwn(obj, k) && typeof obj[k] !== 'string') refuse(n, `"${k}" must be a string, got ${JSON.stringify(obj[k])}`);
    }
    if (!Array.isArray(obj.to) || obj.to.length === 0 || obj.to.some(a => typeof a !== 'string' || a.trim() === '')) {
      refuse(n, '"to" is required and must be a non-empty list of non-empty address strings');
    }
    const ts = realMinuteStamp(obj.ts);
    if (ts === null) refuse(n, `"ts" ${JSON.stringify(obj.ts)}: expected a real minute stamp "YYYY-MM-DD HH:MM"`);
    lines.push({
      line: n, id: obj.id.trim(), message_id: obj.message_id.trim(),
      to: [...new Set(obj.to.map(a => a.trim().toLowerCase()))],
      subject: obj.subject ?? '', text: obj.text ?? '', ts,
    });
  });
  return lines;
}

// The persons whose email contact points match the recipients of one line, as a Set of ids. A
// recipient on a FREE-MAIL domain matches on the full address only; on any other domain it matches
// every contact point on that domain (an organisation). Any contact point status counts (bounced and
// opted_out only gate sending), as in resolveAddressPersons.
async function recipientPersons(client, addresses) {
  const full = [];
  const domains = [];
  for (const a of addresses) {
    const d = domainOf(a);
    if (d !== null && !isFreeMailDomain(d)) domains.push(d); else full.push(a);
  }
  const rows = (await client.query(
    `select distinct cp.person from contact_points cp
      where cp.channel = 'email'
        and (lower(cp.address) = any($1::text[])
             or lower(substring(cp.address from '@([^@]*)$')) = any($2::text[]))`,
    [full, domains])).rows;
  return new Set(rows.map(r => r.person));
}

async function unrecordedBatch() {
  const refuse = msg => { console.error(msg); process.exit(2); };
  const file = flag('file');
  if (file == null || file === '') refuse('required: --file <path|->');
  const extra = rest.filter(t => t !== '--file' && t !== file);
  if (extra.length) refuse(`--file cannot be combined with ${extra[0]}`);
  let raw;
  try { raw = fs.readFileSync(file === '-' ? 0 : file, 'utf8'); }
  catch (e) { refuse(`--file ${file === '-' ? '(stdin)' : file}: ${e.message}`); }
  const lines = parseUnrecordedFile(raw);
  const result = { count: lines.length, flagged: 0, already_known: 0, already_flagged: 0, no_contact_point: 0 };
  if (!lines.length) return out(result);

  const cli = await db.pool.connect();
  let line = null;
  try {
    await cli.query('begin');
    for (const m of lines) {
      line = m.line;
      const known = (await cli.query(
        `select 1 from interactions where id = $1
         union all select 1 from drafts where sent_url = $2 limit 1`, [m.id, mailSentUrl(m.message_id)])).rows.length;
      if (known) { result.already_known++; continue; }
      const persons = await recipientPersons(cli, m.to);
      if (persons.size === 0) { result.no_contact_point++; continue; }
      const candidate = persons.size === 1 ? [...persons][0] : null;
      const res = await cli.query(
        `insert into unrecorded_sends (id, message_id, to_addrs, subject, text, ts, candidate_person)
         values ($1,$2,$3,$4,$5,$6,$7) on conflict (id) do nothing returning id`,
        [m.id, m.message_id, m.to, m.subject, m.text, m.ts, candidate]);
      if (res.rows.length === 1) result.flagged++; else result.already_flagged++;
    }
    await cli.query('commit');
  } catch (e) {
    await cli.query('rollback').catch(() => {});
    throw new Error(line === null ? e.message : `--file line ${line}: ${e.message} (nothing was written)`);
  } finally {
    cli.release();
  }
  out(result);
}

async function unrecordedConfirm() {
  const id = need(rest[1], 'unrecorded id');
  if (id.startsWith('--')) { console.error(`confirm needs an unrecorded id before ${id}`); process.exit(2); }
  const allowed = ['--person'];
  for (let i = 2; i < rest.length; i++) {
    if (allowed.includes(rest[i])) { i += 1; continue; }
    console.error(`unexpected ${rest[i]} for soc unrecorded confirm; accepted: <id> [--person <id>]`);
    process.exit(2);
  }
  const personFlag = rest.includes('--person') ? need(flag('person'), '--person <id>') : null;
  const cli = await db.pool.connect();
  try {
    await cli.query('begin');
    const row = (await cli.query(`select * from unrecorded_sends where id = $1 for update`, [id])).rows[0];
    if (!row) { console.error(`no unrecorded send ${id}`); process.exit(3); }
    if (row.status !== 'flagged') {
      console.error(`unrecorded send ${id} is ${row.status}, not flagged: nothing was written`);
      process.exit(3);
    }
    const person = personFlag ?? row.candidate_person;
    if (person == null) {
      console.error(`unrecorded send ${id} has no candidate person: give --person <id> (nothing was written)`);
      process.exit(3);
    }
    if (!(await cli.query(`select 1 from people where id = $1`, [person])).rows.length) {
      console.error(`no such person ${person} (nothing was written)`);
      process.exit(3);
    }
    const res = await cli.query(
      `insert into interactions (id, ts, network, direction, kind, person, post_url, text, note, campaign_id)
       values ($1,$2,'email','out','dm',$3,null,$4,null,null)
       on conflict (id) do nothing returning id`,
      [row.id, row.ts, person, row.text ?? '']);
    await cli.query(`update unrecorded_sends set status = 'filed', decided_at = now() where id = $1`, [id]);
    await cli.query('commit');
    out({ id, status: 'filed', person, inserted: res.rows.length === 1 });
  } catch (e) {
    await cli.query('rollback').catch(() => {});
    throw e;
  } finally {
    cli.release();
  }
}

async function unrecordedDismiss() {
  const id = need(rest[1], 'unrecorded id');
  if (rest.length > 2) { console.error(`unexpected ${rest[2]} for soc unrecorded dismiss; accepted: <id>`); process.exit(2); }
  const rows = await q(
    `update unrecorded_sends set status = 'dismissed', decided_at = now()
      where id = $1 and status = 'flagged' returning id`, [id]);
  if (rows.length === 1) return out({ id, status: 'dismissed' });
  const cur = await one(`select status from unrecorded_sends where id = $1`, [id]);
  console.error(cur ? `unrecorded send ${id} is ${cur.status}, not flagged: nothing was written` : `no unrecorded send ${id}`);
  process.exit(3);
}

// Every occurrence of a repeatable flag, value included. A flag with no value after it is a usage
// refusal (exit 2): lib/cli.mjs#makeFlag would hand back undefined and the flag would vanish.
function repeatedFlag(name) {
  const values = [];
  rest.forEach((tok, i) => {
    if (tok !== '--' + name) return;
    if (i + 1 >= rest.length) { console.error(`--${name} needs a value`); process.exit(2); }
    values.push(rest[i + 1]);
  });
  return values;
}

// PER-TARGET ATTRIBUTES (schema.sql, `people.attributes`): the flags `soc person` reads them from.
// Returns `{ set, unset }`: the string-valued object to merge and the keys to remove. Keys follow
// the template placeholder syntax -- the same `[a-z][a-z0-9_]*` -- and values are strings; the first
// token that breaks either rule is a usage refusal (exit 2) on stderr naming it as the operator
// typed it, and it runs before the first query, so a refusal writes nothing.
const ATTRIBUTE_KEY = /^[a-z][a-z0-9_]*$/;
function attributeFlags() {
  const refuse = msg => { console.error(msg); process.exit(2); };
  const keyOrRefuse = (key, token) => {
    if (!ATTRIBUTE_KEY.test(key)) refuse(`attribute key "${key}" in ${token}: a key is [a-z][a-z0-9_]*`);
    return key;
  };
  const all = repeatedFlag;
  const set = Object.create(null);
  if (rest.includes('--attrs')) {
    const raw = all('attrs')[0];
    let parsed;
    try { parsed = JSON.parse(raw); } catch { refuse(`--attrs is not valid JSON: ${raw}`); }
    if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
      refuse(`--attrs must be a JSON object of string values, e.g. '{"first_name":"Ann"}': ${raw}`);
    }
    for (const [k, v] of Object.entries(parsed)) {
      keyOrRefuse(k, '--attrs');
      if (typeof v !== 'string') refuse(`attribute "${k}" in --attrs: the value must be a string, got ${JSON.stringify(v)}`);
      set[k] = v;
    }
  }
  for (const token of all('attr')) {
    const eq = token.indexOf('=');
    if (eq < 0) refuse(`--attr "${token}": expected key=value`);
    set[keyOrRefuse(token.slice(0, eq), `--attr "${token}"`)] = token.slice(eq + 1);
  }
  const unset = [...new Set(all('unset').map(k => keyOrRefuse(k, `--unset "${k}"`)))];
  const clash = unset.find(k => Object.hasOwn(set, k));
  if (clash) refuse(`attribute "${clash}" is both set and --unset in one call`);
  return { set: { ...set }, unset };
}

// The template's `kind` vocabulary (TEMPLATE_KINDS) lives in lib/template.mjs, shared with
// bin/import.mjs; the `network` vocabulary is the `channels` table, read through
// lib/channels.mjs#channelNames by `soc template` and by the importer alike.

// A campaign named the way an operator says it: its id, or its name. Digits are tried as an id
// first (compared as text, so an out-of-range number is a miss and not a bigint overflow), then as
// a name -- a campaign called "2024" stays reachable. An unknown campaign is a state refusal
// (exit 3, a message on stderr), never the bare foreign-key error a write would answer with.
async function campaignByRef(ref) {
  const c = await one(
    `select id, name from campaigns where id::text = $1 or name = $1 order by (id::text = $1) desc limit 1`, [ref]);
  if (!c) {
    console.error(`no campaign "${ref}": run soc campaigns to list them, or soc campaign --name "${ref}" to create one`);
    process.exit(3);
  }
  return c;
}

// soc template render --campaign <id|name> --name <n> (--person <id> [--person <id> ...] | --all)
//
// A READ-ONLY preview of a stored template against targets' `people.attributes`: it writes no row
// anywhere (no draft, no template, no person) and changes no template status. Prints a JSON array,
// one object per person, `{ person, complete, text, missing }` -- see lib/template.mjs#renderTemplate:
// `missing` names the placeholders the person has no attribute for, and `text` is the fully
// substituted body when complete is true and null otherwise, never a partly filled one. A person id
// that is not in `people` is `{ person, complete: false, text: null, missing: null, error: "no such
// person" }`. `--person` is repeatable (an id repeated is previewed once); `--all` is every row of
// `people`, ordered by id; naming both is a usage refusal.
//
// Exit 2 (before any query): --campaign or --name missing, neither --person nor --all, both of them,
// a flag with no value. Exit 3: an unknown campaign, an unknown template name, a stored body whose
// placeholders are malformed, or any entry that is incomplete or unknown (stdout still carries the
// whole array). Exit 0 only when every entry is complete.
async function templateRender() {
  const ref = need(flag('campaign'), '--campaign <id|name>');
  const name = need(flag('name'), '--name');
  const ids = [...new Set(repeatedFlag('person'))];
  const all = rest.includes('--all');
  if (all && ids.length > 0) {
    console.error('--person and --all are two ways to name the targets: give one');
    process.exit(2);
  }
  if (!all && ids.length === 0) {
    console.error('required: --person <id> (repeatable) or --all');
    process.exit(2);
  }
  const campaign = await campaignByRef(ref);
  const template = await one(`select body from templates where campaign_id = $1 and name = $2`, [campaign.id, name]);
  if (!template) {
    console.error(`no template "${name}" in campaign "${campaign.name}": run soc templates --campaign "${campaign.name}" to list them`);
    process.exit(3);
  }
  const bad = placeholderProblem(template.body);
  if (bad !== null) {
    console.error(`template "${name}" has a malformed placeholder "${bad}" and cannot be rendered: store it again with soc template`);
    process.exit(3);
  }
  const rows = all
    ? await q(`select id, attributes from people order by id`)
    : await q(`select id, attributes from people where id = any($1::text[])`, [ids]);
  const byId = new Map(rows.map(r => [r.id, r.attributes]));
  const entries = (all ? rows.map(r => r.id) : ids).map(person => {
    if (!byId.has(person)) return { person, complete: false, text: null, missing: null, error: 'no such person' };
    const { text, missing } = renderTemplate(template.body, byId.get(person));
    return { person, complete: text !== null, text, missing };
  });
  out(entries);
  if (entries.some(e => !e.complete)) process.exitCode = 3;
}

// SQL subselect shared by `soc leads` and `soc funnel`: how many of the person's interactions are a
// message sent BY HAND since the lead's stage began. A hand-sent message is an `out` interaction
// with no draft_id (written by `soc outbound` or by import: `soc sent` always writes draft_id,
// `soc inbound` writes direction 'in'). It must be recorded as such: an unrecorded hand-sent message
// is invisible to any database read. Needs `l` (leads) in scope.
//   * interactions.ts is free text, so only a STAMP is counted: YYYY-MM-DD, then a space or 'T',
//     then HH:MM. An approximate stamp such as `~2026-11` fails the regex and is never counted
//     (it would sort last under collate "C" and always pass the comparison).
//   * The comparison is minute precision and INCLUSIVE, mirroring `drafts.sent_at >= stage_at`:
//     replace(left(ts,16),'T',' ') against stage_at rendered as UTC 'YYYY-MM-DD HH24:MI', both
//     compared collate "C". ts is read as the UTC stamp the console itself writes; an operator who
//     imports local-time stamps shifts the boundary by their UTC offset.
//   * Database clock only: stage_at comes from the row, never from Date.now().
const HAND_SENT_SINCE_STAGE = `(select count(*)::int from interactions hs
                       where hs.person = l.person and hs.direction = 'out' and hs.draft_id is null
                         and hs.ts ~ '^\\d{4}-\\d{2}-\\d{2}[ T]\\d{2}:\\d{2}'
                         and replace(left(hs.ts, 16), 'T', ' ') collate "C"
                             >= to_char(l.stage_at at time zone 'UTC', 'YYYY-MM-DD HH24:MI'))`;

// THE HAND-OUT SELECT, one statement read by BOTH `soc approved` and `soc mail-batch`, so the batch is
// by construction a subset of the handed-out rows. The comments at commands.approved explain each
// predicate. `outerWhere` is an extra predicate on the OUTER select, AFTER the windowed balance trim:
// the trim numbers each campaign's approved drafts of EVERY network, so a filter here (e.g.
// `r.network = 'email'`) picks from the rows `soc approved` hands out and never changes what the
// campaign's cap, gap, send window or ramp count. A constant, never operator input.
function handoutSql(outerWhere = null) {
  return `select ${HANDOUT_KEYS.map(k => 'r.' + k).join(', ')}
                   from (select ${HANDOUT_KEYS.map(k => 'd.' + k).join(', ')},
                                d.approved_at, c.daily_cap, c.min_gap_min, p.sent_24h, p.mins_since_last,
                                -- THE RAMP: CAMPAIGN_EFFECTIVE_CAP_SQL, shared with soc pace --campaign.
                                ${CAMPAIGN_EFFECTIVE_CAP_SQL} as effective_cap,
                                row_number() over (partition by d.campaign_id order by d.approved_at, d.id) as rn
                           from drafts d left join campaigns c on c.id = d.campaign_id
                           left join (${CAMPAIGN_PACE_SQL}) p on p.campaign_id = d.campaign_id
                          where d.status = 'approved' and (c.id is null or c.status = 'active')
                            -- THE SEND WINDOW: CAMPAIGN_SEND_WINDOW_SQL, shared with soc pace --campaign.
                            and ${CAMPAIGN_SEND_WINDOW_SQL}) r
                  where (r.daily_cap is null or r.rn <= r.effective_cap - coalesce(r.sent_24h, 0))
                    and (r.min_gap_min is null or r.mins_since_last is null or r.mins_since_last >= r.min_gap_min)
                    ${outerWhere ? 'and ' + outerWhere : ''}
                  order by r.approved_at`;
}

const commands = {
  async migrate() {
    const sql = fs.readFileSync(path.join(db.root, 'schema.sql'), 'utf8');
    await q(sql);
    out('schema applied');
  },

  // soc queue [--status waiting|approved|sent|skipped|draft|all] [--unaddressed]
  // --unaddressed keeps only the drafts with no target_person, ANDed with --status; `soc address`
  // fixes one. (soc funnel's unaddressed_open_drafts is the waiting|approved subset of the same rows.)
  // The last key, skip_reason, is the approver's stored decline reason cut to 200 characters. null
  // means NO reason is stored (a blank reason is stored as NULL, and only a skipped draft can have
  // one), never that the draft was not declined.
  async queue() {
    const st = flag('status', 'waiting');
    const rows = await q(
      `select id, network, kind, status, target_url, left(body, 90) as body, created_at,
              left(skip_reason, 200) as skip_reason
         from drafts where ($1 = 'all' or status = $1)
          and (not $2::boolean or target_person is null) order by id`, [st, rest.includes('--unaddressed')]);
    out(rows);
  },

  // soc address <draft-id> --person <person-id>
  // Attaches an existing draft to a person: one UPDATE of drafts.target_person, which is otherwise
  // written only when `soc add --person` creates the row. Only draft | waiting | approved can be
  // addressed; a sent or skipped draft is history (the interaction `soc sent` wrote already names
  // the person). An `approved` draft whose addressee actually changes goes back to `waiting` with
  // approved_at cleared, as `soc revise` does: the approver approved the card without this
  // recipient. Naming the person it already has is a no-op (`already: true`). Operator console:
  // not in CONTRACT_FLAGS, contract_version is untouched, nothing is sent.
  // Exit 2 = a missing or malformed argument; exit 3 = unknown draft or person, or a status that
  // cannot be addressed, with nothing written.
  async address() {
    const id = need(rest[0] && !rest[0].startsWith('--') ? rest[0] : null, '<draft-id>');
    if (!/^\d+$/.test(id)) {
      console.error(`draft id "${id}": expected a whole number`);
      process.exit(2);
    }
    const person = need(rest.includes('--person') ? flag('person') : null, '--person <person-id>');
    const d = await one(`select id, status, target_person from drafts where id = $1`, [id]);
    if (!d) {
      console.error(`no such draft ${id}`);
      process.exit(3);
    }
    if (!await one(`select 1 from people where id = $1`, [person])) {
      console.error(`no such person ${person}`);
      process.exit(3);
    }
    if (!['draft', 'waiting', 'approved'].includes(d.status)) {
      console.error(`draft ${id} has status "${d.status}": only draft, waiting or approved can be addressed`);
      process.exit(3);
    }
    if (d.target_person === person) {
      out({ id: d.id, status: d.status, target_person: person, previous: person, already: true });
      return;
    }
    const row = await one(
      `update drafts set target_person = $2,
              status = case when status = 'approved' then 'waiting' else status end,
              approved_at = case when status = 'approved' then null else approved_at end
        where id = $1 and status in ('draft','waiting','approved')
        returning id, status, target_person`, [id, person]);
    if (!row) {
      console.error(`draft ${id} changed status while it was being addressed: nothing was written`);
      process.exit(3);
    }
    out({ ...row, previous: d.target_person });
  },

  // soc show <id>
  async show() {
    out(await one('select * from drafts where id = $1', [need(rest[0], 'draft id')]));
  },

  // soc add --network linkedin --kind comment --url ... --note ... --body-file f.txt [--facts ...] [--question ...] [--person id] [--campaign id] [--status draft|waiting]
  async add() {
    const status = flag('status', 'waiting');
    if (!['draft', 'waiting'].includes(status)) {
      console.error(`status "${status}" cannot be set on creation: a draft is created as draft or waiting`);
      process.exit(3);
    }
    const bodyFile = flag('body-file');
    const body = bodyFile ? fs.readFileSync(bodyFile, 'utf8').trim() : need(flag('body'), '--body or --body-file');
    const row = await one(
      `insert into drafts (network, kind, status, target_person, target_url, target_note, body, facts, question, campaign_id)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) returning id, status, campaign_id`,
      [need(flag('network'), '--network'), need(flag('kind'), '--kind'), status,
       flag('person'), flag('url'), flag('note'), body, flag('facts'), flag('question'),
       flag('campaign')]);
    out(row);
  },

  // soc revise <id> --body-file f.txt   (the agent edits the text; status goes back to waiting)
  async revise() {
    const id = need(rest[0], 'id');
    const d = await one(`select * from drafts where id = $1`, [id]);
    if (!d) return out('no such draft');
    if (!['waiting', 'approved'].includes(d.status)) {
      console.error(`draft ${id} has status "${d.status}": only waiting or approved can be edited`);
      process.exit(3);
    }
    const bodyFile = flag('body-file');
    const body = bodyFile ? fs.readFileSync(bodyFile, 'utf8').trim() : need(flag('body'), '--body or --body-file');
    const row = await one(
      `update drafts set body = $2, status = 'waiting', approved_at = null where id = $1 returning id, status`, [id, body]);
    out(row ?? 'no such draft');
  },

  // soc pace [--network linkedin] [--addon <name>] [--campaign <id>]
  //
  // The reporting half of the per-add-on limits: an add-on paces itself off this command, so
  // without `--addon` it has to pace itself off the FLEET's figure -- counting every other add-on's
  // sends against its own cap, and reading another add-on's send as its own last send. The flag was
  // accepted and discarded before this slice (`flag('network')` was the only thing read, and nothing
  // looked at the other tokens on the line), so `soc pace --addon x` answered the global number at
  // exit 0: the worst shape, a wrong answer that looks like an answer. An unknown flag is now
  // refused before this command runs (CONTRACT_FLAGS, above the commands), so a misspelled
  // `--addon` on `soc pace` is a usage refusal and never the fleet's number.
  //
  // The per-add-on figure is ADDON_PACE_SQL -- the same constant the gate in commands.approved
  // enforces, so what an add-on is told and what it is held to are one query.
  //
  // An unregistered name is refused with exit 3, the way its two siblings (commands.approved,
  // commands.sent) refuse one: a name Scout does not know has no figure, and zeros would read as
  // "you have sent nothing, go ahead". `--network` cannot be combined with it (exit 2): per-network
  // limits per add-on do not exist, so answering one flag and dropping the other would be the very
  // silent-ignore this command is being fixed for.
  //
  // `--campaign <id>` is the campaign's own figure, CAMPAIGN_PACE_SQL -- the grouped subquery the
  // campaign limits in commands.approved are enforced against -- in the same three keys as
  // `--addon`, counting every send of that campaign's drafts whoever reported it, plus a fourth,
  // TRAILING `effective_cap`: CAMPAIGN_EFFECTIVE_CAP_SQL, the very expression the hand-out trims on
  // (daily_cap, lowered by the ramp), cast to int. null when the campaign has no daily_cap, equal
  // to daily_cap when it has no ramp, 0 stays 0. The hand-out's balance is `effective_cap - sent_24h`. It exists so an
  // add-on handed fewer rows than it expected can tell a campaign at its cap from one inside its
  // gap (`soc campaigns` has the limits, this has the figures). A fifth, TRAILING `send_window_open`
  // is CAMPAIGN_SEND_WINDOW_SQL, the hand-out's own send-window predicate evaluated now: true or
  // false for a campaign with a `send_tz`, null for one with no window rule (never a guess of true). A campaign with no send prints
  // `sent_24h: 0` and nulls, never an empty result; a paused or done campaign is still readable.
  // A non-integer id, or `--campaign` with `--addon` or `--network`, is exit 2; an integer naming
  // no campaign is exit 3 (zeros would read as "nothing sent, go ahead").
  async pace() {
    if (rest.includes('--campaign')) {
      const ref = need(flag('campaign'), '--campaign <id>');
      if (rest.includes('--addon') || rest.includes('--network')) {
        console.error('--campaign cannot be combined with --addon or --network: a campaign\'s figure is its own');
        process.exit(2);
      }
      if (!/^\d+$/.test(ref)) {
        console.error(`--campaign "${ref}": expected a campaign id (a whole number); soc campaigns lists them`);
        process.exit(2);
      }
      const row = Number.isSafeInteger(Number(ref))
        ? await one(`select c.id, coalesce(p.sent_24h, 0) as sent_24h, p.last_sent_at, p.mins_since_last,
                            (${CAMPAIGN_EFFECTIVE_CAP_SQL})::int as effective_cap,
                            case when c.send_tz is null then null else ${CAMPAIGN_SEND_WINDOW_SQL} end as send_window_open
                       from campaigns c left join (${CAMPAIGN_PACE_SQL}) p on p.campaign_id = c.id
                      where c.id = $1`, [ref])
        : null;
      if (!row) {
        console.error(`no campaign ${ref}: run soc campaigns to list them`);
        process.exit(3);
      }
      return out({ sent_24h: row.sent_24h, last_sent_at: row.last_sent_at, mins_since_last: row.mins_since_last, effective_cap: row.effective_cap, send_window_open: row.send_window_open });
    }
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    if (addon !== null) {
      if (rest.includes('--network')) {
        console.error('--addon and --network cannot be combined: an add-on\'s figure is not per network');
        process.exit(2);
      }
      if (!await one(`select name from addons where name = $1`, [addon])) {
        console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
        process.exit(3);
      }
      return out(await one(ADDON_PACE_SQL, [addon]));
    }
    const net = flag('network');
    out(await one(
      `select max(sent_at) as last_sent_at, count(*) filter (where sent_at > now() - interval '24 hours')::int as sent_24h
         from drafts where status = 'sent' and ($1::text is null or network = $1)`, [net ?? null]));
  },
  // soc approved [--addon <name>]
  //
  // The ONLY path that hands approved work to an add-on, and therefore the one place BOTH stops an
  // operator has are enforced: the add-on registry (a registered add-on gets the queue, a paused
  // one gets nothing, and one over its own daily cap or inside its own minimum gap gets nothing
  // either) and the campaign's own lifecycle (a draft whose campaign is paused or done is withheld
  // -- see the clause at the final select). The operator's central stop for a misbehaving add-on is
  // `soc addon --name x --enabled false --reason "..."`, and this is where that flag takes effect;
  // the stop for one campaign's outreach is that campaign's `status`.
  //
  // `--addon` is OPTIONAL by decision (the registry is cooperative, in line with the roadmap's
  // "add-ons run at their own responsibility"): with no flag the command is byte-identical to what
  // it has always been, which is what keeps the existing add-on working -- scout-ext/lib/scout.mjs
  // fetches the queue as `soc(['approved'])` with no flag. The gate can therefore only ever
  // WITHHOLD approved work, never release any: an add-on that names itself is checked, one that
  // does not is exactly as (un)constrained as before.
  //
  // ⚠️ The flag is read through `rest.includes('--addon')` and not through `flag('addon')` alone.
  // lib/cli.mjs#makeFlag returns undefined when the flag is the LAST token, so a naive
  // `const addon = flag('addon')` made `soc approved --addon` -- the flag with its value missing --
  // look exactly like `soc approved` with no flag at all: measured exit 0 with the full queue from
  // a PAUSED add-on, the guard skipping itself. Asking whether the token is present at all and
  // then insisting on a value fails safe: `--addon` alone is a usage refusal (exit 2, no rows), and
  // `--addon --outcome x` binds "--outcome" as the name and is refused as unregistered (exit 3).
  //
  // Exit 3 is this file's existing state-refusal code (commands.sent, commands.failed): the request
  // was well formed, the state says no. Both refusals print on stderr and NOTHING on stdout, so a
  // caller that parses stdout as JSON never reads a refusal as an empty queue.
  //
  // THE LIMITS, after the pause and only for an add-on that has one. `addons.daily_cap` and
  // `addons.min_gap_min` are nullable, and NULL means "no limit of this kind": an add-on with
  // neither is read exactly as it was before this slice, so the gate still only ever WITHHOLDS
  // work and never releases any. Four shapes worth stating, because each is deliberate:
  //   * the pause WINS -- the enabled check above runs first, so a paused add-on with limits is
  //     told it is paused, which is the fact the operator acted on.
  //   * `daily_cap = 0` is a MEASURED zero and refuses at `sent 0` (a cap of nothing), while NULL
  //     hands out the queue after any number of sends. Two different states, two outcomes.
  //   * an add-on that has NEVER sent is not refused by a gap: `mins_since_last` is NULL and the
  //     check is skipped, rather than NULL being read as "0 minutes ago".
  //   * the cap withholds the WHOLE queue, not the balance. At 4 sends against a cap of 5 this
  //     returns nothing rather than one row: that keeps the gate's withhold-all shape and keeps
  //     Scout out of guessing how many handed-out rows an add-on intends to send.
  async approved() {
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    if (addon !== null) {
      const a = await one(
        `select name, enabled, disabled_reason, daily_cap, min_gap_min from addons where name = $1`, [addon]);
      if (!a) {
        console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
        process.exit(3);
      }
      if (!a.enabled) {
        console.error(`add-on "${addon}" is paused, nothing will be handed out: ${a.disabled_reason ?? 'no reason recorded'}`);
        process.exit(3);
      }
      if (a.daily_cap !== null || a.min_gap_min !== null) {
        const p = await one(ADDON_PACE_SQL, [addon]);
        if (a.daily_cap !== null && p.sent_24h >= a.daily_cap) {
          console.error(`add-on "${addon}" has sent ${p.sent_24h} in the last 24 hours, its cap is ${a.daily_cap}: nothing will be handed out`);
          process.exit(3);
        }
        if (a.min_gap_min !== null && p.mins_since_last !== null && p.mins_since_last < a.min_gap_min) {
          console.error(`add-on "${addon}" sent ${p.mins_since_last} minute(s) ago, its gap is ${a.min_gap_min}: nothing will be handed out`);
          process.exit(3);
        }
      }
    }
    // THE CAMPAIGN'S OWN LIFECYCLE, read per DRAFT rather than per caller. `campaigns.status` is
    // CHECK-constrained to active/paused/done and an operator who pauses a campaign means its
    // outreach to stop -- so a draft whose campaign is `paused` or `done` is removed from the
    // hand-out here, at the one path that gives approved work to an add-on. The two gates compose
    // and do not overlap: the add-on gate above refuses the WHOLE call (exit 3) for a fact about
    // the caller, this clause drops rows for a fact about each draft. Nothing is written either
    // way, so this can only ever WITHHOLD work.
    //
    // ⚠️ `left join` with the `c.id is null` arm is load-bearing, not defensive. `drafts.campaign_id`
    // is nullable with no default by the adoption decision in schema.sql, and the drafts written
    // before campaigns existed -- today, every draft in the operator's own data -- name no
    // campaign. An inner join, or dropping that arm, would hand out NOTHING and stop the pipeline.
    //
    // `c.status = 'active'` rather than `c.status <> 'done'`: both non-active states withhold, the
    // conservative reading of a three-value lifecycle. Resuming a campaign returns its approved
    // drafts to the hand-out with no other write, which is what makes the lever reversible.
    //
    // Withholding everything is an EMPTY QUEUE, never a refusal: this still exits 0 with a JSON
    // array, so a caller parsing stdout as JSON is unaffected. Reporting is deliberately NOT gated
    // -- `soc sent` / `soc failed` / `soc inbound` accept a report for a draft in a paused campaign,
    // because a send that already happened in the world must stay recordable or the ledger loses
    // it -- and neither is `soc queue`, so held work stays visible to the operator.
    //
    // THE ROW IS THE CONTRACT. An add-on receives approved items "with target, campaign, text and
    // the limits that apply" (the roadmap's sentence), and the row is where target and campaign
    // are closed. What each key is for:
    //   * `id`              -- the draft's own id, the handle every report (`soc sent`, `soc failed`)
    //                          and every re-read (`soc show`) names.
    //   * `network`, `kind` -- where it goes and what shape it takes (post / comment / reply /
    //                          thread / connect / dm), which is what an add-on routes on.
    //   * `target_person`   -- WHO it is for: the `people.id` the draft addresses, or null.
    //   * `target_url`      -- WHERE it goes: the post or comment it replies under.
    //   * `target_note`     -- who this is and what the post is about, the line or two the operator
    //                          wrote while filing the draft. Not the body: it is the add-on's own
    //                          context, and it is deliberately not spoken.
    //   * `body`            -- the TEXT to send.
    //   * `campaign_id`     -- WHICH campaign's outreach the item serves, or null.
    //
    // Every key is on every row. The three new ones are nullable in schema.sql and come back as
    // `null` when unset -- never missing -- so an add-on reads ONE shape rather than a sparse one.
    // `campaign_id` is a bigserial like `id`, and node-postgres hands a bigserial back as a JSON
    // STRING, so `campaign_id` is a string the way `id` is -- and `null` when the draft names no
    // campaign is the only other value it takes.
    //
    // The list is EXPLICIT, never `d.*` and never a joined column: the draft row also carries
    // `facts`, `question`, status and the approval/send/fail stamps, none of which is the add-on's
    // business, and `d.*` would hand out every column added later by default. The keys are in
    // draft-column order, and the five that were already here keep their names and their relative
    // order, so scout-ext/lib/scout.mjs#listApproved -- which `JSON.parse`s this output -- reads
    // the wider row unmodified. The LIMITS are NOT part of the row -- neither the add-on's nor the
    // campaign's below: an add-on reads its own figures through `soc pace --addon <name>` and the
    // registry through `soc addons`.
    //
    // THE CAMPAIGN'S OWN LIMITS, per DRAFT and after its lifecycle. `campaigns.daily_cap` and
    // `campaigns.min_gap_min` are the campaign's sending policy (schema.sql, the block after the
    // add-on limits), and they are enforced HERE for the same reason the lifecycle clause is:
    // this is the one path that hands approved work to an add-on. The add-on gate above refuses
    // the WHOLE call for a fact about the CALLER; this trims rows for a fact about each draft's
    // CAMPAIGN. The two compose and neither releases work the other withheld.
    //
    // ⚠️ The clock is `drafts.sent_at` (timestamptz), grouped by `drafts.campaign_id` -- never
    // `ledger.at` or `interactions.ts`, the two text stamps a cast reads in the SERVER's timezone
    // (the rule ADDON_PACE_SQL states at the top of this file). Every figure, the elapsed minutes
    // included, is computed by the DATABASE, so the add-on host's own clock never enters the
    // decision.
    //
    // The statement is a windowed trim rather than a second gate, because the cap hands out a
    // BALANCE, oldest approved first, and a balance is a property of a SET of rows:
    //   * `row_number() over (partition by d.campaign_id order by d.approved_at, d.id)` numbers
    //     each campaign's approved drafts oldest first, so `rn <= daily_cap - sent_24h` hands out
    //     exactly the oldest `daily_cap - sent_24h` of them: at 5 sends in 24 hours against a cap
    //     of 7, the two oldest. The add-on gate withholds the whole queue when spent, because rows
    //     are explicit here and Scout does not guess how many handed-out rows an add-on intends to
    //     send.
    //   * `coalesce(sent_24h, 0)`: a campaign with no send in the window has NO row in the grouped
    //     subquery, and NULL is "no sends" there -- not an unknown that withholds.
    //   * `daily_cap = 0` is a MEASURED zero and hands out nothing (0 minus any number of sends
    //     is never positive), while NULL hands out the campaign's whole queue however many sends
    //     it has made. Two different states, two outcomes.
    //   * the gap SKIPS a campaign that has never sent: `mins_since_last` is NULL and the check is
    //     skipped, rather than NULL being read as "0 minutes ago" and locking a brand-new campaign
    //     out of its first piece of work. `>=` is deliberate: a gap EQUAL to the elapsed minutes is
    //     allowed.
    //   * `partition by` is load-bearing. Without it the row numbers run across EVERY campaign in
    //     one global order, so one campaign's approved drafts consume another campaign's balance.
    //     The interleaved example in test/soc-campaign-limits.test.mjs is what catches it.
    //   * THE RAMP: `campaigns.ramp_days` lowers the cap in the first days of a campaign's life. The
    //     cap in the trim is `effective_cap`, not `daily_cap`: ceil(daily_cap * least(ramp_day,
    //     ramp_days) / ramp_days), where ramp_day is the number of whole 24-hour steps since the
    //     campaign's first send, plus one (a campaign that never sent is on day 1). 30 over 5 days
    //     is 6, 12, 18, 24, 30. `sent_24h` is still subtracted from it, a NULL ramp_days leaves
    //     the cap exactly as it was, and a NULL daily_cap is still no limit.
    //   * a campaign-less draft is never limited: `c.daily_cap` and `c.min_gap_min` are both NULL
    //     through the left join, so both conditions hold and the row is handed out as before.
    //   * THE SEND WINDOW: `campaigns.send_tz` / `send_from_hour` / `send_until_hour` / `send_days`
    //     say WHEN the campaign may send, campaign-local. It is one more predicate in the inner
    //     select's `where`, next to the lifecycle clause (CAMPAIGN_SEND_WINDOW_SQL): a campaign with
    //     no `send_tz`, and a campaign-less draft, is unaffected, and outside the window the
    //     campaign's approved drafts are withheld -- not trimmed, so the balance above is untouched
    //     and the drafts are handed out at the next open hour. It composes with the add-on gate and
    //     the limits; none of them releases work another withheld.
    //
    // Nothing is written, and withholding everything is an EMPTY QUEUE at exit 0 -- the same shape
    // as the lifecycle clause above, and the reason the output keys, order and exit code are
    // unchanged. The reports are never gated: a send that already happened must stay recordable.
    out(await q(handoutSql()));
  },

  // soc mail-batch --from <address> --subject <subject>
  //
  // READ-ONLY. Prints the batch `scout_mail send -` reads (mail/README.md "Send pass") for the approved
  // `email` drafts the hand-out serves. Scout sends nothing and opens no socket; the send stays in
  // scout_mail:
  //   soc mail-batch --from a@b.c --subject s | PYTHONPATH=mail python3 -m scout_mail send - --send --sent-out sent.json
  // Every item carries a `ledger` {network, person, draft}, so each journal record the pass writes
  // lets `sync --replies-out` attach a reply to the person and the draft without hand matching.
  //
  // Selection is handoutSql -- the SAME statement `soc approved` runs -- with `r.network = 'email'`
  // on the OUTER select, so a paused campaign, a shut send window, the daily cap, the gap and the
  // ramp withhold a draft exactly as they do for `soc approved`, and those limits keep counting the
  // campaign's sends of every network. An item is
  //   {id, approved: true, thread, ledger: {network, person, draft}, spec: {from, to: [address], subject, body_text}}
  // with id, thread and ledger.draft the draft id as a STRING. --from and --subject are
  // per-invocation input passed through verbatim (drafts carries no subject and Scout stores no
  // sender identity); the draft body goes out as written, no placeholder is rendered.
  //
  // A draft the builder cannot complete is REFUSED, never guessed: it prints on stderr with its id
  // and the reason and does not enter the batch. Reasons: no target_person; kind post or thread (own
  // content, not a message to someone); the person has no active email contact point, or several
  // (contact_points are unique per address, not per person, and the recipient is not chosen for the
  // operator). Exit 0 when every handed-out email draft became an item, 3 when any was refused (stdout
  // still carries the complete items, the shape of `soc template render`), 2 for a missing --from or
  // --subject. Not in CONTRACT_FLAGS: an operator console command, like `soc suppressed`.
  async 'mail-batch'() {
    const from = need(flag('from'), '--from <address>');
    const subject = need(flag('subject'), '--subject <subject>');
    if (from.trim() === '' || subject.trim() === '') {
      console.error('required: --from <address> and --subject <subject> must not be blank');
      process.exit(2);
    }
    const rows = await q(handoutSql("r.network = 'email'"));
    const people = [...new Set(rows.map(r => r.target_person).filter(p => p !== null))];
    const addresses = new Map();
    if (people.length) {
      for (const c of await q(
        `select person, address from contact_points
          where channel = 'email' and status = 'active' and person = any($1::text[]) order by id`, [people])) {
        if (!addresses.has(c.person)) addresses.set(c.person, []);
        addresses.get(c.person).push(c.address);
      }
    }
    const items = [];
    let refused = 0;
    const refuse = (r, why) => { refused++; console.error(`refused draft ${r.id}: ${why}`); };
    for (const r of rows) {
      if (r.target_person === null) { refuse(r, 'no target_person (address it with soc address first)'); continue; }
      if (r.kind === 'post' || r.kind === 'thread') { refuse(r, `kind "${r.kind}" is own content, not a message to a person`); continue; }
      const to = addresses.get(r.target_person) ?? [];
      if (to.length !== 1) {
        refuse(r, to.length === 0
          ? `person ${r.target_person} has no active email contact point`
          : `person ${r.target_person} has ${to.length} active email contact points (${to.join(', ')}); exactly one is required`);
        continue;
      }
      items.push({
        id: String(r.id), approved: true, thread: String(r.id),
        ledger: { network: r.network, person: r.target_person, draft: String(r.id) },
        spec: { from, to, subject, body_text: r.body },
      });
    }
    out(items);
    if (refused > 0) process.exitCode = 3;
  },

  // soc addons — the registry, ordered by name
  async addons() {
    out(await q(`select name, enabled, note, daily_cap, min_gap_min, disabled_reason, disabled_at, created_at
                   from addons order by name`));
  },

  // soc addon --name <name> [--note "..."] [--enabled true|false] [--reason "..."]
  //              [--daily-cap <n>|none] [--min-gap-min <n>|none]
  //
  // Register an add-on, or change the levers the registry has. Upsert on the shape
  // commands.person already uses, with the boolean spelled as commands.question spells `--to-us
  // true`: the value is the literal string `true` or `false`, and anything else is a usage refusal
  // rather than a silent falsey ("--enabled yes" must not quietly pause an add-on).
  //
  // Omitting `--enabled` leaves the current flag ALONE -- deliberately not copying
  // commands.person's surprise of resetting a field that was not given (scout-41 recorded that as
  // a trap), because here the field that would reset is the operator's stop: `soc addon --name x
  // --note "..."` on a paused add-on must not resume it. The two limit flags follow exactly that
  // rule for exactly that reason: omitted leaves the stored limit alone, `none` clears it, and a
  // note-only edit therefore lifts no ceiling. `--daily-cap`/`--min-gap-min` are resolved by
  // limitFlag above, so a trailing flag or a non-numeric value is a usage refusal (exit 2) that
  // writes nothing.
  //
  // `--enabled false` records the reason and stamps the pause; `--enabled true` clears both, so a
  // resumed add-on carries no stale explanation. Re-pausing an add-on that is already paused keeps
  // its existing reason and stamp unless a new `--reason` is given: the operator's words are not
  // erased by a repeated command.
  //
  // ⚠️ Each limit travels as a PAIR of parameters -- a "was it given" boolean and the value --
  // because `coalesce` cannot express the difference between "clear this limit" and "do not touch
  // it": both arrive as NULL. The boolean is what makes `none` a real clear rather than a no-op.
  async addon() {
    const name = need(flag('name'), '--name');
    const given = rest.includes('--enabled') ? need(flag('enabled'), '--enabled true|false') : null;
    if (given !== null && given !== 'true' && given !== 'false') {
      console.error(`--enabled "${given}": expected true or false`);
      process.exit(2);
    }
    const enabled = given === null ? null : given === 'true';
    const cap = limitFlag('daily-cap');
    const gap = limitFlag('min-gap-min');
    const capGiven = cap !== undefined;
    const gapGiven = gap !== undefined;
    const row = await one(
      `insert into addons (name, enabled, note, disabled_reason, disabled_at, daily_cap, min_gap_min)
       values ($1, coalesce($2::boolean, true), $3,
               case when $2::boolean is false then $4 end,
               case when $2::boolean is false then now() end,
               case when $5::boolean then $6::int end,
               case when $7::boolean then $8::int end)
       on conflict (name) do update set
         enabled         = coalesce($2::boolean, addons.enabled),
         note            = coalesce($3, addons.note),
         disabled_reason = case when $2::boolean is false then coalesce($4, addons.disabled_reason)
                                when $2::boolean is true  then null
                                else addons.disabled_reason end,
         disabled_at     = case when $2::boolean is false then coalesce(addons.disabled_at, now())
                                when $2::boolean is true  then null
                                else addons.disabled_at end,
         daily_cap       = case when $5::boolean then $6::int else addons.daily_cap end,
         min_gap_min     = case when $7::boolean then $8::int else addons.min_gap_min end
       returning name, enabled, note, daily_cap, min_gap_min, disabled_reason, disabled_at, created_at`,
      [name, enabled, flag('note'), flag('reason'),
       capGiven, capGiven ? cap : null, gapGiven, gapGiven ? gap : null]);
    out(row);
  },

  // soc campaigns — the campaign list, ordered by id
  //
  // The read half of the pair, on the shape of commands.addons: one row per campaign, in id order,
  // carrying the seven columns an operator needs to say "which campaign" — including the two
  // limits the hand-out enforces and the `status` that is the operator's stop for one campaign's
  // outreach. `id` leads the row because it is the handle `soc add --campaign` takes, and until
  // this pair existed that flag was the only place a campaign id appeared in the console: a number
  // nobody could list or create from here, so filing a draft under a campaign meant reading an id
  // out of the database by hand.
  async campaigns() {
    out(await q(`select id, name, purpose, status, daily_cap, min_gap_min, ramp_days, created_at,
                          send_tz, send_from_hour, send_until_hour, send_days
                   from campaigns order by id`));
  },

  // soc campaign --name <name> [--purpose "..."] [--status active|paused|done] [--daily-cap <n>|none] [--min-gap-min <n>|none] [--ramp-days <n>|none]
  //                [--send-tz <IANA zone>|none] [--send-hours <from>-<until>|none] [--send-days <list|range>|none]
  //                [--send-tz <IANA zone>|none] [--send-hours <from>-<until>|none] [--send-days <list|range>|none]
  //
  // Create a campaign, or change what an existing one carries. Upsert on campaigns_name_uniq
  // (schema.sql), modelled line for line on commands.addon: the name is the key the operator
  // types, and every other flag is optional and leaves its column ALONE when omitted — the
  // scout-41 trap, and here the columns that would reset are the operator's own stop and ceiling,
  // so `soc campaign --name x --purpose "..."` on a paused campaign with a cap changes the purpose
  // and nothing else. A purpose-only edit neither resumes the campaign nor lifts a limit.
  //
  // A NEW campaign is `active` and unlimited: the status defaults to active and both limits are
  // inserted as NULL ("no limit of this kind") when their flags are absent. The three limit
  // answers are limitFlag's, the helper commands.addon already resolves: omitted leaves the stored
  // value, `none` clears it, and `n` is the new ceiling — with `0` a MEASURED zero ("hand this
  // campaign nothing"), never a spelling of NULL. A trailing flag or a non-number is therefore a
  // usage refusal (exit 2) that writes nothing.
  //
  // `--status` is validated HERE, before the write, against the three values the CHECK constraint
  // allows. Without that check a typo reached the database and came back as a raw SQL error at
  // exit 1 — the code that means "unexpected failure", for what is a usage mistake, and on the
  // INSERT path the only signal there is. An unknown value is a usage refusal instead: exit 2, one
  // line on stderr naming the value and the three it may be, and NOTHING written (the upsert is
  // one statement, so a refusal before it cannot half-write).
  //
  // `--ramp-days <n>|none` is the campaign's ramp (schema.sql, `campaigns.ramp_days`): the cap
  // reaches `--daily-cap` over n 24-hour steps from the campaign's first send. It uses the same
  // omitted / none / n answers, except that 0 is refused (exit 2): a ramp has at least one day.
  //
  // `--send-tz`, `--send-hours` and `--send-days` are the campaign's SEND WINDOW (schema.sql,
  // `campaigns.send_tz` and its three siblings, enforced by CAMPAIGN_SEND_WINDOW_SQL in the
  // hand-out): the same omitted / none / value answers, validated before the write.
  //
  // The command prints the campaign's row — the same twelve keys `soc campaigns` prints — so the
  // operator reads the id they will pass to `soc add --campaign` off the creating call itself.
  // `id` is a bigserial, which node-postgres hands back as a JSON string, the way `id` is on
  // `soc approved`'s rows and `campaign_id` on a draft.
  async campaign() {
    const name = need(flag('name'), '--name');
    // `rest.includes('--status')` and not `flag('status')` alone (lib/cli.mjs#makeFlag returns
    // undefined for a trailing flag), so `soc campaign --name x --status` cannot be read as "leave
    // the status alone" — the shape in which the flag would silently keep its old value.
    const status = rest.includes('--status') ? need(flag('status'), '--status active|paused|done') : null;
    if (status !== null && !['active', 'paused', 'done'].includes(status)) {
      console.error(`--status "${status}": expected active, paused or done`);
      process.exit(2);
    }
    const cap = limitFlag('daily-cap');
    const gap = limitFlag('min-gap-min');
    // `--ramp-days`: unlike the two limits above, 0 is NOT a measured zero -- a ramp of zero days
    // has no meaning (the column's CHECK is `>= 1`), so it is a usage refusal here (exit 2) rather
    // than a raw constraint error at exit 1. `none` clears the ramp, omitted leaves it alone.
    const ramp = limitFlag('ramp-days');
    if (ramp === 0) {
      console.error('--ramp-days "0": expected a whole number of days, 1 or more, or none');
      process.exit(2);
    }
    const capGiven = cap !== undefined;
    const gapGiven = gap !== undefined;
    const rampGiven = ramp !== undefined;
    // THE SEND WINDOW (schema.sql, `campaigns.send_tz` and its siblings). Same three answers per
    // flag as the limits (omitted leaves the stored value, `none` clears it), all resolved and
    // validated here, before the write, so a refusal is exit 2 and nothing is stored.
    //   * a zone must be a name the DATABASE knows (`pg_timezone_names`), because the hand-out
    //     reads the zone with `at time zone` and a name it does not know would fail that query for
    //     the whole queue, not just this campaign.
    //   * hours or days without a zone are refused, judged on what the row would hold AFTER this
    //     call: `--send-hours 9-17` on a campaign with no zone is refused, and so is `--send-tz
    //     none` on a campaign that still carries hours or days (clear them in the same call).
    const tzFlag = rest.includes('--send-tz') ? need(flag('send-tz'), '--send-tz <IANA zone> or none') : undefined;
    const tz = tzFlag === 'none' ? null : tzFlag;
    const hours = sendHoursFlag();
    const days = sendDaysFlag();
    if (typeof tz === 'string' && !(await one(`select 1 as ok from pg_timezone_names where name = $1`, [tz]))) {
      console.error(`--send-tz "${tz}": not a time zone the database knows (an IANA name such as Europe/Berlin; pg_timezone_names lists them)`);
      process.exit(2);
    }
    if (hours !== undefined || days !== undefined || tz === null) {
      const stored = (await one(`select send_tz, send_from_hour, send_until_hour, send_days from campaigns where name = $1`, [name]))
        ?? { send_tz: null, send_from_hour: null, send_until_hour: null, send_days: null };
      const zone = tz === undefined ? stored.send_tz : tz;
      const hasHours = hours === undefined ? stored.send_from_hour !== null : hours !== null;
      const hasDays = days === undefined ? stored.send_days !== null : days !== null;
      if (zone === null && (hasHours || hasDays)) {
        console.error(`the campaign would have send hours or days but no zone: ${tz === null ? 'clear them in the same call (--send-hours none --send-days none)' : 'give --send-tz <IANA zone> as well'}`);
        process.exit(2);
      }
    }
    const tzGiven = tz !== undefined;
    const hoursGiven = hours !== undefined;
    const daysGiven = days !== undefined;
    // Each limit travels as a PAIR of parameters — a "was it given" boolean and the value — for
    // the reason commands.addon states: `coalesce` cannot tell "clear this limit" from "do not
    // touch it", both of which arrive as NULL. `status` needs no pair: a campaign is always in
    // exactly one of its three states, so NULL there means "leave it alone" and `coalesce` is the
    // whole of it. The four send-window columns are pairs too (hours is one pair for two columns).
    const row = await one(
      `insert into campaigns (name, purpose, status, daily_cap, min_gap_min, ramp_days,
                              send_tz, send_from_hour, send_until_hour, send_days)
       values ($1, $2, coalesce($3::text, 'active'),
               case when $4::boolean then $5::int end,
               case when $6::boolean then $7::int end,
               case when $8::boolean then $9::int end,
               case when $10::boolean then $11::text end,
               case when $12::boolean then $13::int end,
               case when $12::boolean then $14::int end,
               case when $15::boolean then $16::text[] end)
       on conflict (name) do update set
         purpose     = coalesce($2, campaigns.purpose),
         status      = coalesce($3::text, campaigns.status),
         daily_cap   = case when $4::boolean then $5::int else campaigns.daily_cap end,
         min_gap_min = case when $6::boolean then $7::int else campaigns.min_gap_min end,
         ramp_days   = case when $8::boolean then $9::int else campaigns.ramp_days end,
         send_tz         = case when $10::boolean then $11::text else campaigns.send_tz end,
         send_from_hour  = case when $12::boolean then $13::int else campaigns.send_from_hour end,
         send_until_hour = case when $12::boolean then $14::int else campaigns.send_until_hour end,
         send_days       = case when $15::boolean then $16::text[] else campaigns.send_days end
       returning id, name, purpose, status, daily_cap, min_gap_min, ramp_days, created_at,
                 send_tz, send_from_hour, send_until_hour, send_days`,
      [name, flag('purpose'), status, capGiven, capGiven ? cap : null, gapGiven, gapGiven ? gap : null,
       rampGiven, rampGiven ? ramp : null,
       tzGiven, tzGiven ? tz : null,
       hoursGiven, hours ? hours.from : null, hours ? hours.until : null,
       daysGiven, daysGiven ? days : null]);
    out(row);
  },

  // soc templates [--campaign <id|name>]
  //
  // The template list as JSON, ordered by id: each row names its campaign (id and name) and
  // carries the body shortened to 90 characters the way `soc queue` shortens a draft's -- the
  // whole text is `soc template`'s own output. `--campaign` narrows to one campaign and, like
  // every campaign reference in this file, refuses an unknown one (exit 3) rather than printing
  // an empty list that reads as "no templates yet".
  async templates() {
    const ref = rest.includes('--campaign') ? need(flag('campaign'), '--campaign <id|name>') : null;
    const campaign = ref === null ? null : await campaignByRef(ref);
    out(await q(
      `select t.id, t.campaign_id, c.name as campaign, t.name, t.network, t.kind, t.status, t.approved_at,
              left(t.body, 90) as body, t.created_at
         from templates t join campaigns c on c.id = t.campaign_id
        where ($1::bigint is null or t.campaign_id = $1)
        order by t.id`, [campaign?.id ?? null]));
  },

  // soc template --campaign <id|name> --name <n> --network <n> --kind <k> (--body "..." | --body-file f) [--status draft|waiting]
  //
  // Store a template, or revise one: upsert on (campaign, name), templates_campaign_name_uniq.
  // A template's text is approved by a human on the web page /queue/templates/ or the Node
  // screen's templates tab -- never by a command
  // (approval stays human-in-the-queue only) -- and nothing creates a draft from a
  // template: this command substitutes no `{{field}}` (the read-only preview is
  // `soc template render`, below), and `drafts` -- whose rows are approved one text at a time --
  // is not touched by this command.
  //
  // Refusals, in this order. Every one before the first query -- a missing flag, an unknown
  // --kind, an unbalanced or malformed `{{...}}` in the body (usage refusals, exit 2, the
  // offending value named on stderr), a --status other than draft or waiting (exit 3, `soc add`'s
  // own refusal -- a template is created and revised as draft or waiting only, `approved` is not
  // a status this command can set) -- reaches no database, so a dead DATABASE_URL still answers
  // it. The --network check follows, and reads the `channels` table rather than a literal list:
  // the refusal is exit 2 and names the table's own rows. The campaign lookup is last: exit 3,
  // with a message.
  // A refusal writes nothing.
  //
  // Without --status a NEW template is `waiting`, and a REVISED one keeps its status -- except
  // that revising an `approved` template (a state only the web approves: the page /queue/templates/ or the Node screen's templates tab) puts it back to
  // `waiting` and clears approved_at, the `soc revise` rule: new text is not the text that was
  // approved. network, kind and body are replaced by every call; only the campaign and name are
  // the key. The command prints the template's row without the body (`soc templates` shortens it,
  // and the text is what the operator just typed).
  async template() {
    if (rest[0] === 'render') return templateRender();
    const ref = need(flag('campaign'), '--campaign <id|name>');
    const name = need(flag('name'), '--name');
    const network = need(flag('network'), '--network');
    const kind = need(flag('kind'), '--kind');
    if (!TEMPLATE_KINDS.includes(kind)) {
      console.error(`--kind "${kind}": expected ${TEMPLATE_KINDS.join(', ')}`);
      process.exit(2);
    }
    const bodyFile = flag('body-file');
    const body = bodyFile ? fs.readFileSync(bodyFile, 'utf8').trim() : need(flag('body'), '--body or --body-file');
    const bad = placeholderProblem(body);
    if (bad !== null) {
      console.error(`body has a malformed placeholder "${bad}": a placeholder is {{field}} with field matching [a-z][a-z0-9_]*, and every {{ needs its }}`);
      process.exit(2);
    }
    // `rest.includes('--status')` and not `flag('status')` alone (lib/cli.mjs#makeFlag returns
    // undefined for a trailing flag), so a valueless --status is a refusal and never "leave it".
    const status = rest.includes('--status') ? flag('status') : null;
    if (status !== null && !['draft', 'waiting'].includes(status)) {
      console.error(`status "${status}" cannot be set on a template: a template is created and revised as draft or waiting`);
      process.exit(3);
    }
    // The network vocabulary is the `channels` table, read after every refusal above so those
    // still reach no database, and before the campaign lookup. A channel is a row: the seeds,
    // one the operator inserted, or one a dump restored all pass, and a refusal names the
    // table's own rows instead of a list a code change would have to keep true.
    const channels = await channelNames(q);
    if (!channels.includes(network)) {
      console.error(`--network "${network}": expected ${channels.join(', ')}`);
      process.exit(2);
    }
    const campaign = await campaignByRef(ref);
    out(await one(
      `insert into templates (campaign_id, name, network, kind, body, status)
       values ($1, $2, $3, $4, $5, coalesce($6::text, 'waiting'))
       on conflict (campaign_id, name) do update set
         network     = excluded.network,
         kind        = excluded.kind,
         body        = excluded.body,
         status      = case when $6::text is not null then $6::text
                            when templates.status = 'approved' then 'waiting'
                            else templates.status end,
         approved_at = null
       returning id, campaign_id, name, network, kind, status, approved_at, created_at`,
      [campaign.id, name, network, kind, body, status]));
  },

  // soc sent <id> --url <url of what was sent> [--outcome "..."] [--addon <name>]
  //
  // `--addon` attributes the report: the name is written onto BOTH rows the report creates (the
  // ledger row and the out-interaction), which is what makes `select addon, count(*) from ledger
  // group by addon` answerable. The per-add-on limits do NOT read that query -- they count the
  // OUT-INTERACTION, which carries `draft_id` and so reaches `drafts.sent_at`; see ADDON_PACE_SQL
  // above for why neither text stamp can serve as their clock. Optional by the same decision
  // as on commands.approved: bare `soc sent` is byte-identical to what it has always been and
  // stores NULL, which is what keeps the existing add-on working (scout-ext/lib/scout.mjs#markSent
  // calls `soc(['sent', id, '--url', url, '--outcome', outcome])` and names nobody).
  //
  // An UNREGISTERED name is refused with exit 3 and nothing written: a typo must never be stored as
  // an identity, and refusing is safe here only BECAUSE this report is a transaction -- the rollback
  // leaves the draft `approved`, so the add-on's retry succeeds once it registers. A PAUSED add-on
  // is NOT refused: it may already have published the message, and refusing the report would lose a
  // send from the ledger for good (it cannot retry while paused). That is slice 4's own decision --
  // the registry gate sits on the hand-out path, not on the reporting path.
  //
  // The lookup is cli.query, not one(): q()/one() go to the POOL, i.e. outside this transaction, and
  // the refusal must `rollback` before exiting or the draft stays locked until the connection drops.
  // ⚠️ `rest.includes('--addon')` and not `flag('addon')` alone -- lib/cli.mjs#makeFlag returns
  // undefined for a trailing flag, so the naive form silently stores NULL for `soc sent 1 --url x
  // --addon`. Resolved where `need(flag('url'), …)` sits: after the status check, before the writes,
  // so a usage refusal exits 2 with nothing committed.
  //
  // One report is one transaction on one connection (the frame of bin/import.mjs): connect, begin, the
  // guard SELECT with `for update`, the three writes, commit. Both status refusals roll back before they
  // return, a failed write rolls back in the catch, and the one refusal that does not — a missing `--url`,
  // where need() exits the process — drops the connection, which the server rolls back. Two things depend
  // on this:
  //   * the report cannot tear. A failing ledger or interactions INSERT used to leave the draft already
  //     committed as sent, with no ledger row and no out-interaction, and no command in the project can
  //     put such a row back: `soc sent` and `soc revise` both refuse a sent draft, so the add-on's own
  //     recovery line (`soc sent <id> --url …`) exited 3. Rolled back, the re-run succeeds.
  //   * the guard reads and writes the same row. `for update` holds the draft until commit, so two
  //     concurrent reports on one approved draft cannot both pass the status check and write two ledger
  //     rows (ledger has a bare bigserial PK: nothing there dedupes). The second one re-reads `sent`
  //     after the first commits and is refused.
  // q() and one() from lib/db.mjs go to the POOL, i.e. to some other connection: used here they would sit
  // outside this transaction and behave exactly as the untransactional version did. Every statement below
  // is cli.query(...), and a raw client has no one(), so the single-row read unwraps .rows itself.
  async sent() {
    const id = need(rest[0], 'id');
    const cli = await db.pool.connect();
    try {
      await cli.query('begin');
      const d = (await cli.query(`select * from drafts where id = $1 for update`, [id])).rows[0] ?? null;
      if (!d) { await cli.query('rollback'); return out('no such draft'); }
      if (d.status !== 'approved') {
        // The ONE non-approved case that is not a refusal: the identical report, repeated. An add-on that
        // lost the first receipt retries `soc sent <id> --url <same> [--addon <same>]` and gets the
        // existing receipt back with `already: true`, exit 0, nothing written. BOTH halves must match:
        // exit 3 on a second `soc sent` is also the only detector of two instances sending one draft
        // (docs/writing-an-add-on.md step 6), so a different url, a different add-on, bare-vs-named in
        // either direction, or no --url at all stays the status refusal below. Bare equals bare (null
        // == null). A malformed trailing `--addon` reads as undefined and so matches nothing.
        if (d.status === 'sent') {
          const url = flag('url');
          const addon = rest.includes('--addon') ? flag('addon') : null;
          if (url != null && url !== '' && url === d.sent_url && addon !== undefined && addon !== '') {
            const prior = (await cli.query(
              `select id, addon from interactions where draft_id = $1 and direction = 'out' order by ts, id limit 1`, [id])).rows[0] ?? null;
            if (prior && (prior.addon ?? null) === addon) {
              await cli.query('rollback');
              return out({ id: Number(id), status: 'sent', interaction: prior.id, already: true });
            }
          }
        }
        await cli.query('rollback');
        console.error(`draft ${id} has status "${d.status}", not approved: it cannot be marked as sent`);
        process.exit(3);
      }
      const url = need(flag('url'), '--url of what was sent');
      const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
      if (addon !== null) {
        const a = (await cli.query(`select name from addons where name = $1`, [addon])).rows[0] ?? null;
        if (!a) {
          await cli.query('rollback');
          console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
          process.exit(3);
        }
      }
      const iid = await recordSent(cli, d, { id, url, sentAt: null, outcome: flag('outcome'), addon });
      await cli.query('commit');
      out({ id: Number(id), status: 'sent', interaction: iid });
    } catch (e) {
      await cli.query('rollback').catch(() => {});  // the connection may already be gone; the error below is the one to report
      throw e;                                     // the top-level handler prints it and sets exit code 1
    } finally {
      cli.release();
    }
  },

  // soc mail-sent --file <path|->
  //
  // The way back from `scout_mail send --sent-out <journal>`: records each journal entry
  // ({thread, message_id, to, ledger?, sent_at}) against its draft, so a message that went out stops
  // being `approved` (and so stops being offered by `soc approved` / `soc mail-batch`) and `drafts.sent_at`
  // is when it LEFT, not when someone ran `soc sent`:
  //   soc mail-batch ... | scout_mail send - --send --sent-out sent.json; soc mail-sent --file sent.json
  // `--file -` is stdin. Console only: not in CONTRACT_FLAGS, `contract_version` untouched.
  //
  // The draft is `ledger.draft`; the entry's `thread` is not trusted. Per entry, through the SAME write
  // `soc sent` makes (recordSent): drafts.status = 'sent', sent_at = the journal's `sent_at`, sent_url =
  // `mid:` + the Message-ID without its angle brackets (RFC 2392 -- a convention, one line to change:
  // mailSentUrl), the ledger row and the out-interaction, whose minute stamp is the journal's UTC time.
  // A draft already `sent` with that same sent_url is `already` and nothing is written (the scout-244
  // retry contract), so re-running a file is a no-op.
  //
  // Refused, never guessed (the shape of `soc mail-batch`): an entry with no `ledger.draft`, no
  // message_id or an unparseable `sent_at` (exactly YYYY-MM-DDTHH:MM:SSZ, a real date); a draft that
  // does not exist; a draft that is not `approved` (revised, skipped or failed since: a human decides,
  // it is NEVER forced to sent); a `sent` draft with a different sent_url; a `ledger.network` or
  // `ledger.person` that disagrees with the draft's network / target_person. Refusals are listed and the
  // rest are applied, in ONE transaction (each draft locked `for update`, the connection the frame of
  // `soc sent`), so a database failure rolls the whole file back and the re-run is safe.
  // Prints {count, recorded, already, refused: [{message_id, reason, to, draft?, ...}]}; exit 0 when every
  // entry is recorded or already, 3 when any is refused (the complete result is still on stdout), 2 for
  // a missing or unreadable --file or a journal that is not a list of objects (nothing is written).
  async 'mail-sent'() {
    const file = need(flag('file'), '--file <path|->');
    let raw;
    try { raw = fs.readFileSync(file === '-' ? 0 : file, 'utf8'); }
    catch (e) { console.error(`--file ${file === '-' ? '(stdin)' : file}: ${e.message}`); process.exit(2); }
    let entries;
    try { entries = JSON.parse(raw.replace(/^\uFEFF/, '')); }
    catch (e) { console.error(`--file: not valid JSON (${e.message})`); process.exit(2); }
    if (!Array.isArray(entries) || entries.some(e => e === null || typeof e !== 'object' || Array.isArray(e))) {
      console.error('--file: expected a JSON list of objects (the `scout_mail send --sent-out` journal)');
      process.exit(2);
    }
    const result = { count: entries.length, recorded: 0, already: 0, refused: [] };
    if (!entries.length) return out(result);
    const cli = await db.pool.connect();
    try {
      await cli.query('begin');
      for (const e of entries) {
        const mid = typeof e.message_id === 'string' ? e.message_id : null;
        const refuse = (reason, more = {}) => result.refused.push({
          message_id: e.message_id ?? null, reason, to: e.to ?? null, ...more });
        const l = e.ledger !== null && typeof e.ledger === 'object' && !Array.isArray(e.ledger) ? e.ledger : {};
        if (typeof l.draft !== 'string' || !DRAFT_ID_SHAPE.test(l.draft)) {
          refuse(l.draft === undefined ? 'no ledger.draft: the draft this entry belongs to is not named' : 'ledger.draft is not a draft id', { draft: l.draft ?? null });
          continue;
        }
        const draft = normalizeDraftId(l.draft);
        const url = mid === null ? null : mailSentUrl(mid);
        if (url === null || url === 'mid:') { refuse('no message_id', { draft }); continue; }
        const sentAt = parseMailSentAt(e.sent_at);
        if (sentAt === null) { refuse(`unparseable sent_at ${JSON.stringify(e.sent_at ?? null)}: expected YYYY-MM-DDTHH:MM:SSZ`, { draft }); continue; }
        const d = (await cli.query(`select * from drafts where id = $1 for update`, [draft])).rows[0] ?? null;
        if (!d) { refuse('no such draft', { draft }); continue; }
        if (l.network !== undefined && l.network !== d.network) {
          refuse(`ledger.network ${JSON.stringify(l.network)} disagrees with the draft's network ${JSON.stringify(d.network)}`, { draft }); continue;
        }
        if (l.person !== undefined && l.person !== d.target_person) {
          refuse(`ledger.person ${JSON.stringify(l.person)} disagrees with the draft's target_person ${JSON.stringify(d.target_person)}`, { draft }); continue;
        }
        if (d.status === 'sent') {
          if (d.sent_url === url) result.already++;
          else refuse(`draft is already sent with a different sent_url (${JSON.stringify(d.sent_url)})`, { draft });
          continue;
        }
        if (d.status !== 'approved') { refuse(`draft has status "${d.status}", not approved: a human decides, it is not forced to sent`, { draft }); continue; }
        await recordSent(cli, d, { url, sentAt, outcome: null, addon: null });
        result.recorded++;
      }
      await cli.query('commit');
    } catch (e) {
      await cli.query('rollback').catch(() => {});
      throw e;
    } finally {
      cli.release();
    }
    out(result);
    if (result.refused.length) process.exitCode = 3;
  },

  // soc failed <id> --reason "..." [--addon <name>]   — an approved draft whose send attempt did NOT go out
  //
  // The third report an add-on must be able to make, beside `sent` (done) and `inbound` (reply
  // received). Without it a failed attempt left the draft `approved`, so `soc approved` kept
  // offering it, the approval screens still read "the agent will send it", and the reason lived
  // only in the add-on's own state file.
  //
  // The draft goes back to `waiting` with `approved_at` cleared — the same pair `soc revise` and
  // both edit routes already write for "this needs the approver again" — so the approval gate gets
  // STRICTER, not looser: a failed attempt costs the add-on its approval until a human grants it
  // again, and the human's existing Approve (retry) and Skip (give up, with a reason) both apply.
  // No sixth status, so nothing that branches on status has to learn one.
  //
  // NO ledger row and NO interactions row: nothing went out, and `ledger` is the send log — one
  // row per publication. This is the only report of the three that records no outbound anything.
  //
  // `--addon <name>` records WHO reported the failure, on the same terms as commands.sent:
  // optional (a bare report stores NULL), an unregistered name refused with exit 3 and nothing
  // written, a PAUSED add-on accepted and attributed — the registry gate sits on the hand-out
  // path (commands.approved), not on the reporting path, so a paused add-on can still hand a
  // failed attempt back. The name lands in `drafts.fail_addon`, the THIRD last-attempt column
  // beside fail_reason/failed_at: the next report overwrites it exactly as it overwrites the
  // reason, and an unattributed report after an attributed one sets it back to NULL — it is the
  // LAST attempt's author, not history. Like those two, nothing clears it on re-approval, so a
  // later successful `soc sent` leaves the trio standing (slice 2's recorded out-of-scope
  // decision, which this column follows).
  //
  // ⚠️ Only for an attempt that did not go out. A send that DID go out and whose report failed
  // (scout-ext's runner calls that "SENT BUT NOT RECORDED") must never come through here: handing
  // that draft back to `waiting` would re-offer a message that is already published. Its recovery
  // is `soc sent <id> --url …`, which reports the send that happened.
  //
  // One report is one transaction on one connection — the frame `bin/import.mjs` uses: connect,
  // begin, the guard SELECT with `for update`, the one write, commit, and `rollback` in the catch.
  // `for update` holds the draft until commit, so a report racing another writer re-reads the
  // committed status and is refused rather than resurrecting a draft that has since been sent or
  // skipped. q() and one() from lib/db.mjs go to the POOL — another connection — so every statement
  // here is cli.query(...), and a raw client has no one(): the single-row read unwraps .rows itself.
  // (scout-101 put `commands.sent` on this same frame, for the same two reasons.)
  async failed() {
    const id = need(rest[0], 'id');
    const cli = await db.pool.connect();
    try {
      await cli.query('begin');
      const d = (await cli.query(`select * from drafts where id = $1 for update`, [id])).rows[0] ?? null;
      if (!d) { await cli.query('rollback'); return out('no such draft'); }
      if (d.status !== 'approved') {
        // The ONE non-approved case that is not a refusal: the identical failure report, repeated. A
        // successful report leaves the draft `waiting` with approved_at null and the trio fail_reason /
        // failed_at / fail_addon written, so an add-on that lost the receipt and retries meets exactly
        // that row. When --reason equals the stored fail_reason EXACTLY (no trimming) and the named
        // add-on equals fail_addon (bare == bare, null == null; a malformed trailing `--addon` reads as
        // undefined and matches nothing), the existing receipt comes back with `already: true`, exit 0,
        // and NOTHING is written: failed_at is not refreshed. Every other non-approved case keeps the
        // exit-3 refusal below: sent, skipped, a waiting draft with no failure recorded, a different
        // reason or add-on, bare-vs-named in either direction, or no --reason at all (a missing --reason
        // here is a status refusal, not exit 2, as a missing --url is on commands.sent; need(flag('reason'))
        // stays in the approved path). A human who re-approved the draft makes the next report a NEW
        // failure (the approved path); a draft revised or skipped after the report answers already: true
        // only while the stored trio still matches, which records nothing.
        if (d.status === 'waiting' && d.approved_at == null && d.failed_at != null) {
          const reason = flag('reason');
          const addon = rest.includes('--addon') ? flag('addon') : null;
          if (reason != null && reason !== '' && reason === d.fail_reason
              && addon !== undefined && addon !== '' && addon === (d.fail_addon ?? null)) {
            await cli.query('rollback');
            return out({ id: Number(id), status: 'waiting', already: true });
          }
        }
        await cli.query('rollback');
        console.error(`draft ${id} has status "${d.status}", not approved: there is no send attempt to report as failed`);
        process.exit(3);
      }
      const reason = need(flag('reason'), '--reason why the send attempt did not go out');
      // `rest.includes('--addon')` and not `flag('addon')` alone (lib/cli.mjs#makeFlag returns
      // undefined for a trailing flag), and the lookup stays inside this transaction: the refusal
      // must `rollback` before exiting, or the `for update` row lock holds until the connection
      // drops. Same shape as commands.sent.
      const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
      if (addon !== null) {
        const a = (await cli.query(`select name from addons where name = $1`, [addon])).rows[0] ?? null;
        if (!a) {
          await cli.query('rollback');
          console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
          process.exit(3);
        }
      }
      await cli.query(
        `update drafts set status = 'waiting', approved_at = null, fail_reason = $2, failed_at = now(), fail_addon = $3 where id = $1`,
        [id, reason, addon]);
      await cli.query('commit');
      out({ id: Number(id), status: 'waiting' });
    } catch (e) {
      await cli.query('rollback').catch(() => {});  // the connection may already be gone; the error below is the one to report
      throw e;                                     // the top-level handler prints it and sets exit code 1
    } finally {
      cli.release();
    }
  },

  // soc inbound --network linkedin --person id | --address <a> --text "..." --url ... [--id key] [--reply-to interaction_id | --draft draft_id] [--kind ...] [--ts ...] [--note ...] [--addon <name>]
  // soc inbound --file <path|-> [--addon <name>]     a JSONL batch of the same reports, one transaction (see inboundBatch)
  //
  // The reply-received report, and the one report of the three an add-on genuinely retries: a network
  // read that saw the same reply twice, a crashed run resumed, an operator re-running the line by hand.
  // The retry is a no-op instead of a second reply, by the convention `commands.sent` already follows
  // for the out-interaction it writes:
  //   * the default id is DETERMINISTIC — a short sha256 digest over the report's own content (network,
  //     ts, kind, person, url, reply-to, text), NUL-joined so two fields cannot run together — in place
  //     of the random suffix it used to carry, which was the only nondeterministic write key in the non-test tree.
  //   * `on conflict (id) do nothing`, so a report that already landed is reported, not refused. Before
  //     this an add-on that passed its own --id got exit 1 and a duplicate-key error indistinguishable
  //     from a real failure, and one that passed none silently stored a second copy of the same reply —
  //     knowledge scout-2 calls `interactions` "every message in/out", one row per message.
  // `inserted` says which of the two happened, so a retry concludes without parsing an error: exit 0
  // either way, `inserted: false` meaning this report was already in.
  //
  // The default `ts` is UTC to the minute and is PART of the digest, so an unkeyed retry a minute later
  // still mints a new id. That is deliberate: a time-free digest would collapse two genuinely different
  // replies carrying the same text from the same person on the same post into one row, and Scout cannot
  // tell a repeated report from a repeated message without a platform id — so the default is
  // conservative in the direction that never loses a real reply. `--id` is the caller's own idempotency
  // key and closes the window for good.
  //
  // `--addon` attributes the in-interaction, on the same terms as commands.sent: optional (bare
  // `inbound` stores NULL), an unregistered name refused with exit 3 and no row, a PAUSED add-on
  // accepted and attributed. ⚠️ The guard here is NOT commands.sent's code: the single-report path is a
  // single pooled insert, with no transaction, no `cli` and nothing to roll back, so the lookup is
  // a plain one() and the refusal is the message plus process.exit(3). It is resolved before the
  // insert, so a refusal -- usage (exit 2, trailing `--addon`) or registry (exit 3) -- writes
  // nothing. `addon` is deliberately NOT part of the id digest: who reported a reply does not make
  // it a different reply, so a retry naming the add-on is still the same row and still answers
  // `inserted: false` with its first report's attribution intact (`do nothing` updates no column).
  async inbound() {
    if (rest.includes('--file')) return inboundBatch();
    const ts = flag('ts', currentMinute());
    const network = need(flag('network'), '--network');
    const kind = flag('kind', 'reply');
    let person = flag('person');
    const address = rest.includes('--address') ? need(flag('address'), '--address <a>') : null;
    if (address !== null) {
      if (address.trim() === '') { console.error('required: --address <a>'); process.exit(2); }
      if (rest.includes('--person')) {
        console.error('--address and --person both name who the reply is from: give one');
        process.exit(2);
      }
    }
    const url = flag('url');
    let replyTo = flag('reply-to');
    const text = need(flag('text'), '--text');
    const note = flag('note');
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    // Usage refusals (exit 2) before anything is read; the registry and draft refusals (exit 3) after.
    const draft = rest.includes('--draft') ? need(flag('draft'), '--draft <id>') : null;
    if (draft !== null) {
      if (rest.includes('--reply-to')) {
        console.error('--draft and --reply-to both name what the reply answers: give one');
        process.exit(2);
      }
      if (!DRAFT_ID_SHAPE.test(draft)) {
        console.error(`--draft must be a draft id (digits), got ${JSON.stringify(draft)}`);
        process.exit(2);
      }
    }
    if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
      console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
      process.exit(3);
    }
    if (address !== null) {
      person = (await resolveAddressPersons(db.pool, [{ network, address }])).get(addressKey(network, address));
      if (person == null) {
        console.error(`no contact point for ${network} address ${JSON.stringify(address)} (nothing was written)`);
        process.exit(3);
      }
    }
    if (draft !== null) {
      const did = normalizeDraftId(draft);
      const res = await resolveDraftReplies(db.pool, [did]);
      if (res.missing.length) { console.error(`no such draft ${did}`); process.exit(3); }
      if (res.unsent.length) { console.error(`draft ${did} has no out-interaction: it was never reported sent`); process.exit(3); }
      replyTo = res.map.get(did);
    }
    const id = flag('id', inboundId({ network, ts, kind, person, url, replyTo, text }));
    const rows = await q(`${INBOUND_INSERT} returning id`,
      [id, ts, network, kind, person, url, replyTo, text, note, addon]);
    out({ id, inserted: rows.length === 1 });
  },

  // soc outbound --network <channel> (--person <id> | --address <a>) --text "..." [--kind <k>] [--ts "YYYY-MM-DD HH:MM"] [--url <u>] [--note <n>] [--campaign <id|name>] [--id <key>]
  // soc outbound --file <path|->   a JSONL batch of the same messages, one transaction (see outboundBatch)
  //
  // A message the operator wrote and sent THEMSELVES (a channel with no sender is ordinary): the
  // out-interaction with NO draft, which `soc sent` never writes (it always carries a draft_id) and
  // `soc inbound` writes the other direction of. Before this door only a hand-built interactions.jsonl
  // import could create one. Console only: NOT in CONTRACT_FLAGS, so contract_version is untouched (as
  // `soc contact` and `soc person`). It only RECORDS the message: no lead stage change, no draft, no
  // ledger row and no add-on attribution (addon stays NULL). What reads it: `soc funnel` and
  // `soc leads --untouched` count it as written-to (HAND_SENT_SINCE_STAGE) and `soc needs-reply` drops a
  // person whose latest interaction it now is.
  //   * The person is named as `soc inbound` names it: --person (must exist in `people`, else exit 3) or
  //     --address, resolved through contact_points by resolveAddressPersons (no contact point is exit 3,
  //     nothing written). Both, or neither, is exit 2.
  //   * --network must be a row of `channels` (channelNames), else exit 2 naming the rows.
  //   * --ts must be a REAL minute stamp, `YYYY-MM-DD HH:MM` (a `T` accepted and stored as a space, so
  //     the two spellings are one row), else exit 2: an approximate `~` stamp is never counted by
  //     HAND_SENT_SINCE_STAGE, so it would be a row the funnel silently ignores. Approximate history
  //     stays on the importer. Default: currentMinute().
  //   * --kind is one of the drafts kinds (TEMPLATE_KINDS; default `dm`), else exit 2.
  //   * The id is interactionId({direction: 'out', ...}) unless --id is given, `on conflict (id) do
  //     nothing`: the same report twice is ONE row and the second answers inserted:false.
  //   * --campaign goes through campaignByRef (unknown is exit 3); without it campaign_id is NULL.
  async outbound() {
    if (rest.includes('--file')) return outboundBatch();
    const network = need(flag('network'), '--network');
    const text = need(flag('text'), '--text');
    const address = rest.includes('--address') ? need(flag('address'), '--address <a>') : null;
    const hasPerson = rest.includes('--person');
    if (address !== null && address.trim() === '') { console.error('required: --address <a>'); process.exit(2); }
    if (address !== null && hasPerson) {
      console.error('--address and --person both name who the message went to: give one');
      process.exit(2);
    }
    if (address === null && !hasPerson) {
      console.error('required: --person <id> or --address <a>');
      process.exit(2);
    }
    let person = hasPerson ? need(flag('person'), '--person <id>') : null;
    const kind = rest.includes('--kind') ? need(flag('kind'), '--kind') : 'dm';
    if (!TEMPLATE_KINDS.includes(kind)) {
      console.error(`--kind "${kind}": expected ${TEMPLATE_KINDS.join(', ')}`);
      process.exit(2);
    }
    let ts = currentMinute();
    if (rest.includes('--ts')) {
      const raw = need(flag('ts'), '--ts "YYYY-MM-DD HH:MM"');
      ts = realMinuteStamp(raw);
      if (ts === null) {
        console.error(`--ts ${JSON.stringify(raw)}: expected a real minute stamp "YYYY-MM-DD HH:MM" (an approximate stamp is never counted by soc funnel)`);
        process.exit(2);
      }
    }
    const url = flag('url');
    const note = flag('note');
    const idFlag = rest.includes('--id') ? need(flag('id'), '--id <key>') : null;
    const ref = rest.includes('--campaign') ? need(flag('campaign'), '--campaign <id|name>') : null;
    // Usage refusals above reach no database; the channel vocabulary is the `channels` table, so it is
    // read next (exit 2), then the state refusals (exit 3).
    const channels = await channelNames(q);
    if (!channels.includes(network)) {
      console.error(`--network "${network}": expected ${channels.join(', ')}`);
      process.exit(2);
    }
    if (address !== null) {
      person = (await resolveAddressPersons(db.pool, [{ network, address }])).get(addressKey(network, address));
      if (person == null) {
        console.error(`no contact point for ${network} address ${JSON.stringify(address)} (nothing was written)`);
        process.exit(3);
      }
    } else if (!await one(`select 1 from people where id = $1`, [person])) {
      console.error(`no such person ${person}`);
      process.exit(3);
    }
    const campaign = ref === null ? null : await campaignByRef(ref);
    const id = idFlag ?? interactionId({ direction: 'out', network, ts, kind, person, url, text });
    const rows = await q(
      `insert into interactions (id, ts, network, direction, kind, person, post_url, text, note, campaign_id)
       values ($1,$2,$3,'out',$4,$5,$6,$7,$8,$9)
       on conflict (id) do nothing returning id`,
      [id, ts, network, kind, person, url, text, note, campaign === null ? null : campaign.id]);
    out({ id, inserted: rows.length === 1 });
  },

  // soc unrecorded [--status flagged|dismissed|filed] | --file <path|-> | confirm <id> [--person <id>] | dismiss <id>
  // See the block above unrecordedBatch. Read-only list (default flagged), oldest first.
  async unrecorded() {
    if (rest.includes('--file')) return unrecordedBatch();
    if (rest[0] === 'confirm') return unrecordedConfirm();
    if (rest[0] === 'dismiss') return unrecordedDismiss();
    if (rest.length && rest[0] !== '--status') {
      console.error(`unrecorded: unknown argument ${rest[0]}; expected --status <s>, --file <path|->, confirm <id> or dismiss <id>`);
      process.exit(2);
    }
    if (rest.length > 2) { console.error(`unexpected ${rest[2]} for soc unrecorded`); process.exit(2); }
    const status = rest.includes('--status') ? need(flag('status'), '--status') : 'flagged';
    if (!UNRECORDED_STATUSES.includes(status)) {
      console.error(`--status "${status}": expected ${UNRECORDED_STATUSES.join(', ')}`);
      process.exit(2);
    }
    out(await q(
      `select id, ts, to_addrs, subject, candidate_person, status from unrecorded_sends
        where status = $1 order by ts, id`, [status]));
  },

  // soc question --id q-005 --asker person --question "..." --to-us true --topic "..." [--answer "..."]
  async question() {
    const id = flag('id') ?? 'q-' + String((await one(`select count(*)+1 as n from questions`)).n).padStart(3, '0');
    await q(`insert into questions (id, date, network, asker, asker_role, to_us, question, context, source, url, topic, yatfa_answer, status)
             values ($1, coalesce($2::date, current_date), $3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13)`,
      [id, flag('date'), need(flag('network'), '--network'), flag('asker'), flag('role'), flag('to-us') === 'true',
       need(flag('question'), '--question'), flag('context'), flag('source'), flag('url'), flag('topic'),
       flag('answer'), flag('status', 'watching')]);
    out({ id });
  },

  // soc person --id x --name ... --network ... [--status s] [--relevance r] [--attr key=value]... [--attrs '{"key":"value"}'] [--unset key]... [--addon <name>]
  // upsert: for an existing person only --status (always; without it the status resets to "watching") and --relevance (only if given); --name and the other fields are left unchanged
  //
  // PER-TARGET ATTRIBUTES (`people.attributes`, schema.sql): storage only -- nothing approves or
  // sends from them, and the one reader is the read-only `soc template render` preview. `--attr key=value` (repeatable, split at the FIRST `=`, so a value
  // may contain one) and `--attrs '<json object>'` both set string values; when both name a key,
  // `--attr` wins. Keys follow the template placeholder syntax `[a-z][a-z0-9_]*` and values must be
  // strings. Everything is validated before the first query: a bad token is a usage refusal (exit
  // 2) naming it, and nothing is written.
  //   * MERGE, never replace: supplied keys are laid over the stored object (`attributes || $n`),
  //     so an earlier key survives a later call that does not name it.
  //   * CLEARING a key: `--unset key` (repeatable) removes it. An empty value (`--attr topic=`) is
  //     a stored empty string, NOT a removal. A key both set and unset in one call is refused.
  //   * When attributes are supplied (or unset) WITHOUT --status, an EXISTING person's status is
  //     left untouched -- the status reset above is the behaviour of a bare `soc person` only, which
  //     stays byte for byte what it was. A NEW person is still created as "watching".
  //
  // PERSON RESEARCH (`people.location/timezone/role/company/job_hunting/researched_at`, schema.sql):
  // storage only; collection stays in the private add-on. `--location`, `--timezone` (an IANA name,
  // stored as typed), `--role`, `--company`, `--job-hunting true|false` and `--researched-at <ISO 8601>`.
  //   * On an existing person each given flag refreshes only its own column (coalesce(excluded,
  //     stored), like `soc post`); no flag clears a column.
  //   * Any of the six WITHOUT --status leaves an existing person's status alone, exactly like the
  //     attribute flags. A new person is still created `watching`.
  //   * If any of the five value flags is given and --researched-at is not, researched_at = now();
  //     --researched-at alone is allowed ("looked, found nothing") and stamps only that column.
  //   * An empty value, a trailing valueless flag, an unknown or offset --timezone, a bad
  //     --job-hunting and an unparseable --researched-at are exit 2, decided before the first query.
  //
  // ADD-ON ATTRIBUTION (`people.addon`, schema.sql): `--addon <name>` names the registered add-on (an
  // importer or enricher) that wrote the row, as `soc post --addon` does. A trailing --addon is exit 2,
  // an unregistered name is exit 3 before any write, and a paused add-on is still accepted (the
  // registry's stop sits on the hand-out alone). On an existing person the conflict arm is
  // coalesce(excluded.addon, people.addon): the last-named add-on re-attributes, a run with no --addon
  // keeps the stored name -- including a research-flag-only run, which attributes an existing person.
  // Output stays `ok`. `soc person` is not in CONTRACT_FLAGS: contract_version is untouched.
  //
  // NETWORK CONTACT POINT (`contact_points`, schema.sql): the same statement also files the person's
  // contact point on `--network` (a data-modifying CTE, so the person and the contact point are
  // written atomically), by the rule of the schema.sql backfill: address = trimmed profile, else the
  // id; one per (person, network); `created_at` is the person's own; `addon` stays NULL (`--addon` is
  // not copied). A contact point already filed on that channel (`soc contact`, a restore) is left as
  // filed, and an address another person already holds on that channel
  // (contact_points_channel_address_uniq) is skipped, never an error: the person is still stored.
  // Re-running for an existing person adds nothing when the contact point exists and files the
  // missing one otherwise. `people.network` is untouched and the output stays `ok`.
  async person() {
    const { set, unset } = attributeFlags();
    const location = optionalValue('location', '<text>');
    const timezone = timezoneFlag();
    const role = optionalValue('role', '<text>');
    const company = optionalValue('company', '<text>');
    const jobHunting = jobHuntingFlag();
    const researchedAt = isoFlag('researched-at');
    const valuesGiven = [location, timezone, role, company, jobHunting].some(v => v !== null);
    const researchGiven = valuesGiven || researchedAt !== null;
    const attrsGiven = Object.keys(set).length > 0 || unset.length > 0 || researchGiven;
    const statusGiven = rest.includes('--status');
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    const id = need(flag('id'), '--id');
    const name = need(flag('name'), '--name');
    const network = need(flag('network'), '--network');
    if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
      console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
      process.exit(3);
    }
    await q(`with p as (
             insert into people (id, name, network, profile, headline, followers, segment, relevance, first_seen, status, attributes,
                                 location, timezone, role, company, job_hunting, researched_at, addon)
             values ($1,$2,$3,$4,$5,$6,$7,$8, current_date, $9, $10::jsonb,
                     $14, $15, $16, $17, $18::boolean,
                     coalesce($19::timestamptz, case when $20::boolean then now() end), $21)
             on conflict (id) do update set
               status = case when $11::boolean or not $12::boolean then excluded.status else people.status end,
               relevance = coalesce(excluded.relevance, people.relevance),
               attributes = (people.attributes - $13::text[]) || $10::jsonb,
               location = coalesce(excluded.location, people.location),
               timezone = coalesce(excluded.timezone, people.timezone),
               role = coalesce(excluded.role, people.role),
               company = coalesce(excluded.company, people.company),
               job_hunting = coalesce(excluded.job_hunting, people.job_hunting),
               researched_at = coalesce(excluded.researched_at, people.researched_at),
               addon = coalesce(excluded.addon, people.addon)
             returning id, network, profile, created_at)
             insert into contact_points (person, channel, address, created_at)
             select id, network, coalesce(nullif(btrim(profile), ''), id), created_at from p
             where network ~ '^[a-z][a-z0-9_-]*$'
               and not exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = p.network)
             on conflict do nothing`,
      [id, name, network, flag('profile'),
       flag('headline'), flag('followers'), flag('segment'), flag('relevance'), flag('status', 'watching'),
       JSON.stringify(set), statusGiven, attrsGiven, unset,
       location, timezone, role, company, jobHunting, researchedAt, valuesGiven, addon]);
    out('ok');
  },

  // soc people [--network <n>] [--status <s>] [--addon <name>] [--unresearched | --researched-before <ISO 8601>] [--published-since <ISO 8601>] [--no-contact-point] [--limit <n>]
  //
  // Read-only: a JSON array of people with their research columns, least recently researched first:
  // researched_at ascending, never-researched (NULL) rows FIRST, id as the tiebreak. --unresearched
  // is researched_at IS NULL. --researched-before is an EXCLUSIVE upper bound on researched_at and
  // therefore leaves out never-researched rows (--unresearched asks for those); giving both is exit
  // 2. Default --limit 50, at most 500; anything else is exit 2.
  //
  // Every row ends with last_published_at: the max published_at over ALL of the person's stored posts
  // (comments and reposts included, as `soc dossier` defines it), NULL when the person has no dated
  // post. --published-since is an INCLUSIVE lower bound on it (like `soc posts --since`), so a person
  // with only undated posts, or none, never matches. It composes by AND with the other filters and
  // --limit applies after it. STORAGE READOUT ONLY: nothing reads it to approve or send, and it is
  // not part of the add-on contract.
  //
  // The LAST key of every row is `addon`: the add-on `soc person --addon` attributed the person to, or
  // null (no --addon, or stored before attribution). `--addon <name>` keeps only the people that add-on
  // attributed, on the terms of `soc posts --addon`: a value is required (a trailing flag is exit 2),
  // an unregistered name is exit 3, a paused add-on is accepted, it ANDs with the other filters before
  // --limit, and a person with a NULL addon never matches.
  //
  // --network keeps a person filed on that network (people.network) OR holding a contact point on that
  // channel, whatever the contact point's status. EXISTS, never a join, so a person with two matching
  // contact points is one row; the `network` key still prints people.network and `channels` (right after it)
  // lists every channel the person is reached on: people.network UNION their contact_points.channel, sorted,
  // distinct, any contact-point status, never null (the expression `soc leads` prints), so a row says why it matched. A strict superset of the
  // old people.network match; `needs-reply` and `waiting-on-them` answer --network the same way.
  //
  // --no-contact-point (boolean) keeps only the people whose OWN network has no contact point:
  // NOT EXISTS (a contact_points row with person = p.id and channel = p.network), a contact point of any
  // status counting as present. These are the people the schema.sql backfill could not file for: two people
  // sharing a profile collide on contact_points_channel_address_uniq and the later one keeps only
  // people.network. It is the read that must be EMPTY before people.network can be dropped. It ANDs with
  // every other filter and --limit applies after it; the row shape is unchanged (no key is added). To see who
  // holds the address a listed person collides with, look the profile up with `soc contacts --channel <network>
  // --address <profile>`; resolve a collision with `soc merge-person`. Console readout only: not in
  // CONTRACT_FLAGS, contract_version untouched.
  async people() {
    const network = optionalValue('network', '<network>');
    const status = optionalValue('status', '<status>');
    const unresearched = rest.includes('--unresearched');
    const noContactPoint = rest.includes('--no-contact-point');
    const before = isoFlag('researched-before');
    const publishedSince = isoFlag('published-since');
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    if (unresearched && before !== null) usage('--unresearched and --researched-before cannot be combined: --unresearched is researched_at IS NULL, --researched-before excludes those rows');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
      console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
      process.exit(3);
    }
    out(await q(
      `select p.id, p.name, p.network,
              coalesce((select array_agg(distinct u.channel order by u.channel)
                         from (select p.network as channel
                               union select cp.channel from contact_points cp where cp.person = p.id) u
                        where u.channel is not null), '{}') as channels,
              p.status, p.segment, p.location, p.timezone, p.role, p.company,
              p.job_hunting, p.researched_at, lp.last_published_at, p.addon
         from people p
         left join (select person, max(published_at) as last_published_at from posts group by person) lp
           on lp.person = p.id
        where ($1::text is null or p.network = $1
               or exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = $1))
          and ($2::text is null or p.status = $2)
          and (not $3::boolean or p.researched_at is null)
          and ($4::timestamptz is null or p.researched_at < $4::timestamptz)
          and ($6::timestamptz is null or lp.last_published_at >= $6::timestamptz)
          and ($7::text is null or p.addon = $7)
          and (not $8::boolean
               or not exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = p.network))
        order by p.researched_at asc nulls first, p.id
        limit $5`,
      [network, status, unresearched, before, limit, publishedSince, addon, noContactPoint]));
  },

  // soc needs-reply [--campaign <id|name>] [--network <n>] [--limit <n>]
  //
  // Read-only: the "needs a human next" worklist as a JSON array, one row per PERSON (not per
  // message): people whose latest interaction is inbound and to whom no open draft is addressed.
  // The columns after id/name/network/channels/status come from that latest interaction, which is inbound by
  // definition: last_in_ts, last_in_id, campaign_id (that message's own campaign, null if none) and
  // text. Oldest waiting first (last_in_ts asc, last_in_id asc); --limit defaults to 50, at most 500,
  // anything else exit 2 (as `soc people`).
  //
  // THE DEFINITION IS COPIED FROM THE DJANGO ADMIN, deliberately (two runtimes): web-django/social/
  // admin.py `_awaiting_reply_people` (its `_last_direction` -- the latest message by `ts desc, id
  // desc` -- and `_has_open_draft`, where open is `queue.OPEN_STATUSES` = waiting|approved; a
  // `draft`-status row does NOT hide a person) and, for --campaign, `_contacted_in` (a SENT draft of
  // the campaign addressed to the person, or an `out` interaction naming the campaign). The count of
  // rows without --limit equals `CampaignsAdmin.people_needing_reply`. test/soc-needs-reply.test.mjs
  // mirrors web-django/tests/test_admin_campaigns.py; change the two together.
  //   * `interactions.person` has no foreign key: only people that exist in `people` appear.
  //   * `channels` (right after `network`, which still prints people.network) is every channel the person is
  //     reached on: people.network UNION their contact_points.channel, sorted, distinct, any contact-point status,
  //     never null; the same correlated subselect `soc leads` prints, so several contact points never multiply rows.
  //   * "latest" is a TEXT sort on `ts`, so an approximate `~` stamp sorts last.
  //   * An unknown --campaign is exit 3 (campaignByRef). Storage readout only: nothing reads it to
  //     approve or send, and it is not in CONTRACT_FLAGS (contract_version is untouched).
  async 'needs-reply'() {
    const ref = optionalValue('campaign', '<id|name>');
    const network = optionalValue('network', '<network>');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    const campaign = ref === null ? null : await campaignByRef(ref);
    out(await q(
      `select p.id, p.name, p.network,
              coalesce((select array_agg(distinct u.channel order by u.channel)
                         from (select p.network as channel
                               union select cp.channel from contact_points cp where cp.person = p.id) u
                        where u.channel is not null), '{}') as channels,
              p.status,
              li.ts as last_in_ts, li.id as last_in_id, li.campaign_id, li.text
         from people p
         join lateral (select i.id, i.ts, i.direction, i.campaign_id, i.text
                         from interactions i
                        where i.person = p.id
                        order by i.ts desc, i.id desc
                        limit 1) li on true
        where li.direction = 'in'
          and not exists (select 1 from drafts d
                           where d.target_person = p.id and d.status in ('waiting', 'approved'))
          and ($1::text is null or p.network = $1
               or exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = $1))
          and ($2::bigint is null
               or exists (select 1 from drafts d
                           where d.target_person = p.id and d.campaign_id = $2::bigint and d.status = 'sent')
               or exists (select 1 from interactions o
                           where o.person = p.id and o.direction = 'out' and o.campaign_id = $2::bigint))
        order by li.ts asc, li.id asc
        limit $3`,
      [network, campaign === null ? null : campaign.id, limit]));
  },

  // soc waiting-on-them [--campaign <id|name>] [--network <n>] [--quiet-days <n>] [--limit <n>]
  //
  // Read-only: the other half of the worklist `needs-reply` starts, as one JSON array with one row
  // per PERSON: people WE wrote to who went quiet. A sibling of `needs-reply`, whose conventions it
  // copies exactly: the same latest-interaction lateral join (`order by i.ts desc, i.id desc limit
  // 1`), the same open-draft rule (`waiting`|`approved` hides a person, a `draft`-status row does
  // not), the same two EXISTS arms for --campaign (a SENT draft of it addressed to the person, or an
  // `out` interaction naming it), --network, --limit (default 50, 1..500, else exit 2) and an
  // unknown campaign as exit 3 (campaignByRef).
  //
  // Population: the person's latest interaction is `out`; no `waiting`/`approved` draft is addressed
  // to them; and NO contact point of theirs is `bounced` or `opted_out`. That last rule is
  // deliberately WIDER than the Django admin's «waiting on them» filter (web-django/social/admin.py
  // `WhoseTurnFilter`), which has no age, does not hide people with a follow-up already queued and
  // ignores contact points; the admin filter is untouched. Chasing an opt-out must never be invited.
  //
  // Keys, in order: id, name, network, channels, status, last_out_ts, last_out_id, campaign_id (that last out
  // message's own campaign, null if none), last_sent_at, days_quiet.
  //   * `last_sent_at` = max(drafts.sent_at) over the person's `sent` drafts of ANY campaign,
  //     printed as `soc progress` prints it. `days_quiet` = floor(days since it) as an int on the
  //     DATABASE clock, null when there is no sent draft.
  //   * The age is NEVER taken from `interactions.ts`: it is free text (`~` approximate stamps,
  //     imported history), shown only as `last_out_ts`.
  //   * --quiet-days <n> (whole number 1..3650, else exit 2 before any query) keeps only rows with
  //     `last_sent_at <= now() - n days`, again on the database clock, never Date.now(). A null
  //     `last_sent_at` (an out message from `soc import` with no sent draft) is an UNKNOWN age: it
  //     is excluded with the flag and listed after every dated row without it.
  //   * Order: last_sent_at asc nulls last, last_out_ts asc, last_out_id asc; --limit trims after.
  //   * "latest" is a TEXT sort on `ts`, so a `~` stamp sorts last and can mask a real later reply;
  //     inherited from needs-reply and the admin, documented and not fixed.
  //   * `channels` (right after `network`, which still prints people.network) is every channel the person is
  //     reached on: people.network UNION their contact_points.channel, sorted, distinct, never null. ANY
  //     contact-point status counts, so a bounced address is still listed there (the person is excluded from
  //     this worklist by the rule above all the same).
  //   * `interactions.person` has no foreign key: only people that exist in `people` appear.
  // Storage readout only: nothing reads it to approve or send, it is not in CONTRACT_FLAGS and
  // contract_version is untouched.
  async 'waiting-on-them'() {
    const ref = optionalValue('campaign', '<id|name>');
    const network = optionalValue('network', '<network>');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    let quietDays = null;
    if (rest.includes('--quiet-days')) {
      const v = need(flag('quiet-days'), '--quiet-days <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 3650) usage(`--quiet-days "${v}": expected a whole number from 1 to 3650`);
      quietDays = Number(v);
    }
    const campaign = ref === null ? null : await campaignByRef(ref);
    out(await q(
      `select p.id, p.name, p.network,
              coalesce((select array_agg(distinct u.channel order by u.channel)
                         from (select p.network as channel
                               union select cp.channel from contact_points cp where cp.person = p.id) u
                        where u.channel is not null), '{}') as channels,
              p.status,
              lo.ts as last_out_ts, lo.id as last_out_id, lo.campaign_id,
              ls.last_sent_at,
              floor(extract(epoch from now() - ls.last_sent_at) / 86400)::int as days_quiet
         from people p
         join lateral (select i.id, i.ts, i.direction, i.campaign_id
                         from interactions i
                        where i.person = p.id
                        order by i.ts desc, i.id desc
                        limit 1) lo on true
         left join lateral (select max(d.sent_at) as last_sent_at
                              from drafts d
                             where d.target_person = p.id and d.status = 'sent') ls on true
        where lo.direction = 'out'
          and not exists (select 1 from drafts d
                           where d.target_person = p.id and d.status in ('waiting', 'approved'))
          and not exists (select 1 from contact_points cp
                           where cp.person = p.id and cp.status in ('bounced', 'opted_out'))
          and ($1::text is null or p.network = $1
               or exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = $1))
          and ($2::bigint is null
               or exists (select 1 from drafts d
                           where d.target_person = p.id and d.campaign_id = $2::bigint and d.status = 'sent')
               or exists (select 1 from interactions o
                           where o.person = p.id and o.direction = 'out' and o.campaign_id = $2::bigint))
          and ($3::int is null or ls.last_sent_at <= now() - $3::int * interval '1 day')
        order by ls.last_sent_at asc nulls last, lo.ts asc, lo.id asc
        limit $4`,
      [network, campaign === null ? null : campaign.id, quietDays, limit]));
  },

  // soc leads [--stage <s>] [--stage-before <ISO 8601>] [--untouched] [--limit <n>]
  //
  // Read-only: one JSON array, one row per LEAD, answering "who accepted and has not been written
  // to" by a query (`--stage connected --untouched`). Keys, in order: id (the lead id, a string:
  // bigserial), person, name, network, channels, stage, stage_at, days_in_stage, deferred_until,
  // days_until_due, open_drafts, sent_since_stage, hand_sent_since_stage, last_sent_at, suppressed.
  //   * channels = sorted distinct text array: people.network UNION the person's contact_points.channel
  //     (any status, a bounced address still counts; `suppressed` is the status signal), '{}' never
  //     null. The same set the Node screen's "Reached on" shows (web/server.mjs leads leg). One
  //     correlated subselect, so several contact points never multiply rows; `network` is unchanged.
  //   * days_in_stage = floor(days since leads.stage_at) as an int on the DATABASE clock, never
  //     Date.now(). stage_at is NOT NULL and set by a trigger (schema.sql leads_set_stage_at).
  //   * deferred_until = to_char(leads.deferred_until, 'YYYY-MM-DD'): plain text, never a JS Date
  //     (pg would shift it by the node timezone); null when the lead is not deferred or has no
  //     date. days_until_due = (deferred_until - current_date)::int on the DATABASE clock; negative
  //     = overdue, null when there is no date. `soc due-back` is the windowed read; these two only
  //     show the date beside the stage. No stage guard: the CHECK makes a date imply `deferred`.
  //   * open_drafts = drafts addressed to the person (`target_person`) with status draft, waiting
  //     or approved: the same set as the `drafts` key of `soc dossier`. A draft with a NULL
  //     target_person matches nobody.
  //   * sent_since_stage = the person's `sent` drafts with sent_at >= stage_at (INCLUSIVE, both
  //     timestamptz). A connect request sent BEFORE the lead moved to `connected` is therefore not
  //     a touch of the connected stage. last_sent_at = max(sent_at) over the person's sent drafts of
  //     any time (null if none), printed as `soc progress` prints it.
  //   * hand_sent_since_stage = the person's `out` interactions with no draft_id (a message sent by
  //     hand, recorded by `soc outbound` or import) whose ts is a real minute-precision stamp >= stage_at (see
  //     HAND_SENT_SINCE_STAGE). An approximate `~` stamp is never counted.
  //   * suppressed = true when any contact point of the person is `bounced` or `opted_out`.
  //   * "Written to" is measured by drafts.sent_at / status AND by hand_sent_since_stage. A hand-sent
  //     message is seen ONLY if it was recorded as an out interaction with no draft (`soc outbound`
  //     or import); an unrecorded one is invisible to any database read.
  // Filters AND together; --limit trims after the order (stage_at asc, id asc):
  //   --stage <s>            one of LEAD_STAGES (schema leads_stage_check), else exit 2 before any query
  //   --stage-before <ISO>   EXCLUSIVE: stage_at < the bound; missing or unparseable is exit 2
  //   --untouched            only open_drafts = 0 and sent_since_stage = 0 and hand_sent_since_stage = 0
  //                          and not suppressed
  //   --network <n>          a person filed on that network or holding a contact point on that channel,
  //                          whatever its status (as `needs-reply`; a bounced or opted_out contact point
  //                          still matches, `suppressed` says whether to write). `network` still prints
  //                          people.network and `channels` every channel; an unused channel is `[]`
  //                          (no validation); a trailing --network with no value is exit 2
  //   --limit <n>            default 50, 1..500, else exit 2
  // Counts are aggregated per lead (correlated subselects), so several drafts never multiply rows.
  // waiting_for_recipient_hours is a READ: the hand-out (`soc approved`) still judges a campaign's
  // window in the CAMPAIGN's own zone and is unchanged, and the add-on's runner still decides the
  // send. A person with one approved draft that is open (or has no campaign hours) stays approved_not_sent.
  // Storage readout only: nothing reads it to approve or send, it is not part of the add-on
  // contract, it is not in CONTRACT_FLAGS and contract_version is untouched.
  async leads() {
    const stage = optionalValue('stage', '<stage>');
    if (stage !== null && !LEAD_STAGES.includes(stage)) usage(`--stage "${stage}": expected ${LEAD_STAGES.join(', ')}`);
    const stageBefore = isoFlag('stage-before');
    const untouched = rest.includes('--untouched');
    const network = optionalValue('network', '<network>');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    out(await q(
      `select id, person, name, network, channels, stage, stage_at, days_in_stage, deferred_until, days_until_due,
              open_drafts, sent_since_stage, hand_sent_since_stage, last_sent_at, suppressed
         from (select l.id, l.person, p.name, p.network,
                      coalesce((select array_agg(distinct u.channel order by u.channel)
                                  from (select p.network as channel
                                        union select cp.channel from contact_points cp where cp.person = p.id) u
                                 where u.channel is not null), '{}') as channels,
                      l.stage, l.stage_at,
                      floor(extract(epoch from now() - l.stage_at) / 86400)::int as days_in_stage,
                      to_char(l.deferred_until, 'YYYY-MM-DD') as deferred_until,
                      (l.deferred_until - current_date)::int as days_until_due,
                      (select count(*)::int from drafts d
                        where d.target_person = l.person and d.status in ('draft', 'waiting', 'approved')) as open_drafts,
                      (select count(*)::int from drafts d
                        where d.target_person = l.person and d.status = 'sent' and d.sent_at >= l.stage_at) as sent_since_stage,
                      ${HAND_SENT_SINCE_STAGE} as hand_sent_since_stage,
                      (select max(d.sent_at) from drafts d
                        where d.target_person = l.person and d.status = 'sent') as last_sent_at,
                      exists (select 1 from contact_points cp
                               where cp.person = l.person and cp.status in ('bounced', 'opted_out')) as suppressed
                 from leads l
                 join people p on p.id = l.person) x
        where ($1::text is null or stage = $1)
          and ($2::timestamptz is null or stage_at < $2::timestamptz)
          and (not $3::boolean or (open_drafts = 0 and sent_since_stage = 0 and hand_sent_since_stage = 0 and not suppressed))
          and ($4::text is null or x.network = $4
               or exists (select 1 from contact_points cp where cp.person = x.person and cp.channel = $4))
        order by stage_at asc, id asc
        limit $5`,
      [stage, stageBefore, untouched, network, limit]));
  },

  // soc funnel [--stage <s>] [--blocker <b>] [--limit <n>]
  //
  // Read-only: the funnel in ONE read. For every lead, the step it is at (the stage) and the single
  // thing that keeps it from moving (the blocker), plus the counts per (stage, blocker). It replaces
  // rebuilding that by hand from `people --unresearched`, `queue`, `leads` and `waiting-on-them`.
  // One JSON object, keys in this order:
  //   * counts = [{stage, blocker, people}] over the WHOLE funnel, ignoring every flag, ordered by
  //     stage (LEAD_STAGES order) then blocker (FUNNEL_BLOCKERS order), zero groups omitted.
  //   * unaddressed_open_drafts = int: drafts in waiting/approved whose target_person is NULL. They
  //     belong to nobody, so they are counted here and are never a blocker.
  //   * people = the rows below filtered by --stage / --blocker, ordered stage_at asc, id asc,
  //     trimmed by --limit (default 50, 1..500, else exit 2). An unknown --stage or --blocker is
  //     exit 2 before any query.
  // Row keys, in order: id (the lead id, a string), person, name, network, channels (as `soc leads`),
  // stage, stage_at, days_in_stage (floor of days on the DATABASE clock, as `soc leads`), blocker,
  // timezone, researched_at, drafts_draft, drafts_waiting, drafts_approved (drafts addressed to the
  // person, target_person, by status), last_sent_at (newest sent_at of their sent drafts, any time),
  // out_without_draft, hand_sent_since_stage, then two trailing keys: recipient_local_hour (int, the hour
  // now in people.timezone on the database clock; null when the zone is null or not in pg_timezone_names)
  // and drafts_approved_held (int, approved drafts held for the recipient). Population: every lead (leads_person_uniq: one row per person).
  // BLOCKER = the FIRST match of this table, one value per lead, evaluated in SQL (correlated
  // subselects, so several drafts or contact points never multiply a row):
  //    1. stage dead -> dead_end; stage client -> none; stage deferred -> deferred (the return date
  //       stays with `soc due-back`)
  //    2. any contact point bounced or opted_out (the `soc leads` predicate) -> suppressed
  //    3. stage invited -> waiting_on_them
  //    4. stage candidate / commented / connected / talking, in this order:
  //         people.researched_at IS NULL                               -> not_researched
  //         people.timezone IS NULL                                    -> no_timezone
  //         a draft addressed to the person in status draft            -> draft_unfinished
  //         else one in status waiting                                 -> waiting_for_approval
  //         else approved drafts, EVERY one of them held for the
  //           recipient (RECIPIENT_HELD_DRAFT_SQL: its campaign's
  //           send hours, read in people.timezone, are shut now)       -> waiting_for_recipient_hours
  //         else one in status approved                                -> approved_not_sent
  //         the person's latest interaction is inbound (`needs-reply`:
  //           ts collate "C" desc, id desc)                            -> needs_reply
  //         a sent draft with sent_at >= leads.stage_at (inclusive),
  //           or a hand-sent out interaction since stage_at           -> waiting_on_them
  //         otherwise                                                  -> no_text
  // out_without_draft = ALL-TIME count of the person's interactions with direction out and draft_id
  // NULL (a message sent by hand): information only, it never feeds the blocker.
  // hand_sent_since_stage = those same interactions whose ts is a real minute-precision stamp
  // >= stage_at (HAND_SENT_SINCE_STAGE, shared with `soc leads`; an approximate `~` stamp is never
  // counted). It DOES feed the blocker: a hand-sent message counts as written-to, so the lead is
  // waiting_on_them (needs_reply and suppressed still win). A hand-sent message is seen ONLY if it
  // was recorded as an out interaction with no draft (`soc outbound` or import); an unrecorded one is invisible.
  // Storage readout only: nothing reads it to approve or send, it is not part of the add-on
  // contract, it is not in CONTRACT_FLAGS and contract_version is untouched. One read-only
  // repeatable-read snapshot, so counts, unaddressed_open_drafts and people describe the same moment.
  async funnel() {
    const stage = optionalValue('stage', '<stage>');
    if (stage !== null && !LEAD_STAGES.includes(stage)) usage(`--stage "${stage}": expected ${LEAD_STAGES.join(', ')}`);
    const blocker = optionalValue('blocker', '<blocker>');
    if (blocker !== null && !FUNNEL_BLOCKERS.includes(blocker)) usage(`--blocker "${blocker}": expected ${FUNNEL_BLOCKERS.join(', ')}`);
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    // The shared row set: the correlated facts per lead, then the blocker over them.
    const funnelRows = `
      select x.*,
             case
               when x.stage = 'dead' then 'dead_end'
               when x.stage = 'client' then 'none'
               when x.stage = 'deferred' then 'deferred'
               when x.suppressed then 'suppressed'
               when x.stage = 'invited' then 'waiting_on_them'
               when x.researched_at is null then 'not_researched'
               when x.timezone is null then 'no_timezone'
               when x.drafts_draft > 0 then 'draft_unfinished'
               when x.drafts_waiting > 0 then 'waiting_for_approval'
               when x.drafts_approved > 0 and x.drafts_approved_held = x.drafts_approved then 'waiting_for_recipient_hours'
               when x.drafts_approved > 0 then 'approved_not_sent'
               when x.latest_inbound then 'needs_reply'
               when x.sent_since_stage > 0 or x.hand_sent_since_stage > 0 then 'waiting_on_them'
               else 'no_text'
             end as blocker
        from (select l.id, l.person, p.name, p.network,
                     coalesce((select array_agg(distinct u.channel order by u.channel)
                                 from (select p.network as channel
                                       union select cp.channel from contact_points cp where cp.person = p.id) u
                                where u.channel is not null), '{}') as channels,
                     l.stage, l.stage_at,
                     floor(extract(epoch from now() - l.stage_at) / 86400)::int as days_in_stage,
                     p.timezone, p.researched_at,
                     (select count(*)::int from drafts d where d.target_person = l.person and d.status = 'draft') as drafts_draft,
                     (select count(*)::int from drafts d where d.target_person = l.person and d.status = 'waiting') as drafts_waiting,
                     (select count(*)::int from drafts d where d.target_person = l.person and d.status = 'approved') as drafts_approved,
                     (select count(*)::int from drafts d join campaigns c on c.id = d.campaign_id
                       where d.target_person = l.person and d.status = 'approved' and ${RECIPIENT_HELD_DRAFT_SQL}) as drafts_approved_held,
                     ${RECIPIENT_LOCAL_HOUR_SQL} as recipient_local_hour,
                     (select count(*)::int from drafts d
                       where d.target_person = l.person and d.status = 'sent' and d.sent_at >= l.stage_at) as sent_since_stage,
                     ${HAND_SENT_SINCE_STAGE} as hand_sent_since_stage,
                     (select max(d.sent_at) from drafts d where d.target_person = l.person and d.status = 'sent') as last_sent_at,
                     (select count(*)::int from interactions i
                       where i.person = l.person and i.direction = 'out' and i.draft_id is null) as out_without_draft,
                     coalesce((select li.direction = 'in' from interactions li
                                where li.person = l.person
                                order by li.ts collate "C" desc, li.id desc limit 1), false) as latest_inbound,
                     exists (select 1 from contact_points cp
                              where cp.person = l.person and cp.status in ('bounced', 'opted_out')) as suppressed
                from leads l
                join people p on p.id = l.person) x`;
    const c = await db.pool.connect();
    let counts, unaddressed, people;
    try {
      await c.query('begin transaction isolation level repeatable read read only');
      counts = (await c.query(
        `select stage, blocker, count(*)::int as people
           from (${funnelRows}) f
          group by stage, blocker
          order by array_position($1::text[], stage), array_position($2::text[], blocker)`,
        [LEAD_STAGES, FUNNEL_BLOCKERS])).rows;
      unaddressed = (await c.query(
        `select count(*)::int as n from drafts where status in ('waiting', 'approved') and target_person is null`)).rows[0].n;
      people = (await c.query(
        `select id, person, name, network, channels, stage, stage_at, days_in_stage, blocker, timezone, researched_at,
                drafts_draft, drafts_waiting, drafts_approved, last_sent_at, out_without_draft, hand_sent_since_stage,
                recipient_local_hour, drafts_approved_held
           from (${funnelRows}) f
          where ($1::text is null or stage = $1)
            and ($2::text is null or blocker = $2)
          order by stage_at asc, id asc
          limit $3`,
        [stage, blocker, limit])).rows;
      await c.query('commit');
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
    out({ counts, unaddressed_open_drafts: unaddressed, people });
  },

  // soc due-back [--from YYYY-MM-DD] [--until YYYY-MM-DD] [--network <n>] [--limit <n>]
  //
  // Read-only: one JSON array, one row per DEFERRED lead that has a return date, answering "who is
  // due back in this window" by one query. `leads.deferred_until` is written by
  // `lead.mjs stage <id> --stage deferred --until <date>`; nothing else read it for a window.
  // Keys, in order: id (the lead id, a string like `soc leads`), person, name, network, channels
  // (people.network UNION the person's contact_points.channel, sorted, distinct, as in `soc leads`
  // and the Node screen's "Reached on"; `network` is unchanged), stage_at,
  // deferred_until (plain YYYY-MM-DD text, never a JS Date: pg would shift it by the node timezone),
  // days_until_due (deferred_until - current_date, an int on the DATABASE clock; negative = overdue),
  // pain, next_step, suppressed (a contact point is bounced or opted_out; such a lead is still
  // listed, so an opt-out is visible and never chased unseen).
  //   * Population: stage = 'deferred' AND deferred_until IS NOT NULL. A deferred lead parked
  //     without --until has no return date and is NOT listed (a lead with no date is not "due").
  //   * --from / --until are INCLUSIVE real calendar dates (2027-02-30 and `soon` are exit 2 before
  //     any query); --from after --until is exit 2. With neither flag the window is
  //     deferred_until <= current_date (due today or overdue, database clock, never Date.now());
  //     with either flag given, the absent side is open.
  //   * --network <n> keeps a person filed on that network or holding a contact point on that channel,
  //     whatever its status (as `needs-reply`; a bounced or opted_out contact point still matches and
  //     `suppressed` still says whether to write). `network` still prints people.network and `channels`
  //     every channel; an unused channel is `[]` (no validation); a trailing --network is exit 2.
  //   * Order: deferred_until asc, id asc; --limit (default 50, 1..500, else exit 2) trims after.
  // Storage readout only: it writes nothing, is not part of the add-on contract, is not in
  // CONTRACT_FLAGS and contract_version is untouched.
  async 'due-back'() {
    for (let i = 0; i < rest.length; i++) {
      if (['--from', '--until', '--network', '--limit'].includes(rest[i])) { i += 1; continue; }
      usage(`unknown argument ${rest[i]} for due-back; accepted: --from YYYY-MM-DD --until YYYY-MM-DD --network <n> --limit <n>`);
    }
    const dayFlag = name => {
      const v = optionalValue(name, 'YYYY-MM-DD');
      if (v === null) return null;
      if (calendarDate(v) === null) usage(`--${name} "${v}": expected a real calendar date (YYYY-MM-DD)`);
      return v;
    };
    const from = dayFlag('from');
    const until = dayFlag('until');
    if (from !== null && until !== null && from > until) usage(`--from ${from} is after --until ${until}`);
    const network = optionalValue('network', '<network>');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    out(await q(
      `select l.id, l.person, p.name, p.network,
              coalesce((select array_agg(distinct u.channel order by u.channel)
                          from (select p.network as channel
                                union select cp.channel from contact_points cp where cp.person = p.id) u
                         where u.channel is not null), '{}') as channels,
              l.stage_at,
              to_char(l.deferred_until, 'YYYY-MM-DD') as deferred_until,
              (l.deferred_until - current_date)::int as days_until_due,
              l.pain, l.next_step,
              exists (select 1 from contact_points cp
                       where cp.person = l.person and cp.status in ('bounced', 'opted_out')) as suppressed
         from leads l
         join people p on p.id = l.person
        where l.stage = 'deferred'
          and l.deferred_until is not null
          and ($1::date is null or l.deferred_until >= $1::date)
          and l.deferred_until <= coalesce($2::date, case when $1::date is null then current_date end, 'infinity'::date)
          and ($3::text is null or p.network = $3
               or exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = $3))
        order by l.deferred_until asc, l.id asc
        limit $4`,
      [from, until, network, limit]));
  },

  // soc progress [--campaign <id|name>]
  //
  // Read-only: one JSON array, one row per campaign in id order (--campaign keeps one), the
  // lifetime figures the console had no way to show (`soc campaigns` prints the limits, `soc pace
  // --campaign` the rolling 24h ones). Keys, in order: id, name, status, drafts, waiting, approved,
  // sent, skipped, sent_24h, last_sent_at, contacted, replied, needs_reply. Counts are ints; a
  // campaign with nothing prints real zeros and `last_sent_at: null`, never an omitted row.
  //
  // THE DEFINITIONS ARE COPIED FROM THE DJANGO ADMIN, deliberately (two runtimes):
  // web-django/social/admin.py `CampaignsAdmin.get_queryset` (drafts_total, waiting_total,
  // sent_total, skipped_total, sent_24h_total, last_sent_at: counts of `drafts` by status, the 24h
  // window on the DATABASE clock as in CAMPAIGN_PACE_SQL), `_contacted_in` (a SENT draft of the
  // campaign addressed to the person, or an `out` interaction naming it: counted once per person),
  // `_replied_in` (among the contacted, an `in` interaction naming the campaign OR naming none),
  // and `_awaiting_reply_people` (the latest interaction by `ts desc, id desc` is `in` and no
  // waiting/approved draft is addressed to the person; a `draft`-status row does not hide them).
  // `approved` is beyond the admin's columns. needs_reply is attributed by PERSON, like the
  // admin's: the sum over campaigns is not a count of people (one person can be in several), and
  // `soc needs-reply --campaign <c>` lists exactly the people counted here. test/soc-progress.test.mjs
  // mirrors web-django/tests/test_admin_campaigns.py; change the two together.
  // An unknown --campaign is exit 3 (campaignByRef); any other flag or token is exit 2. Storage
  // readout only: not in CONTRACT_FLAGS, contract_version is untouched.
  async progress() {
    for (let i = 0; i < rest.length; i++) {
      if (rest[i] === '--campaign') { i += 1; continue; }
      usage(`unknown argument ${rest[i]} for progress; accepted: --campaign <id|name>`);
    }
    const ref = optionalValue('campaign', '<id|name>');
    const campaign = ref === null ? null : await campaignByRef(ref);
    out(await q(
      `select c.id, c.name, c.status,
              dr.drafts, dr.waiting, dr.approved, dr.sent, dr.skipped, dr.sent_24h, dr.last_sent_at,
              pp.contacted, pp.replied, pp.needs_reply
         from campaigns c
         left join lateral (
              select count(*)::int as drafts,
                     (count(*) filter (where d.status = 'waiting'))::int as waiting,
                     (count(*) filter (where d.status = 'approved'))::int as approved,
                     (count(*) filter (where d.status = 'sent'))::int as sent,
                     (count(*) filter (where d.status = 'skipped'))::int as skipped,
                     (count(*) filter (where d.status = 'sent' and d.sent_at > now() - interval '24 hours'))::int as sent_24h,
                     max(d.sent_at) filter (where d.status = 'sent') as last_sent_at
                from drafts d where d.campaign_id = c.id) dr on true
         left join lateral (
              select count(*)::int as contacted,
                     (count(*) filter (where exists (select 1 from interactions r
                                                      where r.person = p.id and r.direction = 'in'
                                                        and (r.campaign_id = c.id or r.campaign_id is null))))::int as replied,
                     (count(*) filter (where exists (select 1 from (select l.direction from interactions l
                                                                     where l.person = p.id
                                                                     order by l.ts desc, l.id desc limit 1) li
                                                      where li.direction = 'in')
                                         and not exists (select 1 from drafts o
                                                          where o.target_person = p.id and o.status in ('waiting', 'approved'))))::int as needs_reply
                from people p
               where exists (select 1 from drafts s
                              where s.target_person = p.id and s.campaign_id = c.id and s.status = 'sent')
                  or exists (select 1 from interactions o2
                              where o2.person = p.id and o2.direction = 'out' and o2.campaign_id = c.id)) pp on true
        where ($1::bigint is null or c.id = $1::bigint)
        order by c.id`,
      [campaign === null ? null : campaign.id]));
  },

  // soc post --person <id> --url <u> --kind post|comment|repost [--text <t> | --text-file <path>] [--published-at <ISO 8601>] [--reactions <n>] [--comments <n>] [--parent-url <u>] [--addon <name>]
  //
  // Store one thing a person published (`posts`, schema.sql): STORAGE ONLY, nothing reads it to
  // render, approve or send. An upsert on the url (posts_url_uniq), the shape of `soc inbound`:
  // it prints {id, url, inserted} and `inserted: false` says the url was already stored.
  //   * Re-running REFRESHES text, the two counts, published_at and parent_url, each only when the
  //     flag is given (coalesce(excluded, stored)): a re-run that omits --text keeps the text, and
  //     there is no flag that clears a column. published_at is never filled with now().
  //   * It never changes person or kind. The same url under another person or kind is exit 3
  //     naming both the stored and the given pair, and nothing is written.
  //   * An unknown --person is exit 3, no row. A missing flag, a bad --kind, a count that is not a
  //     non-negative whole number, an unparseable --published-at, or --text with --text-file is exit
  //     2, decided before the first query.
  //   * `--addon <name>` attributes the row to a registered add-on (`posts.addon`), as `soc sent`
  //     does: an unregistered name is exit 3 before any write, a trailing --addon is exit 2. A paused
  //     add-on is still accepted (the registry's stop sits on the hand-out alone). Re-running with
  //     another registered name re-attributes (coalesce(excluded, stored)); a re-run with no --addon
  //     keeps the stored name. `soc post` is not in CONTRACT_FLAGS: contract_version is untouched.
  // ⚠️ `rest.includes` and not `flag()` alone (see optionalValue): a trailing flag must be a usage
  // refusal, not "leave it".
  async post() {
    const person = need(flag('person'), '--person <id>');
    const url = need(flag('url'), '--url <url>');
    const kind = kindFlag(true);
    if (rest.includes('--text') && rest.includes('--text-file')) usage('give --text or --text-file, not both');
    let text = optionalValue('text', '<text>');
    const textFile = optionalValue('text-file', '<path>');
    if (textFile !== null) {
      try { text = fs.readFileSync(textFile, 'utf8').trim(); }
      catch (e) { usage(`--text-file ${textFile}: ${e.message}`); }
    }
    const publishedAt = isoFlag('published-at');
    const reactions = countFlag('reactions');
    const comments = countFlag('comments');
    const parentUrl = optionalValue('parent-url', '<url>');
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;

    if (!await one(`select id from people where id = $1`, [person])) {
      console.error(`no such person "${person}": add them with soc person first`);
      process.exit(3);
    }
    if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
      console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
      process.exit(3);
    }
    // One statement: the update arm runs only for the SAME person and kind, so a url that is
    // already stored under another pair returns no row (and is told apart below) instead of
    // being quietly re-pointed. `xmax = 0` is true for a freshly inserted row only.
    const rows = await q(
      `insert into posts (person, url, kind, text, published_at, reactions, comments, parent_url, addon)
       values ($1, $2, $3, $4, $5::timestamptz, $6, $7, $8, $9)
       on conflict (url) do update set
         text         = coalesce(excluded.text, posts.text),
         published_at = coalesce(excluded.published_at, posts.published_at),
         reactions    = coalesce(excluded.reactions, posts.reactions),
         comments     = coalesce(excluded.comments, posts.comments),
         parent_url   = coalesce(excluded.parent_url, posts.parent_url),
         addon        = coalesce(excluded.addon, posts.addon)
       where posts.person = excluded.person and posts.kind = excluded.kind
       returning id, url, (xmax = 0) as inserted`,
      [person, url, kind, text, publishedAt, reactions, comments, parentUrl, addon]);
    if (rows.length === 0) {
      const held = await one(`select person, kind from posts where url = $1`, [url]);
      console.error(`${url} is already stored as a ${held.kind} by "${held.person}"; refusing to store it as a ${kind} by "${person}": a post's person and kind are never changed`);
      process.exit(3);
    }
    out(rows[0]);
  },

  // soc posts [--person <id>] [--kind post|comment|repost] [--since <ISO 8601>] [--addon <name>] [--limit <n>]
  //
  // --addon <name> keeps only the posts that add-on attributed; an unregistered name is exit 3, a
  // trailing flag exit 2. Every row ends with `addon` (the registered name that filed or last
  // re-attributed the post, `null` when unattributed; never omitted, never an empty string), and
  // `soc dossier` reuses the same keys.
  // Read-only: a JSON array of stored posts, newest published_at first, undated rows LAST, id
  // descending as the tiebreak. --since is an INCLUSIVE lower bound on published_at and therefore
  // leaves out every undated row. Default --limit 50, at most 500; anything else is exit 2.
  async posts() {
    const person = optionalValue('person', '<id>');
    const kind = kindFlag(false);
    const since = isoFlag('since');
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    if (addon !== null && !await one(`select name from addons where name = $1`, [addon])) {
      console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
      process.exit(3);
    }
    out(await q(
      `select id, person, url, kind, text, published_at, reactions, comments, parent_url, collected_at, addon
         from posts
        where ($1::text is null or person = $1)
          and ($2::text is null or kind = $2)
          and ($3::timestamptz is null or published_at >= $3::timestamptz)
          and ($5::text is null or addon = $5)
        order by published_at desc nulls last, id desc
        limit $4`,
      [person, kind, since, limit, addon]));
  },

  // soc dossier <person-id> [--posts <n>]
  //
  // Read-only, writes nothing: ONE JSON object with everything stored about one person, so it is not
  // read back from four places. STORAGE READOUT ONLY -- nothing reads it to render, approve or send,
  // and it is not in CONTRACT_FLAGS (contract_version is untouched).
  //   person        the whole people row; a NULL column stays null, nothing is derived or defaulted.
  //                 The LAST key is `addon` (the registered add-on that attributed the person, null when none).
  //   posts         { count, last_published_at, last_collected_at, recent }. count is every stored post
  //                 of the person; last_published_at is the max over every kind (comments and reposts
  //                 count; null when none is dated). `recent` is the newest --posts (default 10, 1..100)
  //                 in the commands.posts order, each with the commands.posts keys plus `touches`.
  //   touches       the interactions whose post_url EQUALS the post's url (exact string equality: no
  //                 normalization, so a trailing slash or a tracking parameter does not match), every
  //                 direction, as {id, ts, direction, kind, draft_id}, ordered by ts then id. ts is
  //                 text and sometimes approximate ("~"), so it is never cast: ordering and max() use
  //                 the byte-wise "C" collation, which makes the order independent of the server locale.
  //   interactions  { out_count, in_count, last_out_ts } over interactions.person = the id (counts only;
  //                 `soc messages` gives the rows).
  //   drafts        every UNSENT draft addressed to the person (drafts.target_person = the
  //                 id, status 'draft', 'waiting' or 'approved'; 'sent' and 'skipped' are left out), so
  //                 what is already waiting is visible before a second touch is queued. Deliberately
  //                 wider than `soc needs_reply`, which reads only ('waiting','approved') and is not
  //                 changed. Rows are {id, network, kind, status, campaign_id, target_url, target_note,
  //                 body, question, created_at, approved_at, fail_reason, failed_at} (an explicit list,
  //                 nulls stay null, bigserial ids are strings), ordered by created_at then id. `[]`
  //                 when there are none; a draft with a NULL target_person never matches.
  //   contacts      the person's contact points (contact_points.person = the id): the `soc contacts` row
  //                 without `person` (it is the id asked for), {id, channel, address, label, status,
  //                 status_reason, created_at, addon}, `id` a number as `soc contacts` prints it, ordered
  //                 by channel then id. EVERY status is shown (bounced and opted_out are not hidden);
  //                 nulls stay null. `[]` when the person has none, never null or omitted.
  //   lead          the LAST key: the person's `leads` row as {id, stage, stage_at, days_in_stage,
  //                 deferred_until, days_until_due, source_url,
  //                 pain, next_step, created_at, updated_at} (an explicit list, nulls stay null, the bigserial
  //                 id is a string), or `null` when the person has no lead row (never omitted, never {}).
  //                 `stage` is the leads CHECK vocabulary (candidate, commented, invited, connected, talking,
  //                 client, dead, deferred). `stage_at` is since when the lead has been at this stage: the leads trigger
  //                 moves it only when the stage changes. `days_in_stage` is whole days on the DATABASE clock
  //                 (floor(extract(epoch from now() - stage_at) / 86400), the `soc leads` definition), never
  //                 the node clock. `deferred_until` is plain YYYY-MM-DD text (never a JS Date) and
  //                 `days_until_due` is (deferred_until - current_date)::int on the database clock
  //                 (the snapshot is repeatable read, so current_date is stable; negative = overdue);
  //                 both are null when the lead has no return date. `soc due-back` is the windowed
  //                 read; these two only show the date beside the stage. No sent-since-stage or draft counts: `soc leads` and `drafts` own those.
  // A usage problem (no id, a second positional, a bad --posts) is exit 2 before any query; an unknown
  // person is exit 3, "no such person ..." on stderr and nothing on stdout.
  async dossier() {
    const positional = [];
    for (let i = 0; i < rest.length; i++) {
      if (rest[i] === '--posts') { i++; continue; }   // its value is read below, not a positional
      if (rest[i].startsWith('--')) continue;         // lenient like the other non-contract commands
      positional.push(rest[i]);
    }
    if (positional.length === 0) usage('required: <person-id>');
    if (positional.length > 1) usage(`expected one person id, got ${positional.length}: ${positional.join(' ')}`);
    const id = positional[0];
    let recentLimit = 10;
    if (rest.includes('--posts')) {
      const v = need(flag('posts'), '--posts <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 100) usage(`--posts "${v}": expected a whole number from 1 to 100`);
      recentLimit = Number(v);
    }

    // One read-only snapshot, so the counts, the maxima and the recent list describe the same moment.
    const c = await db.pool.connect();
    let result = null;
    try {
      await c.query('begin transaction isolation level repeatable read read only');
      const person = (await c.query(
        `select id, name, network, profile, headline, followers, segment, relevance, first_seen, status,
                attributes, location, timezone, role, company, job_hunting, researched_at, addon
           from people where id = $1`, [id])).rows[0];
      if (person) {
        const agg = (await c.query(
          `select count(*)::int as count, max(published_at) as last_published_at, max(collected_at) as last_collected_at
             from posts where person = $1`, [id])).rows[0];
        const recent = (await c.query(
          `select id, url, kind, text, published_at, reactions, comments, parent_url, collected_at, addon
             from posts where person = $1
            order by published_at desc nulls last, id desc
            limit $2`, [id, recentLimit])).rows;
        const touches = new Map(recent.map(p => [p.url, []]));
        if (recent.length) {
          const rows = (await c.query(
            `select id, ts, direction, kind, draft_id, post_url
               from interactions where post_url = any($1::text[])
              order by ts collate "C", id`, [recent.map(p => p.url)])).rows;
          for (const t of rows) touches.get(t.post_url).push({ id: t.id, ts: t.ts, direction: t.direction, kind: t.kind, draft_id: t.draft_id });
        }
        const inter = (await c.query(
          `select count(*) filter (where direction = 'out')::int as out_count,
                  count(*) filter (where direction = 'in')::int as in_count,
                  max(ts collate "C") filter (where direction = 'out') as last_out_ts
             from interactions where person = $1`, [id])).rows[0];
        const drafts = (await c.query(
          `select id, network, kind, status, campaign_id, target_url, target_note, body, question,
                  created_at, approved_at, fail_reason, failed_at
             from drafts
            where target_person = $1 and status in ('draft', 'waiting', 'approved')
            order by created_at, id`, [id])).rows;
        const contacts = (await c.query(
          `select id, channel, address, label, status, status_reason, created_at, addon
             from contact_points where person = $1
            order by channel, id`, [id])).rows.map(r => ({ ...r, id: Number(r.id) }));
        const lead = (await c.query(
          `select id, stage, stage_at, floor(extract(epoch from now() - stage_at) / 86400)::int as days_in_stage,
                  to_char(deferred_until, 'YYYY-MM-DD') as deferred_until,
                  (deferred_until - current_date)::int as days_until_due,
                  source_url, pain, next_step, created_at, updated_at
             from leads where person = $1`, [id])).rows[0] ?? null;
        result = {
          person,
          posts: { ...agg, recent: recent.map(p => ({ ...p, touches: touches.get(p.url) })) },
          interactions: inter,
          drafts,
          contacts,
          lead,
        };
      }
      await c.query('commit');
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
    if (!result) {
      console.error(`no such person "${id}"`);
      process.exit(3);
    }
    out(result);
  },

  // soc messages <person-id> [--campaign <id|name>] [--limit <n>]
  //
  // Read-only, writes nothing: the person's `interactions` rows (interactions.person = the id), BOTH
  // directions, as ONE JSON array, oldest first. `soc dossier`'s `interactions` gives counts; this
  // gives the rows (and is the only console reader of `in_reply_to`). STORAGE READOUT ONLY: nothing
  // reads it to render, approve or send, it is not in CONTRACT_FLAGS and contract_version is untouched.
  //   keys     id, ts, direction, network, kind, campaign_id, in_reply_to, draft_id, post_url, addon,
  //            text, note -- in that order, an explicit list; a NULL stays null, the bigserial
  //            campaign_id / draft_id are strings (as `dossier`'s touches rows print draft_id).
  //   order    `ts collate "C", id`, the convention of `dossier`'s touches. ts is text and sometimes
  //            approximate ("~"), so it is never cast and an approximate stamp sorts last.
  //   --limit  defaults to 50, 1..500, anything else is exit 2 (as `needs-reply`). It keeps the NEWEST
  //            n messages (selected `ts desc, id desc`) and prints them oldest first.
  //   --campaign  resolved through campaignByRef (unknown is exit 3); filters on the message's OWN
  //            interactions.campaign_id, so a message naming no campaign is excluded when it is given.
  // A usage problem (no id, a second positional, an unknown flag, a bad --limit) is exit 2 before any
  // query. An unknown person is exit 3, "no such person ..." on stderr and nothing on stdout
  // (`interactions.person` has no foreign key, so existence is checked against `people`); a person
  // with no messages is `[]`.
  async messages() {
    const positional = [];
    for (let i = 0; i < rest.length; i++) {
      if (rest[i] === '--campaign' || rest[i] === '--limit') { i++; continue; }   // value read below
      if (rest[i].startsWith('--')) usage(`unknown flag ${rest[i]}: soc messages takes --campaign and --limit`);
      positional.push(rest[i]);
    }
    if (positional.length === 0) usage('required: <person-id>');
    if (positional.length > 1) usage(`expected one person id, got ${positional.length}: ${positional.join(' ')}`);
    const id = positional[0];
    const ref = optionalValue('campaign', '<id|name>');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    const campaign = ref === null ? null : await campaignByRef(ref);

    // One read-only snapshot, so the existence check and the rows describe the same moment.
    const c = await db.pool.connect();
    let rows = null;
    try {
      await c.query('begin transaction isolation level repeatable read read only');
      const exists = (await c.query('select 1 from people where id = $1', [id])).rows.length > 0;
      if (exists) {
        rows = (await c.query(
          `select id, ts, direction, network, kind, campaign_id, in_reply_to, draft_id, post_url, addon, text, note
             from (select * from interactions
                    where person = $1 and ($2::bigint is null or campaign_id = $2::bigint)
                    order by ts collate "C" desc, id desc
                    limit $3) newest
            order by ts collate "C", id`,
          [id, campaign === null ? null : campaign.id, limit])).rows;
      }
      await c.query('commit');
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
    if (!rows) {
      console.error(`no such person "${id}"`);
      process.exit(3);
    }
    out(rows);
  },

  // soc contact --person <id> --channel <c> --address <a> [--label l] [--status active|bounced|opted_out] [--reason r] [--addon <name>]
  // soc contacts [--person <id>] [--channel c] [--status s] [--address a] [--limit n]
  //
  // CONTACT POINTS (`contact_points`, schema.sql): where a person can be reached. STORAGE ONLY for
  // sends -- nothing reads a row to render, approve or send (the one read is `soc suppressed`, below,
  // and it is for suppression only). `soc migrate` backfills ONE contact point per person already stored and
  // `soc person` (and `bin/import.mjs`, for each person it inserts) files one for each person it adds, on the person's own network (address = trimmed profile, else the person id; schema.sql, the backfill after
  // `contact_points.addon`), so `soc contacts` lists those rows too and `soc contact` refuses (exit 3,
  // the duplicate guard below) an address already backfilled for another person. Neither command is in CONTRACT_FLAGS (they are the operator's
  // console, not the add-on contract, so contract_version is untouched).
  // `soc contact` upserts on (channel, lower(address)). The address is stored trimmed, otherwise as
  // given. A re-run refreshes label, status and reason ONLY where the flag is given (coalesce) and
  // never changes the person: the same address under a DIFFERENT person is refused with exit 3
  // naming both ids, and so is an unknown person. Usage problems (a missing flag, a bad channel
  // token or status, --reason without --status) are exit 2 before any query; so is a channel that is
  // not a row of `channels` (the table is read first, contact_points_channel_fkey, nothing is written). It prints
  // {id, inserted}, like `soc inbound`.
  //
  // ADD-ON ATTRIBUTION (`contact_points.addon`, schema.sql): `--addon <name>` names the registered
  // add-on (an importer) that filed the contact point, as `soc person --addon` does. A trailing
  // --addon is exit 2 before any query; an unregistered name is exit 3 inside the transaction before
  // any write (an existing address included); a paused add-on is still accepted. An insert stores the
  // name; on an existing row `addon = coalesce($n, addon)`: the last-named add-on re-attributes and a
  // run with no --addon keeps the stored name. Output stays {id, inserted}.
  async contact() {
    const person = need(flag('person'), '--person <id>');
    const channel = need(flag('channel'), '--channel <c>');
    const address = need(flag('address'), '--address <a>').trim();
    if (address === '') { console.error('--address must not be blank'); process.exit(2); }
    if (!CONTACT_CHANNEL.test(channel)) {
      console.error(`--channel "${channel}": expected a lowercase token matching [a-z][a-z0-9_-]*`);
      process.exit(2);
    }
    const label = rest.includes('--label') ? need(flag('label'), '--label <text>') : null;
    const status = rest.includes('--status') ? need(flag('status'), '--status ' + CONTACT_STATUSES.join('|')) : null;
    const reason = rest.includes('--reason') ? need(flag('reason'), '--reason <text>') : null;
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    if (status !== null && !CONTACT_STATUSES.includes(status)) {
      console.error(`--status "${status}": expected ${CONTACT_STATUSES.join(', ')}`);
      process.exit(2);
    }
    if (reason !== null && status === null) {
      console.error('--reason explains a status: give --status with it');
      process.exit(2);
    }
    // The channel is a row of `channels` (contact_points_channel_fkey): refused here, exit 2 and
    // before any write, naming the table's own rows, so `emial` is a usage error rather than a new
    // channel. A channel is added with `soc channel` (or `insert into channels`, which still works), as for drafts and templates.
    const channels = await channelNames(q);
    if (!channels.includes(channel)) {
      console.error(`--channel "${channel}": expected ${channels.join(', ')}`);
      process.exit(2);
    }
    const c = await db.pool.connect();
    try {
      await c.query('begin');
      if (!(await c.query(`select 1 from people where id = $1`, [person])).rows.length) {
        await c.query('rollback');
        console.error(`no such person ${person}`);
        process.exit(3);
      }
      if (addon !== null && !(await c.query(`select 1 from addons where name = $1`, [addon])).rows.length) {
        await c.query('rollback');
        console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
        process.exit(3);
      }
      // The unique index is the arbiter: the row is inserted or the existing one for this
      // (channel, lower(address)) is locked and read, so two concurrent calls cannot both pass.
      const ins = await c.query(
        `insert into contact_points (person, channel, address, label, status, status_reason, addon)
         values ($1,$2,$3,$4,coalesce($5::text,'active'),$6,$7)
         on conflict (channel, lower(address)) do nothing returning id`,
        [person, channel, address, label, status, reason, addon]);
      let id;
      let inserted = ins.rows.length === 1;
      if (inserted) id = ins.rows[0].id;
      else {
        const cur = (await c.query(
          `select id, person from contact_points where channel = $1 and lower(address) = lower($2) for update`,
          [channel, address])).rows[0];
        if (cur.person !== person) {
          await c.query('rollback');
          console.error(`${channel} address "${address}" already belongs to person ${cur.person}, not ${person}`);
          process.exit(3);
        }
        id = cur.id;
        await c.query(
          `update contact_points set label = coalesce($2::text, label), status = coalesce($3::text, status),
                  status_reason = coalesce($4::text, status_reason), addon = coalesce($5::text, addon)
            where id = $1`,
          [id, label, status, reason, addon]);
      }
      await c.query('commit');
      out({ id: Number(id), inserted });
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
  },

  // soc contacts [--person <id>] [--channel c] [--status s] [--address a] [--addon <name>] [--limit n]
  // Read-only JSON array ordered by person, channel, id. --address is a case-insensitive exact
  // match. --limit defaults to 100, at most 1000; anything else is exit 2. The LAST key of every row
  // is `addon`: the add-on `soc contact --addon` attributed the contact point to, or null (no
  // --addon, or stored before attribution). `--addon <name>` keeps only that add-on's contact points,
  // on the terms of `soc posts --addon`: a value is required (a trailing flag is exit 2), an
  // unregistered name is exit 3, a paused add-on is accepted, it ANDs with the other filters before
  // --limit, and a NULL addon never matches.
  async contacts() {
    const where = [];
    const params = [];
    for (const [name, col] of [['person', 'person'], ['channel', 'channel'], ['status', 'status']]) {
      if (rest.includes('--' + name)) { params.push(need(flag(name), `--${name} <value>`)); where.push(`${col} = $${params.length}`); }
    }
    if (rest.includes('--address')) { params.push(need(flag('address'), '--address <a>').trim()); where.push(`lower(address) = lower($${params.length})`); }
    const addon = rest.includes('--addon') ? need(flag('addon'), '--addon <name>') : null;
    let limit = 100;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d+$/.test(v) || Number(v) < 1 || Number(v) > 1000) {
        console.error(`--limit "${v}": expected a whole number from 1 to 1000`);
        process.exit(2);
      }
      limit = Number(v);
    }
    if (addon !== null) {
      if (!await one(`select name from addons where name = $1`, [addon])) {
        console.error(`add-on "${addon}" is not registered: run soc addon --name "${addon}" first`);
        process.exit(3);
      }
      params.push(addon); where.push(`addon = $${params.length}`);
    }
    params.push(limit);
    const rows = await q(
      `select id, person, channel, address, label, status, status_reason, created_at, addon from contact_points
        ${where.length ? 'where ' + where.join(' and ') : ''} order by person, channel, id limit $${params.length}`, params);
    out(rows.map(r => ({ ...r, id: Number(r.id) })));
  },

  // soc same-person [--include-same-network] [--limit <n>]
  //
  // The finder `soc merge-person` needs. Read-only: ONE JSON array of GROUPS, each a set of two or
  // more `people` rows whose normalised name is equal, `lower(regexp_replace(btrim(name), '\s+', ' ',
  // 'g'))` (case and runs of whitespace are ignored, nothing fuzzier: no initials, diacritics or
  // shared company). A group is {name, count, people: [...]}, `name` being the normalised name.
  //
  // A match is a CANDIDATE only: names collide between different humans, so nothing is merged and
  // nothing is written. By default a group is kept only when its rows carry at least two distinct OWN
  // `people.network` values (the same human filed from two channels); --include-same-network keeps
  // same-network groups too (a human filed twice on one channel).
  //
  // Person row keys, in order: id, name, network, channels (people.network UNION the person's
  // contact_points.channel, sorted, distinct, any status: the expression `soc leads` and `soc people`
  // print), status, profile, company, role, lead_stage (null when the person has no lead),
  // interactions (count of interactions.person = id), drafts (count of drafts.target_person = id).
  // They let the operator pick `--into` and see the leads_person_uniq collision (both rows holding a
  // lead, which makes merge-person exit 3) before merging with `soc merge-person --from <id> --into <id>`.
  //
  // Order: groups by count desc then name; people within a group by id. --limit is the number of
  // GROUPS, default 50, 1..500, anything else exit 2 (the `soc people` rule); an unknown flag is exit 2.
  // Console only, like merge-person and `soc contact`: not in CONTRACT_FLAGS, contract_version untouched.
  async 'same-person'() {
    for (let i = 0; i < rest.length; i++) {
      if (rest[i] === '--limit') { i++; continue; }   // value read below
      if (rest[i] === '--include-same-network') continue;
      if (rest[i].startsWith('--')) usage(`unknown flag ${rest[i]}: soc same-person takes --include-same-network and --limit`);
      usage(`unexpected argument ${rest[i]}: soc same-person takes --include-same-network and --limit`);
    }
    const includeSameNetwork = rest.includes('--include-same-network');
    let limit = 50;
    if (rest.includes('--limit')) {
      const v = need(flag('limit'), '--limit <n>');
      if (!/^\d{1,4}$/.test(v) || Number(v) < 1 || Number(v) > 500) usage(`--limit "${v}": expected a whole number from 1 to 500`);
      limit = Number(v);
    }
    out(await q(
      `with norm as (
         select p.*, lower(regexp_replace(btrim(p.name), '\\s+', ' ', 'g')) as nname from people p
       ), grp as (
         select nname, count(*)::int as n from norm
          group by nname
         having count(*) >= 2 and ($1::boolean or count(distinct network) >= 2)
          order by count(*) desc, nname
          limit $2
       )
       select g.nname as name, g.n as count,
              (select json_agg(json_build_object(
                  'id', p.id, 'name', p.name, 'network', p.network,
                  'channels', coalesce((select array_agg(distinct u.channel order by u.channel)
                                          from (select p.network as channel
                                                union select cp.channel from contact_points cp where cp.person = p.id) u
                                         where u.channel is not null), '{}'),
                  'status', p.status, 'profile', p.profile, 'company', p.company, 'role', p.role,
                  'lead_stage', (select l.stage from leads l where l.person = p.id),
                  'interactions', (select count(*)::int from interactions i where i.person = p.id),
                  'drafts', (select count(*)::int from drafts d where d.target_person = p.id)
                ) order by p.id)
                 from norm p where p.nname = g.nname) as people
         from grp g
        order by g.n desc, g.nname`,
      [includeSameNetwork, limit]));
  },

  // soc merge-person --from <id> --into <id>
  //
  // MERGE TWO PERSON ROWS INTO ONE: the same human filed twice (say once from LinkedIn and once from
  // a mailbox) becomes one person with every contact point, draft, message, question, post and lead
  // of both, so one human is one row with their channels and one history. CONSOLE ONLY, like `soc
  // contact`: not in CONTRACT_FLAGS (contract_version is untouched) and nothing is sent.
  //
  // Usage problems (a missing --from / --into, or both naming the same person) are exit 2 before any
  // query. An unknown person on either side is exit 3 naming it, nothing written. Everything else runs
  // in ONE transaction on a dedicated connection, with both people rows locked `for update` in id order
  // (so two merges touching the same people cannot interleave or deadlock), and any refusal is a full rollback.
  //
  // Rows pointing at --from are re-pointed to --into, in this order: contact_points.person,
  // drafts.target_person, interactions.person (plain text, no foreign key), questions.asker,
  // posts.person, leads.person. A person has at most one lead (leads_person_uniq): when BOTH have one
  // the merge is exit 3 naming both lead ids and stages with nothing written (which funnel position
  // wins is the operator's call: remove or edit one lead and re-run); when only --from has one it moves
  // (an UPDATE of `person` alone, so stage, stage_at and every other lead column are kept).
  //
  // --into's row is kept as it is, except `attributes`: --from's attributes are laid UNDER --into's
  // (an --into key wins on a collision). --into's name, profile, status, research columns and addon are
  // untouched; --from's other column values are DROPPED with its row (nothing coalesces them).
  //
  // Before --from is deleted, its NETWORK contact point (address = trimmed profile, else the person id,
  // the `soc person` rule) is inserted onto --into with on conflict (channel, lower(address)) do
  // nothing, so a --from that never had one (the backfill has not run) does not lose which network it
  // was filed on; a --from that had one moved it above and the insert is a no-op.
  //
  // Prints {from, into, moved: {contact_points, drafts, interactions, questions, posts, leads},
  // attributes_merged} (row counts; attributes_merged is how many keys --from added). NOT IDEMPOTENT by design:
  // the --from row is gone, so a re-run is exit 3 "no such person <from>". Interaction ids already minted
  // keep their value (they are content hashes that include the person, see lib/interaction-id.mjs).
  async 'merge-person'() {
    const fromId = need(flag('from'), '--from <id>');
    const intoId = need(flag('into'), '--into <id>');
    if (fromId === intoId) {
      console.error(`--from and --into name the same person (${fromId}): nothing to merge`);
      process.exit(2);
    }
    const c = await db.pool.connect();
    try {
      await c.query('begin');
      const locked = (await c.query(
        `select id, network, profile, created_at, attributes from people where id = any($1::text[]) order by id for update`,
        [[fromId, intoId]])).rows;
      const from = locked.find(r => r.id === fromId);
      const into = locked.find(r => r.id === intoId);
      for (const [id, row] of [[fromId, from], [intoId, into]]) {
        if (!row) {
          await c.query('rollback');
          console.error(`no such person ${id}`);
          process.exit(3);
        }
      }
      const leads = (await c.query(
        `select id, person, stage from leads where person = any($1::text[]) order by person`, [[fromId, intoId]])).rows;
      if (leads.length === 2) {
        await c.query('rollback');
        const [a, b] = [leads.find(l => l.person === fromId), leads.find(l => l.person === intoId)];
        console.error(`both people have a lead: ${fromId} has lead ${a.id} (stage ${a.stage}), ${intoId} has lead ${b.id} (stage ${b.stage}); remove or change one and re-run (nothing was written)`);
        process.exit(3);
      }
      const move = async (table, column) =>
        (await c.query(`update ${table} set ${column} = $2 where ${column} = $1`, [fromId, intoId])).rowCount;
      const moved = {};
      moved.contact_points = await move('contact_points', 'person');
      moved.drafts = await move('drafts', 'target_person');
      moved.interactions = await move('interactions', 'person');
      moved.questions = await move('questions', 'asker');
      moved.posts = await move('posts', 'person');
      moved.leads = await move('leads', 'person');
      const fromAttrs = from.attributes && typeof from.attributes === 'object' ? from.attributes : {};
      const intoAttrs = into.attributes && typeof into.attributes === 'object' ? into.attributes : {};
      const added = Object.keys(fromAttrs).filter(k => !(k in intoAttrs)).length;
      if (added > 0) {
        await c.query(`update people set attributes = $2::jsonb || attributes where id = $1`, [intoId, JSON.stringify(fromAttrs)]);
      }
      await c.query(
        `insert into contact_points (person, channel, address, created_at)
         select $2, network, coalesce(nullif(btrim(profile), ''), id), created_at from people
          where id = $1 and network ~ '^[a-z][a-z0-9_-]*$'
         on conflict (channel, lower(address)) do nothing`,
        [fromId, intoId]);
      await c.query(`delete from people where id = $1`, [fromId]);
      await c.query('commit');
      out({ from: fromId, into: intoId, moved, attributes_merged: added });
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
  },

  // soc channels
  // soc channel --name <n> [--label <text>]
  //
  // THE CHANNEL VOCABULARY (`channels`, schema.sql): the rows `people.network`, `drafts.network`,
  // `interactions.network`, `templates.network` and `contact_points.channel` take their values from.
  // It stores VOCABULARY ONLY: a channel is a place a record belongs to, never a promise that
  // something can send there, and nothing sends on a channel. Neither command is in CONTRACT_FLAGS
  // (operator console, not the add-on contract: contract_version is untouched).
  //
  // `soc channels` is read-only and takes no flags: a JSON array of {name, label, created_at}
  // ordered by name (the order of lib/channels.mjs#channelNames).
  //
  // `soc channel` upserts on name. --name is required and must match the table's own CHECK shape
  // `^[a-z][a-z0-9_-]*$` (a usage error, exit 2, checked before any query, so a bad token writes
  // nothing); --label is optional (a trailing --label with no value is exit 2). A new channel's
  // label defaults to its name. A re-run WITHOUT --label changes nothing; WITH --label it relabels.
  // The name never changes, so no foreign key is touched. Prints {name, label, created_at,
  // inserted}, like `soc contact`. Raw `insert into channels` still works and is the same row.
  async channels() {
    out(await q('select name, label, created_at from channels order by name'));
  },

  async channel() {
    const name = need(flag('name'), '--name <n>');
    if (!CONTACT_CHANNEL.test(name)) {
      console.error(`--name "${name}": expected a lowercase token matching [a-z][a-z0-9_-]*`);
      process.exit(2);
    }
    const label = rest.includes('--label') ? need(flag('label'), '--label <text>') : null;
    const rows = await q(
      `insert into channels (name, label) values ($1, coalesce($2::text, $1))
       on conflict (name) do update set label = coalesce($2::text, channels.label)
       returning name, label, created_at, (xmax = 0) as inserted`, [name, label]);
    out(rows[0]);
  },

  // soc suppressed [--channel <c>]
  //
  // The addresses `scout_mail send --suppress-file` must not mail: every contact point of the channel
  // (default `email`) whose status is `bounced` or `opted_out`, lowercased, de-duplicated, sorted,
  // one per line, PLAIN TEXT with no header -- exactly the file format scout_mail's
  // `_read_address_file` reads (strip each line; skip blank lines and lines starting with `#`).
  // Read-only, and the ONLY command that reads contact_points for anything but listing them: it
  // feeds suppression, never `soc approved` or the queue. Not in CONTRACT_FLAGS (operator console,
  // contract_version untouched). A bad --channel token is exit 2 before any query. An address the
  // mail reader would misread -- whitespace or a control character anywhere in it, or a leading `#`
  // -- is REFUSED (exit 3, nothing on stdout, the contact point ids on stderr) rather than omitted
  // or mangled: a silently dropped suppression is an address that gets mailed.
  async suppressed() {
    const channel = rest.includes('--channel') ? need(flag('channel'), '--channel <c>') : 'email';
    if (!CONTACT_CHANNEL.test(channel)) {
      console.error(`--channel "${channel}": expected a lowercase token matching [a-z][a-z0-9_-]*`);
      process.exit(2);
    }
    const rows = await q(
      `select id, lower(address) as address from contact_points
        where channel = $1 and status in ('bounced', 'opted_out') order by id`, [channel]);
    const unreadable = rows.filter(r => /[\s\u0000-\u001f\u007f-\u009f]/.test(r.address) || r.address.startsWith('#'));
    if (unreadable.length) {
      console.error(`refusing to print: ${unreadable.length} ${channel} address(es) the send suppress-file reader would misread `
        + `(whitespace, a control character or a leading #); fix or remove contact point id(s) `
        + unreadable.map(r => Number(r.id)).join(', '));
      process.exit(3);
    }
    const addresses = [...new Set(rows.map(r => r.address))].sort();
    if (addresses.length) process.stdout.write(addresses.join('\n') + '\n');
  },

  // soc bounced --file <path|-> [--channel <c>] [--reason <text>]
  //
  // The way back from `scout_mail sync --suppress-out`: the file that pass appends permanent-bounce
  // addresses to (one per line; the format scout_mail's `_read_address_file` reads: strip each line,
  // skip blank lines and lines starting with `#`, here also lowercased and de-duplicated) becomes
  // `bounced` contact points, so `soc suppressed` prints them afterwards. `--file -` is stdin.
  // `--channel` defaults to `email`. Not in CONTRACT_FLAGS (operator console, contract_version
  // untouched). A missing --file, a bad --channel, an unreadable file or an address with whitespace
  // or a control character is exit 2 naming the line, before any query.
  // ONE transaction on a dedicated connection (the frame of `soc contact`); each address is locked
  // and read on (channel, lower(address)) and then: `active` -> bounced with the reason (`updated`);
  // `bounced` -> untouched (`already`); `opted_out` -> untouched (`opted_out`: a delivery fact never
  // overwrites the recipient's own choice); no row -> nothing is inserted (a contact point needs a
  // person), the address is listed in `unknown`. Exit 0 whenever the file was readable, unknowns
  // included. A re-run of the same file therefore answers `updated: 0` and writes nothing.
  async bounced() {
    const channel = rest.includes('--channel') ? need(flag('channel'), '--channel <c>') : 'email';
    if (!CONTACT_CHANNEL.test(channel)) {
      console.error(`--channel "${channel}": expected a lowercase token matching [a-z][a-z0-9_-]*`);
      process.exit(2);
    }
    const reason = rest.includes('--reason') ? need(flag('reason'), '--reason <text>') : 'permanent bounce recorded by scout_mail sync';
    const file = need(flag('file'), '--file <path|->');
    let raw;
    try { raw = fs.readFileSync(file === '-' ? 0 : file, 'utf8'); }
    catch (e) { console.error(`--file ${file === '-' ? '(stdin)' : file}: ${e.message}`); process.exit(2); }
    const addresses = [];
    raw.split(/\r?\n/).forEach((line, i) => {
      const a = line.trim();
      if (a === '' || a.startsWith('#')) return;
      if (/[\s\u0000-\u001f\u007f-\u009f]/.test(a)) {
        console.error(`--file line ${i + 1}: an address must not contain whitespace or a control character`);
        process.exit(2);
      }
      addresses.push(a.toLowerCase());
    });
    const list = [...new Set(addresses)];
    const result = { channel, count: list.length, updated: 0, already: 0, opted_out: 0, unknown: [] };
    if (!list.length) return out(result);
    const c = await db.pool.connect();
    try {
      await c.query('begin');
      for (const address of list) {
        const cur = (await c.query(
          `select id, status from contact_points where channel = $1 and lower(address) = $2 for update`,
          [channel, address])).rows[0];
        if (!cur) result.unknown.push(address);
        else if (cur.status === 'active') {
          await c.query(`update contact_points set status = 'bounced', status_reason = $2 where id = $1`, [cur.id, reason]);
          result.updated++;
        }
        else if (cur.status === 'bounced') result.already++;
        else result.opted_out++;
      }
      await c.query('commit');
    } catch (e) {
      await c.query('rollback').catch(() => {});
      throw e;
    } finally {
      c.release();
    }
    out(result);
  },

  // soc export — JSONL backup into the data directory (SCOUT_DATA_DIR, default ./data)
  async export() {
    const dir = flag('dir', db.dataDir);
    fs.mkdirSync(dir, { recursive: true });
    for (const [t, order] of [['channels', 'name'], ['addons', 'name'], ['people', 'id'], ['posts', 'id'], ['contact_points', 'id'], ['campaigns', 'id'], ['templates', 'id'], ['interactions', 'ts, id'], ['questions', 'id'], ['drafts', 'id'], ['ledger', 'id'], ['leads', 'id'], ['unrecorded_sends', 'id']]) {
      const rows = await q(`select * from ${t} order by ${order}`);
      fs.writeFileSync(path.join(dir, t + '.jsonl'), rows.map(r => JSON.stringify(r)).join('\n') + '\n');
    }
    out('exported to ' + dir);
  },

  // soc contract — what an add-on may rely on, as one JSON object. Read-only, no flags, NO DATABASE:
  // an add-on runs it at start-up to refuse a Scout whose contract it was not written against.
  // `commands` and `handout_keys` are the constants the dispatch check and the approved SELECT use,
  // so they cannot drift from what the console enforces. The integer changes only when an existing
  // output or refusal changes meaning or a key is removed or reordered (docs/add-ons.md).
  async contract() {
    out({
      contract_version: CONTRACT_VERSION,
      commands: CONTRACT_FLAGS,
      handout_keys: HANDOUT_KEYS,
      exit_codes: {
        0: 'ok',
        1: 'unexpected failure, or the database refused or was unreachable',
        2: 'usage: unknown command or flag, or a required argument is missing',
        3: 'refusal by the registry (unregistered or paused add-on, cap or gap) or by draft state',
      },
    });
  },

  async help() {
    out(`soc <command>
  migrate                       apply the schema
  queue [--status waiting|approved|sent|skipped|draft|all] [--unaddressed]   (--unaddressed: only drafts with no target_person, ANDed with --status; rows: id, network, kind, status, target_url, body (90 chars), created_at, skip_reason (200 chars; null = no reason stored, not "never declined"))
  show <id>
  address <draft-id> --person <person-id>   attach an existing draft to a person (draft|waiting|approved only; sent/skipped exit 3; unknown draft or person exit 3, nothing written; already that person: exit 0 with already true, no write; an approved draft whose addressee changes goes back to waiting with approved_at cleared, as revise does, because the approver approved it without this recipient); prints {id, status, target_person, previous}
  add --network --kind --url --note --body-file|--body [--facts --question --person --campaign] [--status draft|waiting]
  revise <id> --body-file|--body   (waiting|approved only; sent/skipped/draft cannot be edited)
  approved [--addon <name>]     what is approved and waiting to be sent, one row per draft: ${HANDOUT_KEYS.join(', ')} (--addon: refused with exit 3 if that add-on is unregistered, paused, at its daily cap or inside its minimum gap)
  contract                      the add-on contract as one JSON object, no database needed: contract_version, commands (each with its accepted flags), handout_keys, exit_codes; takes no flags
  addons                        the add-on registry: name, enabled, note, the per-add-on limits, and why a paused one is paused
  addon --name <name> [--note "..."] [--enabled true|false] [--reason "..."] [--daily-cap <n>|none] [--min-gap-min <n>|none]   register an add-on, pause/resume it or set its limits; --enabled false records the reason, --enabled true clears it; omitting a flag leaves that field unchanged, "none" clears a limit (no limit of that kind)
  campaigns                     the campaign list: id, name, purpose, status, the per-campaign limits, created_at, then the send window (send_tz, send_from_hour, send_until_hour, send_days)
  campaign --name <name> [--purpose "..."] [--status active|paused|done] [--daily-cap <n>|none] [--min-gap-min <n>|none] [--ramp-days <n>|none] [--send-tz <IANA zone>|none] [--send-hours <from>-<until>|none] [--send-days <list|range>|none]   create a campaign or change its purpose, status, limits or send window; a new campaign is active, unlimited and has no send window; omitting a flag leaves that field unchanged, "none" clears a limit, the ramp or a send-window part; the send window (campaign-local, e.g. --send-tz Europe/Berlin --send-hours 9-17 --send-days mon-fri; until is exclusive, no wrap past midnight) makes soc approved hand out nothing outside it, and with no --send-tz the campaign has no window; --ramp-days 0, an unknown --status, a zone the database does not know, a bad hours or days value, or hours/days without a zone are usage refusals
  templates [--campaign <id|name>]   the template list: id, campaign, name, network, kind, status, approved_at, the body shortened, created_at (a human approves a template's text on /queue/templates/; nothing creates a draft from it)
  template --campaign <id|name> --name <n> --network <n> --kind <k> --body|--body-file <text> [--status draft|waiting]   store a template or revise it by (campaign, name); a {{field}} placeholder is checked for syntax and never filled in by this command; --network must be a row of the channels table (a new channel is \`soc channel\` first); --status draft|waiting only, and revising an approved template puts it back to waiting
  template render --campaign <id|name> --name <n> (--person <id> [--person <id> ...] | --all)   read-only preview, writes nothing: fills the stored template's {{field}} placeholders from each person's attributes and prints one {person, complete, text, missing} per person (text is null unless complete; an unknown person id is error "no such person"); exit 3 if any entry is incomplete or unknown
  pace [--network <network>] [--addon <name>] [--campaign <id>]   time of the last send and number of sends in the last 24 hours (--addon: that add-on's own figures plus minutes since its own last send; refused with exit 3 if unregistered, and not combinable with --network; --campaign: that campaign's own sent_24h, last_sent_at and mins_since_last, counting every send of its drafts whoever reported it, null/0 for a campaign that never sent, plus effective_cap, the daily cap in force after the ramp (null with no daily_cap) and send_window_open (true or false by the campaign's send window right now, null when it has no send_tz); a non-integer id or a combination with --addon or --network is exit 2, an unknown campaign exit 3)
  sent <id> --url <url> [--outcome ...] [--addon <name>]   approved only (--addon: who filed the report, written on the ledger row and the out-interaction; refused with exit 3 if unregistered; the identical report repeated (same --url and same --addon) answers exit 0 with already: true and the existing receipt)
  failed <id> --reason "..." [--addon <name>]    approved only: a send attempt that did NOT go out -- back to waiting with the reason (use sent, not this, if it did go out; --addon: who filed the report, stored on the draft beside the reason, refused with exit 3 if unregistered; the identical report repeated (same --reason and same --addon) answers exit 0 with already: true and writes nothing)
  inbound --network --text [--id --person --address --url --reply-to --draft --kind --ts --note --file --addon]   a reply received: repeatable -- the same report twice stores one row and answers inserted:false (--id is the caller's own idempotency key; --draft <id> names the draft the reply answers, as --reply-to names an interaction -- one or the other, exit 3 for a draft that is unknown or never reported sent; --file <path|->: a JSONL batch of reports (keys network text id person address url reply_to draft kind ts note), validated whole then written in one transaction, any per-report flag with it is exit 2; --addon: who filed it, refused with exit 3 if unregistered)
  outbound (--file <path|->) | (--network (--person <id> | --address <a>) --text [--kind --ts --url --note --campaign --id])   a message you sent by hand, filed: the out interaction with no draft (console only, not part of the add-on contract; nothing is sent, no lead stage changes, no draft or ledger row is written). --person must exist (exit 3), --address resolves through the person's contact points (exit 3 for none), giving both or neither is exit 2; --network must be a channel (exit 2); --kind is one of post, comment, reply, thread, connect, dm (default dm); --ts must be a real minute stamp YYYY-MM-DD HH:MM (a T is accepted; default the current UTC minute; an approximate ~ stamp is exit 2 because soc funnel never counts it); --campaign <id|name> (unknown is exit 3); the same report twice stores one row and answers inserted:false (--id is your own idempotency key). --file <path|-> files a JSONL batch instead, the file \`scout_mail sent-sync --hand-out\` writes (ids mailout-<hex>): each line is the flag names without dashes (network and text, exactly one of person|address, optional ts, kind, url, note, id; no campaign, no draft, no add-on), the whole file is validated before the first statement and written in ONE transaction (on conflict (id) do nothing, so a re-run answers inserted 0), a malformed line is exit 2, an unknown network, person or an address with no contact point is exit 3 naming the line, and either way nothing is stored; answers {count, inserted, results}; it cannot be combined with the per-message flags (exit 2). A hand answer removes the person from soc needs-reply and counts as written-to in soc funnel and soc leads --untouched
  question --network --question [--asker --role --to-us true --topic --answer --context --source --url]
  person --id --name --network [--attr key=value ... --attrs '{"key":"value"}' --unset key ...] [--location <t> --timezone <IANA name> --role <t> --company <t> --job-hunting true|false --researched-at <ISO 8601>] [--addon <name>] [...]   upsert: an existing person only gets --status and --relevance updated (relevance only if given); --name is unchanged; without --status the status resets to "watching" -- unless attributes or research flags are given, which leave the status alone. Research flags (people.location/timezone/role/company/job_hunting/researched_at, storage only) refresh only the column they name, none clears a column, and a value flag without --researched-at stamps researched_at = now(); an empty value, an unknown or numeric-offset --timezone, a bad --job-hunting or an unparseable --researched-at is exit 2. --addon <name> (optional) attributes the person to a registered add-on, as on post (an unregistered name is exit 3 and nothing is written, a trailing --addon is exit 2, a paused add-on is still accepted, a run naming another add-on re-attributes, a run with none keeps the stored name; not part of the add-on contract). Attributes (people.attributes, storage only) merge over the stored ones: keys [a-z][a-z0-9_]*, string values; --unset key removes one; a bad token is exit 2. It also files the person's contact point on --network in the same statement (see contact)
  people [--network <n>] [--status <s>] [--addon <name>] [--unresearched | --researched-before <ISO 8601>] [--published-since <ISO 8601>] [--no-contact-point] [--limit <n>]   read-only JSON array of people with their research columns, least recently researched first (never-researched first): id, name, network, channels (people.network plus the person's contact point channels, sorted, distinct), status, segment, location, timezone, role, company, job_hunting, researched_at, last_published_at (max published_at over every kind, comments and reposts included; null with no dated post), addon (the add-on that attributed the person, null when none; always the last key); --network keeps people filed on that network or holding a contact point on that channel; --addon keeps only the people that add-on attributed (an unregistered name is exit 3, a trailing flag exit 2, a paused add-on is accepted, ANDed with the other filters before --limit, unattributed people never match); --unresearched is researched_at IS NULL, --researched-before is an exclusive upper bound that drops never-researched rows, giving both is exit 2; --published-since is an inclusive lower bound on last_published_at (people with no dated post never match), ANDed with the other filters, --limit applied after; --no-contact-point keeps only the people whose own network has no contact point of any status (shared-profile collisions the contact_points backfill skipped; the read that must be empty before people.network can be dropped; find who holds the address with soc contacts, resolve with soc merge-person), ANDed with the other filters, no key added; storage readout only, nothing reads it to approve or send; --limit defaults to 50, max 500 (exit 2 otherwise)
  needs-reply [--campaign <id|name>] [--network <n>] [--limit <n>]   read-only JSON array, one row per person who needs a reply, oldest waiting first: id, name, network, channels (people.network plus the person's contact point channels, sorted, distinct), status, last_in_ts, last_in_id, campaign_id, text (the last four are the person's latest interaction, inbound by definition; campaign_id is that message's own campaign, null if none); a person needs a reply when that latest interaction is inbound and no waiting or approved draft is addressed to them (a draft-status row does not count), the same list as the Django admin's "needs a reply" filter; --campaign keeps only people contacted in it (a sent draft of it or an out interaction naming it; an unknown campaign is exit 3); --network keeps a person filed on that network or holding a contact point on that channel, whatever its status (as people --network; the network key still prints people.network and channels lists every channel the person is reached on); "latest" is a text sort on ts, so an approximate ~ stamp sorts last; a person you answered by hand leaves the list once the answer is filed with soc outbound; storage readout only, not part of the add-on contract; --limit defaults to 50, max 500 (exit 2 otherwise)
  waiting-on-them [--campaign <id|name>] [--network <n>] [--quiet-days <n>] [--limit <n>]   read-only JSON array, one row per person WE wrote to who went quiet, longest quiet first: id, name, network, channels (people.network plus the person's contact point channels, sorted, distinct), status, last_out_ts, last_out_id, campaign_id, last_sent_at, days_quiet (the person's latest interaction is outbound, last_out_ts, last_out_id and campaign_id being that message's; last_sent_at is the newest sent_at of their sent drafts of any campaign and days_quiet the whole days since it on the database clock, both null when they have none, never aged from the free-text ts); a person is listed when no waiting or approved draft is addressed to them and none of their contact points is bounced or opted_out (wider than the Django admin's "waiting on them" filter, which ignores both); --quiet-days <n> (1..3650, else exit 2) keeps only people whose last_sent_at is at least n days old, so a person with no sent draft is excluded with it and listed last without it; --campaign and --network as in needs-reply (--network: a person filed on that network or holding a contact point on that channel, whatever its status; a bounced or opted_out contact point still excludes the person, though it still counts in channels; the network key still prints people.network and channels lists every channel the person is reached on; an unknown campaign is exit 3); "latest" is a text sort on ts, so an approximate ~ stamp sorts last; storage readout only, not part of the add-on contract; --limit defaults to 50, max 500 (exit 2 otherwise)
  leads [--stage <s>] [--stage-before <ISO 8601>] [--untouched] [--network <n>] [--limit <n>]   read-only JSON array, one row per lead, oldest stage first (stage_at, then id): id (the lead id, a string), person, name, network, channels (people.network plus the person's contact point channels, sorted, distinct), stage, stage_at, days_in_stage (whole days since stage_at on the database clock), deferred_until (YYYY-MM-DD text, null unless the lead is deferred with a return date), days_until_due (deferred_until minus the database's current date; negative = overdue; null with no date; due-back is the windowed read), open_drafts (drafts addressed to the person in draft, waiting or approved), sent_since_stage (their sent drafts with sent_at >= stage_at), hand_sent_since_stage (their out interactions with no draft and a minute-precision ts >= stage_at; ts read as UTC; an approximate ~ stamp never counts), last_sent_at (newest sent_at of their sent drafts, null if none), suppressed (a contact point is bounced or opted_out); --stage is one of candidate, commented, invited, connected, talking, client, dead, deferred (else exit 2), --stage-before is an exclusive upper bound on stage_at (missing or unparseable is exit 2), --untouched keeps only leads with no open draft, none sent since stage_at (draft or hand-sent) and not suppressed (--stage connected --untouched is "accepted and not written to"); --network keeps a person filed on that network or holding a contact point on that channel, whatever its status (as needs-reply; the network key still prints people.network and channels lists every channel the person is reached on; an unused channel is []); "written to" is drafts.sent_at plus hand_sent_since_stage, and a hand-sent message is seen only if it was recorded as an out interaction with no draft (soc outbound or import); an unrecorded one is invisible to any database read; storage readout only, not part of the add-on contract; --limit defaults to 50, max 500 (exit 2 otherwise)
  funnel [--stage <s>] [--blocker <b>] [--limit <n>]   read-only JSON object {counts, unaddressed_open_drafts, people}: every lead's step and its single blocker in one read. counts = [{stage, blocker, people}] over the whole funnel (flags ignored; stage order then blocker order; zero groups omitted); unaddressed_open_drafts = waiting or approved drafts with no target_person (counted, never a blocker; soc queue --unaddressed lists them, soc address <draft-id> --person <id> fixes one); people = one row per lead, oldest stage first (stage_at, then id): id (the lead id, a string), person, name, network, channels (as leads), stage, stage_at, days_in_stage (database clock), blocker, timezone, researched_at, drafts_draft, drafts_waiting, drafts_approved (drafts addressed to the person by status), last_sent_at, out_without_draft (their out interactions with no draft_id, all time: information only), hand_sent_since_stage (those with a minute-precision ts >= stage_at, read as a UTC stamp; feeds the blocker), recipient_local_hour (the hour now in people.timezone on the database clock, null when the zone is missing or unknown), drafts_approved_held (approved drafts whose campaign has both send hours and they are shut now in people.timezone, until exclusive, send_days not applied; a draft with no campaign or no hours is never held); waiting_for_recipient_hours is a READ: the hand-out (soc approved) still judges the campaign window in the campaign's own zone and the add-on's runner still decides the send; blocker = first match of: stage dead -> dead_end, client -> none, deferred -> deferred; a bounced or opted_out contact point -> suppressed; stage invited -> waiting_on_them; for candidate/commented/connected/talking: researched_at null -> not_researched, timezone null -> no_timezone, a draft in status draft -> draft_unfinished, else waiting -> waiting_for_approval, else approved drafts that are ALL held for the recipient -> waiting_for_recipient_hours, else approved -> approved_not_sent, latest interaction inbound -> needs_reply, a sent draft with sent_at >= stage_at or a hand-sent out interaction (no draft, recorded by soc outbound or import) since stage_at -> waiting_on_them, else no_text; --stage is one of the lead stages and --blocker one of the values above (else exit 2); --limit defaults to 50, max 500 (exit 2 otherwise) and trims only people; storage readout only, not part of the add-on contract
  due-back [--from YYYY-MM-DD] [--until YYYY-MM-DD] [--network <n>] [--limit <n>]   read-only JSON array, one row per deferred lead that has a return date, earliest first (deferred_until, then id): id (the lead id, a string), person, name, network, channels (people.network plus the person's contact point channels, sorted, distinct), stage_at, deferred_until (YYYY-MM-DD text), days_until_due (deferred_until minus the database's current date; negative = overdue), pain, next_step, suppressed (a contact point is bounced or opted_out; still listed); --from and --until are inclusive real calendar dates (else exit 2; --from after --until is exit 2); with neither flag the window is due today or overdue (<= the database's current date), with one flag the other side is open; --network keeps a person filed on that network or holding a contact point on that channel, whatever its status (as needs-reply; the network key still prints people.network and channels lists every channel the person is reached on; an unused channel is []); a deferred lead with no return date (parked without --until) is NOT listed; --limit defaults to 50, max 500 (exit 2 otherwise); storage readout only, not part of the add-on contract
  progress [--campaign <id|name>]   read-only JSON array, one row per campaign in id order (--campaign keeps one; an unknown campaign is exit 3, any other flag exit 2): id, name, status, drafts, waiting, approved, sent, skipped, sent_24h, last_sent_at, contacted, replied, needs_reply -- lifetime counts of its drafts by status, sent_24h on the database clock, and the people figures of the Django admin's Campaigns pane (contacted: a sent draft of it or an out interaction naming it; replied: contacted people with an inbound message naming it or naming none; needs_reply: contacted people whose latest interaction is inbound and who have no waiting or approved draft, as soc needs-reply --campaign lists them); a campaign with nothing prints zeros and a null last_sent_at; storage readout only, not part of the add-on contract
  post --person --url --kind post|comment|repost [--text|--text-file --published-at --reactions --comments --parent-url --addon]   store one thing a person published, by url (storage only; nothing reads it to approve or send): the same url again refreshes text, counts, published_at and parent_url only for a flag you give and prints inserted:false; never changes person or kind (exit 3 naming both for a url stored under another pair, and for an unknown person); --addon <name> (optional) attributes the row to a registered add-on, as on sent (an unregistered name is exit 3 and nothing is written, a paused add-on is still accepted, a re-run naming another add-on re-attributes, a re-run with none keeps the stored name; not part of the add-on contract); a missing flag, bad --kind, a count that is not a non-negative whole number or an unparseable --published-at is exit 2
  posts [--person <id>] [--kind <k>] [--since <ISO 8601>] [--addon <name>] [--limit <n>]   read-only JSON array of stored posts, newest published_at first (undated last): id, person, url, kind, text, published_at, reactions, comments, parent_url, collected_at, addon (the registered add-on that filed the post, null when none); --since is inclusive and drops undated rows; --addon keeps only the posts that add-on attributed (an unregistered name is exit 3); --limit defaults to 50, max 500 (exit 2 otherwise)
  dossier <person-id> [--posts <n>]   read-only, writes nothing: one JSON object with everything stored about a person (storage readout only: nothing reads it to approve or send; not part of the add-on contract): person (the whole people row, nulls stay null; addon, the add-on that attributed the person, is the last key), posts {count, last_published_at (over every kind, comments and reposts included), last_collected_at, recent (the newest --posts, default 10, 1..100, in the posts order, each with the posts keys (addon included, null when none) plus touches: our interactions whose post_url equals the post's url exactly, as {id, ts, direction, kind, draft_id} ordered by ts text then id)}, interactions {out_count, in_count, last_out_ts (max by text)}, then drafts [every unsent draft addressed to the person: status draft, waiting or approved, oldest first, as {id, network, kind, status, campaign_id, target_url, target_note, body, question, created_at, approved_at, fail_reason, failed_at}; [] when none], then contacts [the person's contact points as {id (a number), channel, address, label, status (every status shown, bounced and opted_out included), status_reason, created_at, addon}, ordered by channel then id; [] when none], then, last, lead (the person's leads row or null: {id, stage (candidate, commented, invited, connected, talking, client, dead, deferred), stage_at (since when at this stage; moves only on a stage change), days_in_stage (whole days on the database clock), deferred_until (YYYY-MM-DD text or null), days_until_due (deferred_until minus the database's current date, negative = overdue, or null), source_url, pain, next_step, created_at, updated_at}; null when the person has no lead); an unknown person is exit 3, a missing or extra id or a bad --posts is exit 2
  messages <person-id> [--campaign <id|name>] [--limit <n>]   read-only JSON array of the person's interactions, both directions, oldest first: id, ts, direction, network, kind, campaign_id, in_reply_to, draft_id, post_url, addon, text, note (nulls stay null; campaign_id and draft_id are strings); --limit keeps the NEWEST n (default 50, 1..500, else exit 2) and prints them oldest first; --campaign filters on the message's own campaign_id (a message naming none is excluded; an unknown campaign is exit 3); "latest" is a text sort on ts, so an approximate ~ stamp sorts last; an unknown person is exit 3, a person with no messages is []; storage readout only, not part of the add-on contract
  contact --person <id> --channel <c> --address <a> [--label <text>] [--status active|bounced|opted_out] [--reason <text>] [--addon <name>]   store where a person can be reached (storage only for sends: nothing reads it to approve or send; soc migrate backfills one per existing person and soc person files one for each person it adds, on the person's network, address = trimmed profile else the person id, never overwriting one already filed); upsert on (channel, lower(address)): a re-run refreshes label, status and reason only where the flag is given and prints inserted:false; --addon <name> (optional) attributes the contact point to a registered add-on, as on person (an unregistered name is exit 3 and nothing is written, a trailing --addon is exit 2, a paused add-on is still accepted, a run naming another add-on re-attributes, a run with none keeps the stored name; not part of the add-on contract); the same address under another person, or an unknown person, is exit 3 and writes nothing; --reason needs --status; a missing flag, a channel that is not [a-z][a-z0-9_-]* or not a row of the channels table (a new channel is \`soc channel\` first), or a bad status is exit 2
  contacts [--person <id>] [--channel <c>] [--status <s>] [--address <a>] [--addon <name>] [--limit <n>]   read-only JSON array of contact points ordered by person, channel, id: id, person, channel, address, label, status, status_reason, created_at, addon (the add-on that attributed the contact point, null when none; always the last key) (--address: case-insensitive exact match; --addon keeps only that add-on's contact points (an unregistered name is exit 3, a trailing flag exit 2, a paused add-on is accepted, ANDed with the other filters before --limit, unattributed rows never match); --limit 1..1000, default 100)
  same-person [--include-same-network] [--limit <n>]   read-only JSON array of GROUPS of people rows whose normalised name (lower case, trimmed, runs of whitespace collapsed) is equal, the finder for soc merge-person (console only, not part of the add-on contract; nothing is merged or sent): each group is {name, count, people: [...]}, a person is id, name, network, channels, status, profile, company, role, lead_stage (null with no lead), interactions, drafts (counts); by default a group is kept only when its rows have at least two distinct people.network values, --include-same-network keeps same-network groups too; a match is a CANDIDATE only (common names collide): check the rows, then soc merge-person --from <id> --into <id> (two people both holding a lead is exit 3 there, visible here as two lead_stage values); groups by count desc then name, people by id; --limit is the number of groups, defaults to 50, max 500 (exit 2 otherwise)
  merge-person --from <id> --into <id>   put a person filed twice back into ONE row (console only, not part of the add-on contract; nothing is sent): in one transaction every contact point, draft (target_person), interaction, question (asker), post and the lead of --from move to --into, --from's attributes are laid under --into's (an --into key wins) and --from's row is deleted; --into's name, profile, status, research columns and addon are kept and --from's other column values are dropped with its row; --from's network contact point is filed on --into first unless that address is already held; both people having a lead is exit 3 naming both leads and nothing is written; a missing flag or --from equal to --into is exit 2; an unknown person is exit 3; not idempotent (a re-run is exit 3 no such person <from>); interaction ids already minted keep their value, and because they are content hashes that include the person, a re-sent identical report naming the old id is refused as an unknown person, not deduped; prints {from, into, moved: {contact_points, drafts, interactions, questions, posts, leads}, attributes_merged}
  channels   read-only JSON array of the channel vocabulary, ordered by name: name, label, created_at (vocabulary only: a channel is a place a record belongs to, never a promise that something can send there; not part of the add-on contract)
  channel --name <n> [--label <text>]   add a channel or relabel one (idempotent upsert on name; vocabulary only: a channel is a place a record belongs to, never a promise that something can send there, and nothing sends on it): --name must be [a-z][a-z0-9_-]*, --label defaults to the name on a new channel; a re-run without --label changes nothing, with --label it relabels, the name never changes; prints name, label, created_at and inserted; a missing --name, a bad name or a trailing --label is exit 2 and writes nothing; once added, the channel is accepted by contact --channel and template --network; not part of the add-on contract
  mail-batch --from <address> --subject <subject>   read-only: the JSON batch \`scout_mail send -\` reads, one item per approved email draft the hand-out serves ({id, approved, thread, ledger {network, person, draft}, spec {from, to, subject, body_text}}); a draft with no target_person, of kind post or thread, or whose person has not exactly one active email contact point is refused on stderr and left out (exit 3, the complete items still on stdout); --from and --subject are passed through verbatim; sends nothing (console only, not part of the add-on contract)
  mail-sent --file <path|->   the way back from \`scout_mail send --sent-out\`: read that journal (a JSON list of {thread, message_id, to, ledger, sent_at}) and record each entry against the draft \`ledger.draft\` names, the way \`soc sent\` does (status sent, the ledger row and the out-interaction) but with the journal's sent_at as the send time and sent_url = mid:<Message-ID without angle brackets>; a draft already sent with that url is \`already\` and nothing is written; an entry with no ledger.draft, no message_id or an unparseable sent_at, a missing draft, a draft that is not approved, a sent draft with another url, or a ledger.network / ledger.person that disagrees with the draft is listed in refused and never guessed, the rest applied in one transaction; prints JSON {count, recorded, already, refused: [{message_id, reason, to, draft}]}, exit 0 when every entry is recorded or already, 3 when any is refused (complete result still on stdout), 2 for a missing or unreadable --file or a journal that is not a list of objects; console only, not part of the add-on contract\n  suppressed [--channel <c>]   read-only plain text, not JSON: the bounced and opted_out contact addresses of a channel (default email), lowercase, sorted, one per line, nothing when there are none -- the file for \`scout_mail send --suppress-file\`; an address that file's reader would misread (whitespace, a control character, a leading #) is exit 3 naming the contact point ids, with nothing printed; a bad --channel is exit 2
  unrecorded [--status flagged|dismissed|filed] | --file <path|-> | confirm <id> [--person <id>] | dismiss <id>   the hand-sent messages no thread header matches (console only, not part of the add-on contract; nothing is filed on a guess). --file <path|-> ingests what \`scout_mail sent-sync --unrecorded-out\` writes (JSONL: id, message_id, to [addresses], subject, text, ts), the whole file validated before the first statement (a malformed line is exit 2) and written in ONE transaction: a message the base already knows (an interaction with that id, or a draft whose sent_url is mid:<Message-ID>) is skipped; a recipient is matched to contact points of channel email (any status), a free-mail domain (gmail.com, outlook.com, ...) by the FULL address and any other domain by the domain; exactly one matching person is stored as the candidate, several persons are stored flagged with no candidate, none is NOT stored and counted as no_contact_point; a message already stored (flagged, dismissed or filed) is never re-flagged; answers {count, flagged, already_known, already_flagged, no_contact_point}. With no flag it lists the stored ones (read-only JSON, --status default flagged, oldest first: id, ts, to_addrs, subject, candidate_person, status). confirm <id> files ONE out interaction (email, dm, same id, the stored text and minute) for --person or the stored candidate and sets status filed, in one transaction; exit 3 and nothing written when there is neither, the person does not exist, or the id is unknown or not flagged. dismiss <id> sets status dismissed (exit 3 when unknown or not flagged)
  bounced --file <path|-> [--channel <c>] [--reason <text>]   the way back from \`scout_mail sync --suppress-out\`: read that file (one address per line, blank and # lines skipped, lowercased) and set every matching \`active\` contact point of the channel (default email) to bounced with the reason (default "permanent bounce recorded by scout_mail sync"); a bounced one is left as it is, an opted_out one is never overwritten, an address with no contact point is listed and nothing is created; prints JSON {channel, count, updated, already, opted_out, unknown}, exit 0 whenever the file was readable, one transaction, a re-run answers updated 0; a missing --file, a bad --channel, an unreadable file or an address with whitespace or a control character is exit 2 before any query
  export [--dir <path>]       JSONL copy into ./data (or SCOUT_DATA_DIR)`);
  },
};

try {
  const name = cmd ?? 'help';
  const fn = Object.hasOwn(commands, name) ? commands[name] : undefined;
  if (!fn) { console.error('unknown command: ' + cmd); await commands.help(); process.exitCode = 2; }
  else {
    // The contract's flag check, once, before the command: an unknown flag on one of the eight
    // contract commands is refused here, so it can reach neither the database nor a write.
    const refusal = unknownFlagMessage(cmd);
    if (refusal) { console.error(refusal); process.exitCode = 2; }
    else {
      if (!NO_DATABASE.has(name)) db = await import('../lib/db.mjs');
      await fn();
    }
  }
} catch (e) {
  console.error('error:', e.message);
  process.exitCode = 1;
} finally {
  await close();
}
