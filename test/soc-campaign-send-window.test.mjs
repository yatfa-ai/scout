// Pins the campaign SEND WINDOW at the hand-out (scout-286): `campaigns.send_tz`,
// `send_from_hour`, `send_until_hour` and `send_days`, enforced by `commands.approved` in
// bin/soc.mjs through CAMPAIGN_SEND_WINDOW_SQL and reported by `soc pace --campaign` as
// `send_window_open`.
//
// What it is for. Until the window existed a campaign's policy said HOW MUCH it may send (daily_cap,
// min_gap_min, ramp_days) and nothing said WHEN, so `soc approved` handed drafts out at 03:00 on a
// Sunday. The zone is DATA per campaign: a campaign with no `send_tz` has no window and behaves as
// it always did. The console half (flags, validation, stored shapes) is pinned in
// test/soc-campaign-command.test.mjs and the export/import round trip in test/import-ledger.test.mjs.
//
// THE CLOCK IS THE DATABASE'S `now()` AND A TEST CANNOT MOVE IT, so every example is built RELATIVE
// to the instant it runs at: it asks the database for the campaign zone's current local hour and
// ISO weekday and writes a window that contains it, or one that provably excludes it. The zones are
// the fixed-offset `Etc/GMT±N` ones (no daylight saving), and `settled` re-runs an example whose
// local hour rolled over while it ran (a 1-in-3600 event at most) instead of letting it flake.
//
// Properties pinned, each with the mutation it catches (run by hand for the PR, see the ticket):
//   * inside the hours, handed out; outside, withheld (an EMPTY queue at exit 0) and nothing is
//     written -- the draft stays `approved` -- so it comes out again when the window opens.
//       mutant: the predicate dropped from the hand-out.
//   * `send_until_hour` is EXCLUSIVE and `send_from_hour` INCLUSIVE.
//       mutant: `<=` on until (or `>` on from).
//   * the hour is read in the CAMPAIGN'S zone: two campaigns with the SAME numeric window in
//     different zones are judged against one `now()`, one open and one shut.
//       mutant: evaluated in UTC instead of send_tz.
//   * the weekday is the campaign-local one, and a wrong weekday withholds with the hours open.
//       mutant: days ignored; or the UTC weekday used.
//   * no `send_tz` is no window, whatever the other three columns hold; a campaign-less draft is
//     never held; a zone alone (no hours, no days) is a window that is always open.
//   * composition: the window sits beside the add-on gate, the cap and the lifecycle clause and
//     releases nothing any of them withheld; the reports (`soc sent`) are never gated.
//   * `soc pace --campaign` says true / false / null from the same fragment.
//
// Runner — built-in node:test; a real Postgres is needed for every example (each is a claim about
// rows). This suite creates its own scratch database from schema.sql and drops it again. DSN search
// order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres the examples are
// skipped honestly.
//
// Run: npm test   (or: node --test test/soc-campaign-send-window.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_campaign_send_window_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

function connectOnce(connectionString) {
  const c = new pg.Client({ connectionString });
  return c.connect().then(() => c).catch(e => { c.end().catch(() => {}); throw e; });
}

async function probeDsn() {
  for (const dsn of CANDIDATE_DSN) {
    try {
      const c = await connectOnce(dsn);
      await c.end();
      return dsn;
    } catch { /* try the next one */ }
  }
  return null;
}

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // env wins over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
      env: { ...process.env, DATABASE_URL: dbUrl },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    c.stdout.on('data', d => { stdout += d; });
    c.stderr.on('data', d => { stderr += d; });
    c.on('exit', code => resolve({ code, stdout, stderr, output: stdout + stderr }));
    c.on('error', reject);
  });
}

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from addons');
  await sql('delete from people');
}

// A campaign made through the console, the way an operator makes one. `window` is the list of
// `soc campaign` flags that set it, so the writer under test is the real one.
const campaign = async (name, windowFlags = [], extra = []) => String(
  JSON.parse((await socOk(['campaign', '--name', name, ...windowFlags, ...extra])).stdout).id);

