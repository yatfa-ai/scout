// Pins `soc due-back [--from YYYY-MM-DD] [--until YYYY-MM-DD] [--network <n>] [--limit <n>]`
// (bin/soc.mjs#commands['due-back']): the read-only list of deferred leads by return date.
//
//   - keys in pinned order; NULL-date deferred, talking and dead leads absent
//   - --from / --until inclusive on both edges (an exclusive `<` mutant fails), default is
//     deferred_until <= current_date, one-sided windows are open on the other side
//   - deferred_until is a plain YYYY-MM-DD string, days_until_due negative when overdue
//   - order (deferred_until, id) and --limit; exit-2 refusals; nothing written
//   - suppressed:true for a bounced contact point, the lead still listed
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_due_back_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres',
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;

function connectOnce(connectionString) {
  const c = new pg.Client({ connectionString });
  return c.connect().then(() => c).catch(e => { c.end().catch(() => {}); throw e; });
}

async function probeDsn() {
  for (const dsn of CANDIDATE_DSN) {
    try { const c = await connectOnce(dsn); await c.end(); return dsn; } catch { /* next */ }
  }
  return null;
}

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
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
  try { await c.connect(); return (await c.query(text, params)).rows; } finally { await c.end(); }
};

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — due-back checks skipped';

async function reset() {
  for (const t of ['contact_points', 'interactions', 'ledger', 'drafts', 'leads', 'people']) await sql(`delete from ${t}`);
}

const KEYS = ['id', 'person', 'name', 'network', 'channels', 'stage_at', 'deferred_until', 'days_until_due',
  'pain', 'next_step', 'suppressed'];

// A lead in `stage`; `offset` is days from the database's current_date (null = no date). The date is
// computed by the database, so the test never touches the node clock.
async function lead(personId, stage, offset = null, extra = {}) {
  await sql(`insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`,
    [personId, `Name of ${personId}`]);
  return (await sql(
    `insert into leads (person, stage, deferred_until, pain, next_step)
     values ($1, $2, case when $3::int is null then null else current_date + $3::int end, $4, $5) returning id`,
    [personId, stage, offset, extra.pain ?? null, extra.next ?? null]))[0].id;
}

const day = async offset => (await sql(`select to_char(current_date + $1::int, 'YYYY-MM-DD') as d`, [offset]))[0].d;

async function ok(args) {
  const r = await soc(['due-back', ...args]);
  assert.equal(r.code, 0, `due-back must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '');
  return JSON.parse(r.stdout);
}
const people = rows => rows.map(r => r.person);

async function refused(args) {
  const r = await soc(['due-back', ...args]);
  assert.equal(r.code, 2, `due-back ${args.join(' ')} must exit 2, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '');
  assert.equal(r.stderr.trim().split('\n').length, 1);
}

test('due-back: pinned keys, deferred_until is a plain YYYY-MM-DD string, overdue is negative, id is a string', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const id = await lead('ann', 'deferred', -3, { pain: 'no budget', next: 'ask in March' });
  const rows = await ok([]);
  assert.equal(rows.length, 1);
  assert.deepEqual(Object.keys(rows[0]), KEYS);
  const r = rows[0];
  assert.equal(r.id, String(id));
  assert.equal(typeof r.id, 'string');
  assert.equal(r.person, 'ann');
  assert.equal(r.name, 'Name of ann');
  assert.equal(r.network, 'linkedin');
  assert.equal(r.deferred_until, await day(-3));
  assert.match(r.deferred_until, /^\d{4}-\d{2}-\d{2}$/);
  assert.equal(r.days_until_due, -3);
  assert.equal(typeof r.days_until_due, 'number');
  assert.equal(r.pain, 'no budget');
  assert.equal(r.next_step, 'ask in March');
  assert.equal(r.suppressed, false);
  assert.ok(!Number.isNaN(Date.parse(r.stage_at)));
});

test('due-back: a NULL-date deferred lead and non-deferred leads are never listed', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('dated', 'deferred', 0);
  await lead('nodate', 'deferred', null);
  await lead('talk', 'talking');
  await lead('gone', 'dead');
  assert.deepEqual(people(await ok([])), ['dated']);
  assert.deepEqual(people(await ok(['--from', '2000-01-01', '--until', '2999-01-01'])), ['dated']);
});

test('due-back: the default window is deferred_until <= current_date (today and overdue, not tomorrow)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('late', 'deferred', -10);
  await lead('today', 'deferred', 0);
  await lead('tomorrow', 'deferred', 1);
  assert.deepEqual(people(await ok([])), ['late', 'today']);
});

test('due-back: --from and --until are inclusive on both edges', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const [p, o] of [['d1', 1], ['d2', 2], ['d3', 3], ['d4', 4], ['d5', 5]]) await lead(p, 'deferred', o);
  const from = await day(2);
  const until = await day(4);
  assert.deepEqual(people(await ok(['--from', from, '--until', until])), ['d2', 'd3', 'd4']);
  // a single-day window is its own both edges
  assert.deepEqual(people(await ok(['--from', from, '--until', from])), ['d2']);
  assert.deepEqual(people(await ok(['--until', until])), ['d1', 'd2', 'd3', 'd4']);
});

test('due-back: one-sided windows are open on the absent side (--from alone has no upper bound)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('past', 'deferred', -5);
  await lead('soon', 'deferred', 2);
  await lead('far', 'deferred', 400);
  assert.deepEqual(people(await ok(['--from', await day(0)])), ['soon', 'far']);
  assert.deepEqual(people(await ok(['--until', await day(2)])), ['past', 'soon']);
});

