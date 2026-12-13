// Pins `soc pace --campaign <id>` (bin/soc.mjs#commands.pace): the read path for a campaign's own
// figures, so an add-on handed fewer rows than it expected can tell a campaign at its cap from one
// inside its gap. `soc campaigns` prints the limits; this prints `sent_24h`, `last_sent_at` and
// `mins_since_last`, from CAMPAIGN_PACE_SQL -- the same grouped subquery the hand-out's trim in
// commands.approved is enforced against.
//
//   * figures that match the hand-out: cap 2 with 2 sent withholds the campaign's approved draft,
//     and `pace --campaign` reports sent_24h 2 -- the number the trim used.
//   * a send 25 hours old is outside sent_24h but still the last send; mins_since_last is whole minutes.
//   * another campaign's sends, and a campaign-less send, are never counted.
//   * a campaign with no send prints `sent_24h: 0` and nulls, not an empty result.
//   * every send counts whoever reported it (with or without --addon).
//   * a paused campaign is still readable.
//   * refusals: non-integer (exit 2), combined with --addon or --network (exit 2), missing value
//     (exit 2), an integer naming no campaign (exit 3); one line on stderr, nothing on stdout.
//   * the hand-out for a campaign under its cap is unchanged.
//   * `effective_cap`, the fourth key (`send_window_open`, the fifth and last, is pinned in test/soc-campaign-send-window.test.mjs), is the same expression the hand-out trims on
//     (bin/soc.mjs CAMPAIGN_EFFECTIVE_CAP_SQL): daily_cap with no ramp, null with no daily_cap, 0
//     stays 0, 30 over 5 days reads 6 / 18 / 30 with the first send 0h / 49h / 100h ago, and the
//     number it implies agrees with the rows the hand-out actually returns.
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_pace_campaign_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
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

// stdout and stderr are kept apart: which stream a message goes to is part of the contract (the
// hand-out is on stdout, a refusal on stderr), and an empty queue must not look like a refusal.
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

// Every example starts from an empty ledger so the hand-out can be compared as a WHOLE SET rather
// than by membership: "these rows and no others" is what catches a row that should have been
// withheld. interactions references drafts(id) with no ON DELETE, so it goes first.
async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from addons');
  // After drafts, because `drafts.target_person` references people(id). Nothing in this suite
  // writes questions or leads, the two other tables that reference people.
  await sql('delete from people');
}

// A campaign with its two limits, which have no `soc` setter by decision (the Django admin is the
// campaign ops surface): the row is written the way that surface writes it.
const campaign = async (name, status = 'active', dailyCap = null, minGapMin = null) => (await sql(
  `insert into campaigns (name, purpose, status, daily_cap, min_gap_min)
   values ($1, $2, $3, $4, $5) returning id`,
  [name, 'pinning the campaign limits', status, dailyCap, minGapMin]))[0].id;

// An approved draft, optionally in a campaign: filed the way the console can and then moved with
// SQL, because approving is the web surface's job (exactly as test/soc-campaign-lifecycle.test.mjs
// seeds it). `approvedAgo` backdates `approved_at`, the column the hand-out orders by and the
// column the balance trim ranks by.
async function approvedDraft(body, campaignId = null, approvedAgo = 0) {
  const args = ['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', body, '--note', body, '--status', 'waiting'];
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const r = await socOk(args);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(
    `update drafts set status = 'approved', approved_at = now() - make_interval(mins => $2) where id = $1`,
    [id, approvedAgo]);
  return id;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — pace --campaign checks skipped';

async function sendIn(campaignId, body, minutesAgo = 0, addon = null) {
  const id = await approvedDraft(body, campaignId);
  const args = ['sent', String(id), '--url', `https://example.test/pace-campaign/${id}`];
  if (addon) args.push('--addon', addon);
  await socOk(args);
  if (minutesAgo > 0) await sql(`update drafts set sent_at = now() - make_interval(mins => $2) where id = $1`, [id, minutesAgo]);
  return id;
}

const paceOf = async id => JSON.parse((await socOk(['pace', '--campaign', String(id)])).stdout);

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

test('pace --campaign reports the same sent_24h the hand-out trimmed on: cap 2 with 2 sent withholds the approved draft and pace shows 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await campaign('At cap', 'active', 2);
  await sendIn(c, 'first send of the capped campaign');
  await sendIn(c, 'second send of the capped campaign');
  await approvedDraft('approved but over the cap', c);

  const handout = JSON.parse((await socOk(['approved'])).stdout);
  assert.deepEqual(handout, [], 'the campaign is at its cap, so the hand-out withholds its approved draft');

  const p = await paceOf(c);
  assert.deepEqual(Object.keys(p), ['sent_24h', 'last_sent_at', 'mins_since_last', 'effective_cap', 'send_window_open'], 'the three --addon keys in the same order, then effective_cap and send_window_open trailing');
  assert.equal(p.effective_cap, 2, 'no ramp: the effective cap is the daily cap');
  assert.equal(p.sent_24h, 2, 'the figure the trim used');
  assert.equal(typeof p.last_sent_at, 'string');
  assert.equal(p.mins_since_last, 0);
});

