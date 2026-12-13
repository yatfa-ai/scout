// Pins add-on attribution on people (scout-272): `people.addon` in schema.sql, `soc person --addon`
// and the trailing `addon` key of `soc people` in bin/soc.mjs, and the `addon` column in the people
// leg of bin/import.mjs.
//
// What it is for. An importer or enricher could not be named when it created or researched a person:
// `soc person --addon x` exited 0 and stored the name nowhere. This slice stores it (a registered name
// only), shows it as the last key of every `soc people` row, and keeps it through `soc export` /
// bin/import.mjs. `person` is not one of the eight contract commands, so `soc contract` is unchanged
// (contract_version stays 1). The shape is test/soc-post-addon.test.mjs (scout-256).
//
// Two groups:
//   1. no database: help lines, usage refusals, `soc contract`.
//   2. a real Postgres (scratch databases, dropped again); skipped honestly without one.
//      DSN search order: TEST_DATABASE_URL (a TCP URL), then the usual local ones.
//
// Mutation checks (recorded on the ticket): dropping `addon` from the import people leg fails the
// round trip; removing the registry check in commands.person fails the exit-3 test; replacing
// coalesce(excluded.addon, people.addon) with excluded.addon fails the bare-refresh test.
//
// Run: npm test   (or: node --test test/soc-person-addon.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const importPath = path.join(repoRoot, 'bin', 'import.mjs');

// --- no database -------------------------------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });
const BASE = ['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'];

test('help names --addon on the person line and the addon key on the people line', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  assert.ok(lines.find(l => l.startsWith('person ')).includes('--addon'), 'the person line should name --addon');
  assert.match(lines.find(l => l.startsWith('people ')), /last_published_at \([^)]*\), addon \(/, 'the people line should name the trailing addon key');
});

test('a trailing --addon with no value is a usage refusal (exit 2) on soc person, before any database', () => {
  const r = socDummy(...BASE, '--addon');
  assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout.toString(), '');
  assert.match(r.stderr.toString(), /--addon/);
});

test('help names --addon on the people line', () => {
  const line = socDummy().stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('people '));
  assert.match(line, /^people \[--network <n>\] \[--status <s>\] \[--addon <name>\]/);
});

test('a trailing --addon with no value is a usage refusal (exit 2) on soc people, before any database', () => {
  const r = socDummy('people', '--addon');
  assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout.toString(), '');
  assert.match(r.stderr.toString(), /--addon/);
});

test('soc contract still lists exactly the eight commands and version 1', () => {
  const contract = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.deepEqual(Object.keys(contract.commands).sort(), ['addon', 'addons', 'approved', 'failed', 'inbound', 'pace', 'sent', 'show']);
  assert.ok(!('person' in contract.commands) && !('people' in contract.commands));
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_person_addon_test_${process.pid}`;
const RESTORE_DB = `scout_person_addon_restore_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres',
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let restoreUrl = null;
let adminClient = null;
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-addon-export-'));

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
const dsnFor = db => { const u = new URL(adminUrl); u.pathname = `/${db}`; return u.toString(); };

function run(script, args, url = dbUrl) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: url, SCOUT_DATA_DIR: exportDir },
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
const soc = args => run(socPath, args);
const sql = async (text, params = [], url = dbUrl) => {
  const c = new pg.Client({ connectionString: url });
  try { await c.connect(); return (await c.query(text, params)).rows; } finally { await c.end(); }
};
const addonOf = async id => (await sql('select addon from people where id = $1', [id]))[0]?.addon;
const person = (id, ...extra) => soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin', ...extra]);

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  for (const db of [SCRATCH_DB, RESTORE_DB]) {
    await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.query(`create database ${db}`);
  }
  dbUrl = dsnFor(SCRATCH_DB);
  restoreUrl = dsnFor(RESTORE_DB);
  assert.equal((await soc(['migrate'])).code, 0);
  assert.equal((await run(socPath, ['migrate'], restoreUrl)).code, 0);
  for (const name of ['enricher-a', 'enricher-b']) {
    const r = await soc(['addon', '--name', name, '--note', 'test']);
    assert.equal(r.code, 0, r.output);
  }
});

after(async () => {
  fs.rmSync(exportDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    for (const db of [SCRATCH_DB, RESTORE_DB]) await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };

test('a trailing --addon writes nothing: exit 2 and no row', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await person('trail', '--addon');
  assert.equal(r.code, 2, r.output);
  assert.equal((await sql(`select count(*)::int as n from people where id = 'trail'`))[0].n, 0);
});

test('a new person named by an add-on stores the name and still prints ok', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await person('new1', '--addon', 'enricher-a');
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout.trim(), 'ok');
  assert.equal(await addonOf('new1'), 'enricher-a');
  assert.equal((await person('bare1')).code, 0);
  assert.equal(await addonOf('bare1'), null, 'no --addon stays NULL');
});

test('an unregistered add-on is exit 3 naming how to register it, and no row is written', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await person('ghosted', '--addon', 'ghost');
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /add-on "ghost" is not registered: run soc addon --name "ghost" first/);
  assert.equal((await sql(`select count(*)::int as n from people where id = 'ghosted'`))[0].n, 0);
});

test('an unregistered add-on on an existing person changes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await person('exist1', '--addon', 'enricher-a', '--role', 'CTO')).code, 0);
  const r = await person('exist1', '--addon', 'ghost', '--role', 'CEO');
  assert.equal(r.code, 3, r.output);
  const row = (await sql(`select addon, role from people where id = 'exist1'`))[0];
  assert.deepEqual(row, { addon: 'enricher-a', role: 'CTO' });
});