async function approvedDraft(body, campaignId = null) {
  const args = ['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', body, '--note', body, '--status', 'waiting'];
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const id = Number(JSON.parse((await socOk(args)).stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  return id;
}

async function handedOut(args = ['approved']) {
  const rows = JSON.parse((await socOk(args)).stdout);
  assert.ok(Array.isArray(rows), `soc ${args.join(' ')} must print a JSON array`);
  return rows.map(r => Number(r.id));
}

const paceOf = async id => JSON.parse((await socOk(['pace', '--campaign', String(id)])).stdout);

// The zone's current LOCAL hour (0-23) and ISO weekday (1 = Monday), straight from the database
// clock the hand-out reads, so the example and the code under test cannot disagree about "now".
const localNow = async tz => (await sql(
  `select extract(hour from now() at time zone $1)::int as h,
          extract(isodow from now() at time zone $1)::int as dow`, [tz]))[0];

const DAY = ['', 'mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
const dayName = dow => DAY[dow];
const otherDays = dow => DAY.slice(1).filter((_, i) => i + 1 !== dow);

// Fixed-offset zones (no daylight saving), in the POSIX-inverted Etc/GMT naming: Etc/GMT-5 is
// UTC+5. None is UTC itself, so an evaluation in UTC always differs from an evaluation in the zone.
const ZONES = ['Etc/GMT-5', 'Etc/GMT+3', 'Etc/GMT-9', 'Etc/GMT+7', 'Etc/GMT-2', 'Etc/GMT+10'];

// A zone whose local hour is 3..20, so "one hour before" and "one hour after" both exist inside the
// day and no example sits on a day edge.
async function midDayZone(not = []) {
  for (const tz of ZONES) {
    if (not.includes(tz)) continue;
    const { h } = await localNow(tz);
    if (h >= 3 && h <= 20) return tz;
  }
  throw new Error('no fixed-offset zone has a local hour in 3..20: impossible, the offsets span 24 hours');
}

// Re-run an example whose zone's local hour changed while it ran: the window it built was valid for
// the hour it read, and the hand-out may have read the next one. Three tries, then a real failure.
async function settled(tz, body) {
  let last;
  for (let attempt = 0; attempt < 3; attempt++) {
    const before = await localNow(tz);
    try {
      await body(before);
      const after = await localNow(tz);
      if (after.h === before.h && after.dow === before.dow) return;
    } catch (e) {
      const after = await localNow(tz);
      if (after.h === before.h && after.dow === before.dow) throw e;
      last = e;
    }
  }
  throw last ?? new Error('the zone\'s local hour kept rolling over: example could not settle');
}

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;

  adminClient = await connectOnce(adminUrl);
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();

  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — send window checks skipped';

test('a draft is handed out while the local hour is inside the window and withheld, untouched, outside it', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h }) => {
    await reset();
    const inside = await campaign('inside', ['--send-tz', tz, '--send-hours', `${h}-${h + 1}`]);
    const closed = await campaign('closed', ['--send-tz', tz, '--send-hours', `0-${h}`]);
    const notYet = await campaign('not yet open', ['--send-tz', tz, '--send-hours', `${h + 1}-24`]);
    const a = await approvedDraft('in the window', inside);
    const b = await approvedDraft('the window has already closed', closed);
    const c = await approvedDraft('the window has not opened yet', notYet);
    assert.deepEqual(await handedOut(), [a], 'only the campaign whose window holds this hour is handed out');
    assert.deepEqual(
      (await sql(`select id::int as id, status from drafts where id = any($1) order by id`, [[b, c]])),
      [{ id: b, status: 'approved' }, { id: c, status: 'approved' }],
      'withholding writes nothing: the drafts stay approved and wait for the window');
    // The window opening is the ONLY thing needed to release the held work.
    await sql(`update campaigns set send_until_hour = 24, send_from_hour = 0 where id = $1`, [notYet]);
    assert.deepEqual(await handedOut(), [a, c], 'the next call after the window opens hands the held drafts out');
  });
});