test('due-back: order is deferred_until then id, and --limit trims after the order', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('c', 'deferred', -1);
  await lead('a', 'deferred', -9);
  await lead('b1', 'deferred', -5);
  await lead('b2', 'deferred', -5);
  assert.deepEqual(people(await ok([])), ['a', 'b1', 'b2', 'c']);
  assert.deepEqual(people(await ok(['--limit', '2'])), ['a', 'b1']);
  assert.deepEqual(people(await ok(['--limit', '1'])), ['a']);
});

test('due-back: a bounced or opted-out contact point sets suppressed:true and the lead is still listed', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('bnc', 'deferred', 0);
  await lead('opt', 'deferred', 0);
  await lead('fine', 'deferred', 0);
  await sql(`insert into contact_points (person, channel, address, status) values ('bnc', 'email', 'b@example.com', 'bounced')`);
  await sql(`insert into contact_points (person, channel, address, status) values ('opt', 'email', 'o@example.com', 'opted_out')`);
  await sql(`insert into contact_points (person, channel, address, status) values ('fine', 'email', 'f@example.com', 'active')`);
  const by = Object.fromEntries((await ok([])).map(r => [r.person, r.suppressed]));
  assert.deepEqual(by, { bnc: true, opt: true, fine: false });
});

test('due-back: every refusal is exit 2 with one stderr line, and nothing is written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'deferred', 0);
  const before = await sql(`select * from leads order by id`);
  for (const args of [
    ['--from', '2027-02-30'], ['--until', '2027-02-30'], ['--from', 'soon'], ['--until', 'soon'],
    ['--from'], ['--until', '--limit', '5'], ['--from', '2027-03-02', '--until', '2027-03-01'],
    ['--limit', '0'], ['--limit', '501'], ['--limit', 'many'], ['--limit'], ['whoever'], ['--stage', 'deferred'],
  ]) await refused(args);
  assert.deepEqual(await sql(`select * from leads order by id`), before);
});

test('due-back: channels is people.network plus every contact point channel (sorted, distinct, any status); several contact points never multiply the row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('both', 'deferred', -1);
  await sql(`insert into contact_points (person, channel, address, status) values ('both', 'email', 'a@example.com', 'active')`);
  await sql(`insert into contact_points (person, channel, address, status) values ('both', 'email', 'b@example.com', 'active')`);
  await lead('bare', 'deferred', -2);
  await lead('bnc', 'deferred', -3);
  await sql(`insert into contact_points (person, channel, address, status) values ('bnc', 'email', 'c@example.com', 'bounced')`);
  const rows = await ok([]);
  assert.equal(rows.length, 3, 'one row per lead');
  const by = Object.fromEntries(rows.map(r => [r.person, r]));
  assert.deepEqual(by.both.channels, ['email', 'linkedin']);
  assert.equal(by.both.network, 'linkedin');
  assert.deepEqual(by.bare.channels, ['linkedin'], 'no contact point: just people.network');
  assert.deepEqual(by.bnc.channels, ['email', 'linkedin'], 'a bounced contact point is still a channel');
  assert.equal(by.bnc.suppressed, true);
});

test('due-back --network: a person filed on linkedin with an email contact point is listed under both channels; a linkedin-only person is absent under email', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('mixed', 'deferred', -1);
  await sql(`insert into contact_points (person, channel, address, status) values ('mixed', 'email', 'm@example.com', 'active')`);
  await lead('only', 'deferred', -2);
  assert.deepEqual(people(await ok(['--network', 'email'])), ['mixed']);
  assert.deepEqual(people(await ok(['--network', 'linkedin'])), ['only', 'mixed']);
  const [row] = await ok(['--network', 'email']);
  assert.deepEqual(Object.keys(row), KEYS, 'row shape and key order unchanged');
  assert.equal(row.network, 'linkedin', 'network still prints people.network');
  assert.deepEqual(row.channels, ['email', 'linkedin'], 'channels still lists every channel');
});

test('due-back --network: a bounced contact point still matches, and two contact points on the channel are one row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('bnc', 'deferred', -1);
  await sql(`insert into contact_points (person, channel, address, status) values ('bnc', 'email', 'b@example.com', 'bounced')`);
  await lead('dup', 'deferred', -2);
  await sql(`insert into contact_points (person, channel, address, status) values ('dup', 'email', 'd1@example.com', 'active')`);
  await sql(`insert into contact_points (person, channel, address, status) values ('dup', 'email', 'd2@example.com', 'active')`);
  const rows = await ok(['--network', 'email']);
  assert.deepEqual(people(rows), ['dup', 'bnc']);
  assert.deepEqual(rows.map(r => r.suppressed), [false, true]);
});

test('due-back --network: ANDs with --from / --until, and --limit applies after it', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const [id, off] of [['a', -3], ['b', 0], ['c', 5], ['d', 6]]) {
    await lead(id, 'deferred', off);
    if (id !== 'd') await sql(`insert into contact_points (person, channel, address, status) values ($1, 'email', $2, 'active')`, [id, `${id}@example.com`]);
  }
  assert.deepEqual(people(await ok(['--network', 'email'])), ['a', 'b'], 'default window kept');
  assert.deepEqual(people(await ok(['--network', 'email', '--from', await day(0)])), ['b', 'c'], 'd has no email contact point');
  assert.deepEqual(people(await ok(['--network', 'email', '--from', await day(-5), '--until', await day(0)])), ['a', 'b']);
  assert.deepEqual(people(await ok(['--network', 'email', '--from', await day(-5), '--limit', '1'])), ['a']);
  assert.deepEqual(people(await ok(['--from', await day(0)])), ['b', 'c', 'd'], 'without the flag nobody is dropped');
});

test('due-back --network: an unused channel is [] and a trailing --network is exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'deferred', 0);
  assert.deepEqual(await ok(['--network', 'carrier-pigeon']), []);
  await refused(['--network']);
  await refused(['--network', '--limit', '5']);
});
