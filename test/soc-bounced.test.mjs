// Pins `soc bounced --file <path|-> [--channel <c>] [--reason <text>]` in bin/soc.mjs: the way back
// from `scout_mail sync --suppress-out`, turning the addresses in that file into `bounced` contact points.
//
// Two groups, the convention of test/soc-suppressed.test.mjs:
//
//   1. no database (dummy DATABASE_URL): help, the contract, and every usage refusal that precedes
//      the first query.
//   2. a real Postgres (a scratch database built from schema.sql): what is updated, what is left
//      alone, what is reported, and the round trip with `soc suppressed`.
//
// Run: npm test   (or: node --test test/soc-bounced.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');
const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'soc-bounced-'));
const fileWith = (name, text) => { const p = path.join(tmp, name); fs.writeFileSync(p, text); return p; };

// --- no database -----------------------------------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (args, input) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000, input });

test('help carries the bounced line, and bounced is not in the add-on contract', () => {
  const r = socDummy([]);
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('bounced '));
  assert.ok(line, 'help should carry a bounced line');
  for (const f of ['--file', '--channel', '--reason', 'scout_mail sync --suppress-out', 'opted_out']) assert.ok(line.includes(f), `bounced line names ${f}`);
  const c = JSON.parse(socDummy(['contract']).stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('bounced' in c.commands));
  assert.equal(Object.keys(c.commands).length, 8);
});