test('pace --campaign counts only the window and reads the last send from the clock: a 25-hour-old send is outside sent_24h but is the last send', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await campaign('Window');
  await sendIn(c, 'a send 25 hours old', 25 * 60);
  const old = await paceOf(c);
  assert.equal(old.sent_24h, 0);
  assert.equal(old.mins_since_last, 25 * 60);
  assert.ok(old.last_sent_at, 'the last send is reported even outside the window');

  await sendIn(c, 'a send 23 hours old', 23 * 60);
  const p = await paceOf(c);
  assert.equal(p.sent_24h, 1);
  assert.equal(p.mins_since_last, 23 * 60);
});

test('pace --campaign does not count another campaign\'s sends or a campaign-less send, and counts a send whoever reported it', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const a = await campaign('Alpha');
  const b = await campaign('Beta');
  await socOk(['addon', '--name', 'someone']);
  await sendIn(a, 'alpha sent by hand');
  await sendIn(a, 'alpha sent by an add-on', 0, 'someone');
  await sendIn(b, 'beta one');
  await sendIn(b, 'beta two');
  await sendIn(b, 'beta three');
  await sendIn(null, 'no campaign at all');

  assert.equal((await paceOf(a)).sent_24h, 2, 'both of Alpha\'s sends, whoever reported them, and nothing else');
  assert.equal((await paceOf(b)).sent_24h, 3);
});

test('pace --campaign for a campaign that never sent prints sent_24h 0 and null for the other two, and a paused campaign is readable', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const fresh = await campaign('Never sent');
  const paused = await campaign('Paused', 'paused');
  const done = await campaign('Done', 'done');
  assert.deepEqual(await paceOf(fresh), { sent_24h: 0, last_sent_at: null, mins_since_last: null, effective_cap: null, send_window_open: null });
  await sendIn(paused, 'sent before the pause', 5);
  await sql(`update campaigns set status = 'paused' where id = $1`, [paused]);
  assert.equal((await paceOf(paused)).sent_24h, 1);
  assert.deepEqual(await paceOf(done), { sent_24h: 0, last_sent_at: null, mins_since_last: null, effective_cap: null, send_window_open: null });
});

test('pace --campaign refuses a non-integer, a missing value and a combination with --addon or --network at exit 2, and an unknown campaign at exit 3', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await campaign('Refusals');
  await socOk(['addon', '--name', 'someone']);
  await refused(['pace', '--campaign', 'Refusals'], 2);
  await refused(['pace', '--campaign', '1.5'], 2);
  await refused(['pace', '--campaign', '-1'], 2);
  await refused(['pace', '--campaign'], 2);
  await refused(['pace', '--campaign', String(c), '--addon', 'someone'], 2);
  await refused(['pace', '--campaign', String(c), '--network', 'linkedin'], 2);
  await refused(['pace', '--campaign', String(Number(c) + 1000)], 3);
  await refused(['pace', '--campaign', '99999999999999999999999'], 3);
});

test('the hand-out for a campaign under its cap is unchanged by pace --campaign sharing its subquery: 1 sent against a cap of 3 hands out the two oldest approved drafts', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await campaign('Under cap', 'active', 3);
  await sendIn(c, 'the one send');
  const d1 = await approvedDraft('oldest', c);
  await sql(`update drafts set approved_at = now() - interval '3 minutes' where id = $1`, [d1]);
  const d2 = await approvedDraft('middle', c);
  await sql(`update drafts set approved_at = now() - interval '2 minutes' where id = $1`, [d2]);
  const d3 = await approvedDraft('newest', c);

  const rows = JSON.parse((await socOk(['approved'])).stdout);
  assert.deepEqual(rows.map(r => Number(r.id)), [d1, d2], 'cap 3 minus 1 sent leaves a balance of 2, oldest first');
  assert.ok(!rows.some(r => Number(r.id) === d3));
  assert.ok(!('sent_24h' in rows[0]) && !('last_sent_at' in rows[0]), 'no figure leaks into the hand-out row');
});

const withRamp = (id, rampDays) => sql('update campaigns set ramp_days = $2 where id = $1', [id, rampDays]);