test('withholding everything is an empty queue at exit 0, never a refusal', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h }) => {
    await reset();
    const id = await campaign('shut', ['--send-tz', tz, '--send-hours', `${h + 1}-24`]);
    await approvedDraft('held', id);
    const r = await soc(['approved']);
    assert.equal(r.code, 0, `an empty hand-out is exit 0, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '');
    assert.deepEqual(JSON.parse(r.stdout), []);
  });
});

test('the window is [from, until): the first hour is in, the until hour is out, and 0-24 never closes', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h }) => {
    await reset();
    const startsNow = await campaign('starts now', ['--send-tz', tz, '--send-hours', `${h}-24`]);
    const endsNow = await campaign('ends now', ['--send-tz', tz, '--send-hours', `0-${h}`]);
    const allDay = await campaign('all day', ['--send-tz', tz, '--send-hours', '0-24']);
    const a = await approvedDraft('from is inclusive', startsNow);
    await approvedDraft('until is exclusive', endsNow);
    const c = await approvedDraft('0-24 is every hour', allDay);
    assert.deepEqual(await handedOut(), [a, c]);
  });
});

test('the hour is read in the campaign\'s own zone: one numeric window in two zones is open in one and shut in the other', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const zoneA = await midDayZone();
  const zoneB = await midDayZone([zoneA]);
  // Both zones have a local hour in 3..20 but they differ (the offsets differ), and neither is UTC.
  await settled(zoneA, async ({ h: hourA }) => {
    const { h: hourB } = await localNow(zoneB);
    assert.notEqual(hourA, hourB, 'premise: the two zones are at different local hours');
    const utcHour = (await sql(`select extract(hour from now() at time zone 'UTC')::int as h`))[0].h;
    assert.notEqual(hourA, utcHour, 'premise: zone A is not at the UTC hour');
    await reset();
    const flags = zone => ['--send-tz', zone, '--send-hours', `${hourA}-${hourA + 1}`];
    const a = await campaign('zone a', flags(zoneA));
    const b = await campaign('zone b', flags(zoneB));
    const draftA = await approvedDraft('same hours, zone A', a);
    await approvedDraft('same hours, zone B', b);
    assert.deepEqual(await handedOut(), [draftA],
      'one `now()` is read in each campaign\'s own zone: the window holding A\'s local hour does not hold B\'s');
  });
});

test('the weekday is the campaign-local one: days listing today open, days listing every other day shut, and the hours must hold too', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h, dow }) => {
    await reset();
    const today = dayName(dow);
    const onDay = await campaign('today listed', ['--send-tz', tz, '--send-days', today]);
    const offDay = await campaign('today not listed', ['--send-tz', tz, '--send-days', otherDays(dow).join(',')]);
    const dayOkHoursShut = await campaign('day ok, hours shut', ['--send-tz', tz, '--send-days', today, '--send-hours', `${h + 1}-24`]);
    const both = await campaign('day and hour ok', ['--send-tz', tz, '--send-days', today, '--send-hours', `${h}-${h + 1}`]);
    const a = await approvedDraft('right weekday', onDay);
    await approvedDraft('wrong weekday', offDay);
    await approvedDraft('right weekday, wrong hour', dayOkHoursShut);
    const d = await approvedDraft('right weekday and hour', both);
    assert.deepEqual(await handedOut(), [a, d]);
  });
});

test('the weekday is read in the campaign\'s zone: zones a day apart, one days list, one open and one shut', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // UTC+12 and UTC-12 are 24 hours apart, so their calendar days ALWAYS differ by one, whatever
  // the UTC date is. A days list holding the +12 weekday therefore holds the -12 one never.
  await settled('Etc/GMT-12', async ({ dow }) => {
    const west = await localNow('Etc/GMT+12');
    assert.notEqual(west.dow, dow, 'premise: the two zones are on different weekdays');
    await reset();
    const east = await campaign('east', ['--send-tz', 'Etc/GMT-12', '--send-days', dayName(dow)]);
    const wst = await campaign('west', ['--send-tz', 'Etc/GMT+12', '--send-days', dayName(dow)]);
    const a = await approvedDraft('east weekday', east);
    await approvedDraft('west weekday differs', wst);
    assert.deepEqual(await handedOut(), [a]);
  });
});

test('no send_tz is no window: hours and days stored without a zone, a zone alone, and a campaign-less draft are all handed out', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h, dow }) => {
    await reset();
    const noWindow = await campaign('no window');
    const orphaned = await campaign('hours without a zone');
    // `soc campaign` refuses hours without a zone, so this row can only be written by hand: the
    // zone is what makes a window, and the other three columns alone must not close the hand-out.
    await sql(`update campaigns set send_from_hour = $2, send_until_hour = $3, send_days = $4 where id = $1`,
      [orphaned, (h + 1) % 24 === 0 ? 0 : h + 1, 24, otherDays(dow)]);
    const zoneOnly = await campaign('zone only', ['--send-tz', tz]);
    const a = await approvedDraft('campaign with no window', noWindow);
    const b = await approvedDraft('hours with no zone', orphaned);
    const c = await approvedDraft('zone with no hour or day rule', zoneOnly);
    const d = await approvedDraft('no campaign at all');
    assert.deepEqual(await handedOut(), [a, b, c, d]);
  });
});

test('the window composes with the lifecycle, the cap and the add-on gate and releases nothing they withheld', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h }) => {
    await reset();
    const open = [ '--send-tz', tz, '--send-hours', `${h}-${h + 1}` ];
    const paused = await campaign('open but paused', open, ['--status', 'paused']);
    const capped = await campaign('open, cap 1', open, ['--daily-cap', '1']);
    const free = await campaign('open and free', open);
    await approvedDraft('paused campaign', paused);
    const c1 = await approvedDraft('oldest under the cap', capped);
    await approvedDraft('over the cap', capped);
    const f = await approvedDraft('open and free', free);
    assert.deepEqual(await handedOut(), [c1, f],
      'an open window releases neither a paused campaign nor what the cap trimmed');

    await socOk(['addon', '--name', 'window-runner', '--note', 'registered for the composition pin only']);
    assert.deepEqual(await handedOut(['approved', '--addon', 'window-runner']), [c1, f],
      'an unpaused add-on is handed the same rows through --addon');
    await socOk(['addon', '--name', 'window-runner', '--enabled', 'false', '--reason', 'paused for the pin']);
    const refused = await soc(['approved', '--addon', 'window-runner']);
    assert.notEqual(refused.code, 0, 'a paused add-on is still refused whole while every window is open');
    assert.equal(refused.stdout.trim(), '', 'and is handed nothing');
  });
});

test('the reports are never gated by the window: a send is recordable while its campaign is outside it', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h }) => {
    await reset();
    const id = await campaign('shut', ['--send-tz', tz, '--send-hours', `${h + 1}-24`]);
    const draft = await approvedDraft('went out just before the window shut', id);
    assert.deepEqual(await handedOut(), [], 'premise: outside the window the draft is withheld');
    const r = await socOk(['sent', String(draft), '--url', `https://example.test/send-window/${draft}`]);
    assert.equal(JSON.parse(r.stdout).status, 'sent', 'the report is accepted outside the window');
  });
});

test('soc pace --campaign reports send_window_open: true inside, false outside, null with no send_tz', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const tz = await midDayZone();
  await settled(tz, async ({ h, dow }) => {
    await reset();
    const open = await campaign('open', ['--send-tz', tz, '--send-hours', `${h}-${h + 1}`]);
    const hoursShut = await campaign('hours shut', ['--send-tz', tz, '--send-hours', `${h + 1}-24`]);
    const daysShut = await campaign('days shut', ['--send-tz', tz, '--send-days', otherDays(dow).join(',')]);
    const none = await campaign('none');
    const keys = ['sent_24h', 'last_sent_at', 'mins_since_last', 'effective_cap', 'send_window_open'];
    assert.deepEqual(Object.keys(await paceOf(open)), keys, 'send_window_open is the fifth, trailing key');
    assert.strictEqual((await paceOf(open)).send_window_open, true);
    assert.strictEqual((await paceOf(hoursShut)).send_window_open, false);
    assert.strictEqual((await paceOf(daysShut)).send_window_open, false);
    assert.strictEqual((await paceOf(none)).send_window_open, null, 'no rule is null, not a guessed true');
  });
});