const good = fileWith('good.txt', 'a@example.org\n');
for (const [what, args, token] of [
  ['a missing --file', ['bounced'], /--file/],
  ['a trailing --file with no value', ['bounced', '--file'], /--file/],
  ['an upper-case --channel', ['bounced', '--file', good, '--channel', 'Email'], /Email/],
  ['a --channel with a space', ['bounced', '--file', good, '--channel', 'e mail'], /e mail/],
  ['an unreadable file', ['bounced', '--file', path.join(tmp, 'nope.txt')], /nope\.txt/],
  ['an address with a space (line 3)', ['bounced', '--file', fileWith('space.txt', 'a@example.org\n# note\nb c@example.org\n')], /line 3/],
  ['an address with a control character', ['bounced', '--file', fileWith('ctl.txt', 'a@example.org\nb\u0001@example.org\n')], /line 2/],
  ['an address with a tab inside', ['bounced', '--file', fileWith('tab.txt', 'a\tb@example.org\n')], /line 1/],
]) {
  test(`${what} is a usage refusal (exit 2) before any query`, () => {
    const r = socDummy(args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('an empty or comment-only file prints zeros and exits 0 without touching the database', () => {
  for (const text of ['', '\n\n', '# nothing\n\n   \n']) {
    const r = socDummy(['bounced', '--file', fileWith('empty.txt', text)]);
    assert.equal(r.status, 0, `${r.stdout}${r.stderr}`);
    assert.deepEqual(JSON.parse(r.stdout.toString()), { channel: 'email', count: 0, updated: 0, already: 0, opted_out: 0, unknown: [] });
  }
});

test('a good call gets past validation (it only fails at the dummy database, exit 1)', () => {
  assert.equal(socDummy(['bounced', '--file', good]).status, 1);
  assert.equal(socDummy(['bounced', '--file', '-', '--channel', 'phone'], 'a@example.org\n').status, 1);
});

// --- real Postgres -----------------------------------------------------------------

const SCRATCH_DB = `scout_soc_bounced_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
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
    try {
      const c = await connectOnce(dsn);
      await c.end();
      return dsn;
    } catch { /* try the next one */ }
  }
  return null;
}

function run(args) {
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
const soc = run;

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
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
  // `phone` and `sms` are not seed channels; a contact point on either needs its `channels` row first (contact_points_channel_fkey).
  await sql(`insert into channels (name, label) values ('phone', 'Phone'), ('sms', 'SMS') on conflict (name) do nothing`);
  assert.equal((await soc(['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'])).code, 0);
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const add = (channel, address, status = 'active') =>
  sql(`insert into contact_points (person, channel, address, status) values ('ann', $1, $2, $3) returning id`, [channel, address, status]);
const clear = () => sql('delete from contact_points');

const row = async address => (await sql(`select status, status_reason from contact_points where lower(address) = lower($1) and channel = 'email'`, [address]))[0];
const count = async () => Number((await sql('select count(*) as n from contact_points'))[0].n);
const DEFAULT_REASON = 'permanent bounce recorded by scout_mail sync';
const EMPTY = { updated: 0, already: 0, opted_out: 0, unknown: [] };
const bounced = async (text, extra = []) => {
  const r = await soc(['bounced', '--file', fileWith('b.txt', text), ...extra]);
  assert.equal(r.code, 0, r.output);
  return JSON.parse(r.stdout);
};

test('an active address becomes bounced with the default reason', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'gone@example.org');
  const j = await bounced('gone@example.org\n');
  assert.deepEqual(j, { channel: 'email', count: 1, ...EMPTY, updated: 1 });
  assert.deepEqual(await row('gone@example.org'), { status: 'bounced', status_reason: DEFAULT_REASON });
});

test('--reason replaces the reason, and the existing reason of an active row is replaced', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await sql(`insert into contact_points (person, channel, address, status, status_reason) values ('ann','email','old@example.org','active','old note')`);
  const j = await bounced('old@example.org\n', ['--reason', 'hard bounce 5.1.1']);
  assert.equal(j.updated, 1);
  assert.deepEqual(await row('old@example.org'), { status: 'bounced', status_reason: 'hard bounce 5.1.1' });
});

test('the match is case-insensitive on both sides', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'Mixed.Case@Example.ORG');
  const j = await bounced('MIXED.case@EXAMPLE.org\n');
  assert.equal(j.updated, 1);
  assert.deepEqual(j.unknown, []);
  assert.equal((await row('mixed.case@example.org')).status, 'bounced');
});

test('an already bounced row is untouched (its reason is kept) and counted as already', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await sql(`insert into contact_points (person, channel, address, status, status_reason) values ('ann','email','b@example.org','bounced','first reason')`);
  const j = await bounced('b@example.org\n', ['--reason', 'second']);
  assert.deepEqual(j, { channel: 'email', count: 1, ...EMPTY, already: 1 });
  assert.deepEqual(await row('b@example.org'), { status: 'bounced', status_reason: 'first reason' });
});

test('an opted_out row is never overwritten by a bounce', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await sql(`insert into contact_points (person, channel, address, status, status_reason) values ('ann','email','no@example.org','opted_out','asked to stop')`);
  const j = await bounced('no@example.org\n');
  assert.deepEqual(j, { channel: 'email', count: 1, ...EMPTY, opted_out: 1 });
  assert.deepEqual(await row('no@example.org'), { status: 'opted_out', status_reason: 'asked to stop' });
});

test('an unknown address is listed and nothing is inserted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'known@example.org');
  const j = await bounced('known@example.org\nStranger@Example.org\n');
  assert.deepEqual(j, { channel: 'email', count: 2, ...EMPTY, updated: 1, unknown: ['stranger@example.org'] });
  assert.equal(await count(), 1);
  assert.equal(await row('stranger@example.org'), undefined);
});

test('comments and blank lines are skipped, lines are stripped and duplicates counted once', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'a@example.org');
  await add('email', 'b@example.org');
  const j = await bounced('# from sync\n\n  a@example.org  \n   # indented comment\nA@example.org\r\nb@example.org\n');
  assert.deepEqual(j, { channel: 'email', count: 2, ...EMPTY, updated: 2 });
});

test('--channel selects the address space: an email row is not touched by a phone run', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'same@example.org');
  await add('phone', 'same@example.org');
  const j = await bounced('same@example.org\n', ['--channel', 'phone']);
  assert.deepEqual(j, { channel: 'phone', count: 1, ...EMPTY, updated: 1 });
  assert.equal((await row('same@example.org')).status, 'active');
});

test('the stdin form (--file -) works', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'in@example.org');
  const r = await new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, 'bounced', '--file', '-'], { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = ''; let stderr = '';
    c.stdout.on('data', d => { stdout += d; });
    c.stderr.on('data', d => { stderr += d; });
    c.on('exit', code => resolve({ code, stdout, stderr }));
    c.on('error', reject);
    c.stdin.end('in@example.org\n');
  });
  assert.equal(r.code, 0, r.stderr);
  assert.equal(JSON.parse(r.stdout).updated, 1);
  assert.equal((await row('in@example.org')).status, 'bounced');
});

test('a second run of the same file answers updated 0 and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'x@example.org');
  await add('email', 'y@example.org');
  const text = 'x@example.org\ny@example.org\nz@example.org\n';
  assert.equal((await bounced(text)).updated, 2);
  const before = await sql('select id, status, status_reason from contact_points order by id');
  const j = await bounced(text, ['--reason', 'different']);
  assert.deepEqual(j, { channel: 'email', count: 3, ...EMPTY, already: 2, unknown: ['z@example.org'] });
  assert.deepEqual(await sql('select id, status, status_reason from contact_points order by id'), before);
});

test('round trip: soc suppressed prints the address afterwards', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'Round@Trip.org');
  await add('email', 'stay@example.org');
  assert.equal((await soc(['suppressed'])).stdout, '');
  await bounced('round@trip.org\n');
  assert.equal((await soc(['suppressed'])).stdout, 'round@trip.org\n');
});