test('pace --campaign effective_cap with no ramp equals daily_cap, with no daily_cap is null (key present), and a daily_cap of 0 stays 0', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const capped = await campaign('Capped', 'active', 30);
  const uncapped = await campaign('Uncapped');
  const zero = await campaign('Zero', 'active', 0);
  assert.strictEqual((await paceOf(capped)).effective_cap, 30, 'an integer, not the string a bigint would be');
  const u = await paceOf(uncapped);
  assert.ok('effective_cap' in u, 'the key is present even when there is no cap');
  assert.strictEqual(u.effective_cap, null);
  assert.strictEqual((await paceOf(zero)).effective_cap, 0);
  // a ramp changes none of the two edge cases: NULL stays NULL and 0 stays 0 through the arithmetic
  const rampedUncapped = await campaign('Ramped uncapped');
  await withRamp(rampedUncapped, 5);
  const rampedZero = await campaign('Ramped zero', 'active', 0);
  await withRamp(rampedZero, 5);
  assert.strictEqual((await paceOf(rampedUncapped)).effective_cap, null);
  assert.strictEqual((await paceOf(rampedZero)).effective_cap, 0);
});

test('pace --campaign effective_cap on a 30-over-5-days ramp reads 6, 18 and 30 with the first send 0h, 49h and 100h ago, and 6 for a campaign that never sent', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const never = await campaign('Ramp never sent', 'active', 30);
  await withRamp(never, 5);
  assert.strictEqual((await paceOf(never)).effective_cap, 6, 'a never-sent campaign is on ramp day 1, as in the hand-out');

  const expected = [[0, 6], [49 * 60, 18], [100 * 60, 30]];
  for (const [minutesAgo, cap] of expected) {
    const c = await campaign(`Ramp first send ${minutesAgo}`, 'active', 30);
    await withRamp(c, 5);
    await sendIn(c, `first send ${minutesAgo} minutes ago`, minutesAgo);
    const p = await paceOf(c);
    assert.strictEqual(p.effective_cap, cap, `first send ${minutesAgo / 60}h ago`);
    assert.deepEqual(Object.keys(p), ['sent_24h', 'last_sent_at', 'mins_since_last', 'effective_cap', 'send_window_open']);
  }
});

test('pace --campaign agrees with the hand-out on a ramp: 6 sends and 3 approved drafts hand out nothing at cap 6, and once the clock is past day 2 (cap 12) the rows handed out are effective_cap - sent_24h', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await campaign('Agreement', 'active', 30);
  await withRamp(c, 5);
  const sends = [];
  for (let i = 0; i < 6; i++) sends.push(await sendIn(c, `ramped send ${i}`));
  const a1 = await approvedDraft('approved one', c, 3);
  const a2 = await approvedDraft('approved two', c, 2);
  const a3 = await approvedDraft('approved three', c, 1);

  assert.deepEqual(JSON.parse((await socOk(['approved'])).stdout), [], 'day 1: the ramped cap is 6 and 6 were sent');
  const at = await paceOf(c);
  assert.equal(at.effective_cap, 6);
  assert.ok(at.sent_24h >= at.effective_cap, 'pace says the campaign is at its cap');

  // Move the clock past day 2: three sends become 25h old (outside the 24h window, and the campaign's
  // first send is now on ramp day 2, cap 12), three stay inside it. The balance is 12 - 3 = 9.
  await sql(`update drafts set sent_at = now() - interval '25 hours' where id = any($1)`, [sends.slice(0, 3)]);
  await sql(`update drafts set sent_at = now() - interval '2 hours' where id = any($1)`, [sends.slice(3)]);
  const later = await paceOf(c);
  assert.equal(later.effective_cap, 12, 'day 2 of the ramp: ceil(30 * 2 / 5)');
  assert.equal(later.sent_24h, 3);
  const handed = JSON.parse((await socOk(['approved'])).stdout);
  assert.deepEqual(handed.map(r => Number(r.id)), [a1, a2, a3], 'all three approved drafts fit in a balance of 9');
  assert.equal(handed.length, Math.min(3, later.effective_cap - later.sent_24h));

  // Fill the balance exactly: 12 - 3 = 9 approved drafts handed out of 11 approved.
  const more = [];
  for (let i = 0; i < 8; i++) more.push(await approvedDraft(`extra ${i}`, c, 0));
  const full = JSON.parse((await socOk(['approved'])).stdout);
  assert.equal(full.length, later.effective_cap - later.sent_24h, 'the number handed out is effective_cap - sent_24h');
  assert.equal(full.length, 9);
});