test('a paused add-on is still accepted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const pause = await soc(['addon', '--name', 'paused-one', '--enabled', 'false', '--reason', 'stopped']);
  assert.equal(pause.code, 0, pause.output);
  const r = await person('paused1', '--addon', 'paused-one');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('paused1'), 'paused-one');
});

test('a re-run naming another registered add-on re-attributes the person', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await person('reattr1', '--addon', 'enricher-a')).code, 0);
  const r = await person('reattr1', '--addon', 'enricher-b');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('reattr1'), 'enricher-b');
});

test('a bare re-run (no --addon) keeps the stored name', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await person('keep1', '--addon', 'enricher-a')).code, 0);
  const r = await person('keep1', '--status', 'engaged');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('keep1'), 'enricher-a');
});

test('a research-flag-only re-run naming an add-on attributes an existing, unattributed person', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await person('research1', '--status', 'engaged')).code, 0);
  assert.equal(await addonOf('research1'), null, 'fixture: unattributed');
  const r = await person('research1', '--role', 'CTO', '--addon', 'enricher-b');
  assert.equal(r.code, 0, r.output);
  const row = (await sql(`select addon, role, status from people where id = 'research1'`))[0];
  assert.deepEqual(row, { addon: 'enricher-b', role: 'CTO', status: 'engaged' }, 'status left alone by the research flag');
});

test('every soc people row ends with addon: the registered name, null when unattributed', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['people', '--limit', '500']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  for (const x of rows) assert.equal(Object.keys(x).at(-1), 'addon', 'the LAST key');
  const by = Object.fromEntries(rows.map(x => [x.id, x.addon]));
  assert.equal(by.new1, 'enricher-a');
  assert.equal(by.bare1, null);
  assert.equal(by.reattr1, 'enricher-b');
  assert.equal(by.keep1, 'enricher-a');
});

test('soc people --addon keeps only that add-on\'s people; unattributed rows never match', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['people', '--addon', 'enricher-a', '--limit', '500']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  const ids = rows.map(x => x.id);
  assert.ok(ids.includes('new1') && ids.includes('keep1'), 'enricher-a rows are returned');
  assert.ok(!ids.includes('bare1') && !ids.includes('reattr1'), 'unattributed and re-attributed rows are not');
  for (const x of rows) assert.equal(x.addon, 'enricher-a');
  assert.equal(Object.keys(rows[0]).at(-1), 'addon');
});

test('soc people --addon with an unregistered name is exit 3 naming how to register it, stdout empty', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['people', '--addon', 'ghost']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /add-on "ghost" is not registered: run soc addon --name "ghost" first/);
});

test('soc people --addon ANDs with --network/--status and applies --limit after the filter', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['person', '--id', 'and1', '--name', 'And1', '--network', 'x', '--status', 'warm', '--addon', 'enricher-b'])).code, 0);
  assert.equal((await soc(['person', '--id', 'and2', '--name', 'And2', '--network', 'linkedin', '--status', 'cold', '--addon', 'enricher-b'])).code, 0);
  const net = JSON.parse((await soc(['people', '--addon', 'enricher-b', '--network', 'x'])).stdout);
  assert.deepEqual(net.map(x => x.id), ['and1']);
  const st = JSON.parse((await soc(['people', '--addon', 'enricher-b', '--status', 'cold'])).stdout);
  assert.deepEqual(st.map(x => x.id), ['and2']);
  const none = JSON.parse((await soc(['people', '--addon', 'enricher-b', '--network', 'x', '--status', 'cold'])).stdout);
  assert.deepEqual(none, []);
  // the add-on has several people: --limit 1 still returns one of ITS people (filter before limit)
  const one = JSON.parse((await soc(['people', '--addon', 'enricher-b', '--limit', '1'])).stdout);
  assert.equal(one.length, 1);
  assert.equal(one[0].addon, 'enricher-b');
});

test('soc people --addon filters normally for a paused add-on', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['addon', '--name', 'paused-enricher', '--enabled', 'false', '--reason', 'stopped'])).code, 0);
  assert.equal((await person('pausedp1', '--addon', 'paused-enricher')).code, 0);
  const r = await soc(['people', '--addon', 'paused-enricher']);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout).map(x => x.id), ['pausedp1']);
});

test('export then import into a fresh database keeps people.addon', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql('select id, addon from people order by id');
  assert.ok(source.some(r => r.addon !== null) && source.some(r => r.addon === null), 'fixture: attributed and bare people');
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await sql('select id, addon from people order by id', [], restoreUrl), source);
});

test('a person naming an add-on missing from addons.jsonl and the database rolls the import back naming the people.jsonl line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-addon-import-'));
  try {
    fs.writeFileSync(path.join(dir, 'people.jsonl'),
      JSON.stringify({ id: 'zed', name: 'Zed', network: 'linkedin' }) + '\n' +
      JSON.stringify({ id: 'zoe', name: 'Zoe', network: 'linkedin', addon: 'nobody' }) + '\n');
    const before = (await sql('select count(*)::int as n from people', [], restoreUrl))[0].n;
    const r = await run(importPath, ['--dir', dir], restoreUrl);
    assert.notEqual(r.code, 0, r.output);
    assert.match(r.output, /people\.jsonl line 2/);
    assert.match(r.output, /add-on "nobody"/);
    assert.equal((await sql('select count(*)::int as n from people', [], restoreUrl))[0].n, before, 'the whole import rolled back');
    assert.equal((await sql(`select count(*)::int as n from people where id = 'zed'`, [], restoreUrl))[0].n, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
