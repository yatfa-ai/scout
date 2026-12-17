// Pins add-on attribution on contact points (scout-278): `contact_points.addon` in schema.sql,
// `soc contact --addon` and the trailing `addon` key of `soc contacts` in bin/soc.mjs, and the
// `addon` column in both arms of the contact_points leg of bin/import.mjs.
//
// What it is for. An importer could not be named on a contact point: `soc contact --addon x` exited 0
// and stored the name nowhere. This slice stores it (a registered name only), shows it as the last key
// of every `soc contacts` row, and keeps it through `soc export` / bin/import.mjs (the restore arm
// with an id and the id-less operator arm). `contact` is not one of the eight contract commands, so
// `soc contract` is unchanged. The shape is test/soc-person-addon.test.mjs (scout-272).
//
// Two groups:
//   1. no database: help lines, usage refusals, `soc contract`.
//   2. a real Postgres (scratch databases, dropped again); skipped honestly without one.
//      DSN search order: TEST_DATABASE_URL (a TCP URL), then the usual local ones.
//
// Mutation checks (recorded on the ticket): binding null in the import contact leg fails the round
// trip; removing the registry check in commands.contact fails the exit-3 tests; replacing
// coalesce($5::text, addon) with the new value only fails the bare-re-run test.
//
// Run: npm test   (or: node --test test/soc-contact-addon.test.mjs)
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
const BASE = ['contact', '--person', 'ann', '--channel', 'email', '--address', 'a@example.com'];

test('help names --addon on the contact line and the addon key on the contacts line', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  assert.ok(lines.find(l => l.startsWith('contact ')).includes('--addon'), 'the contact line should name --addon');
  assert.match(lines.find(l => l.startsWith('contacts ')), /status_reason, created_at, addon \(/, 'the contacts line should name the trailing addon key');
});

test('a trailing --addon with no value is a usage refusal (exit 2) on soc contact, before any database', () => {
  const r = socDummy(...BASE, '--addon');
  assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout.toString(), '');
  assert.match(r.stderr.toString(), /--addon/);
});

test('help names --addon on the contacts line', () => {
  const line = socDummy().stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('contacts '));
  assert.match(line, /\[--address <a>\] \[--addon <name>\] \[--limit <n>\]/);
  assert.ok(!line.includes('no --addon filter'), 'the "no --addon filter" sentence is gone');
});

test('a trailing --addon with no value is a usage refusal (exit 2) on soc contacts, before any database', () => {
  const r = socDummy('contacts', '--addon');
  assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout.toString(), '');
  assert.match(r.stderr.toString(), /--addon/);
});

test('soc contract still lists exactly the eight commands and version 1', () => {
  const contract = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.deepEqual(Object.keys(contract.commands).sort(), ['addon', 'addons', 'approved', 'failed', 'inbound', 'pace', 'sent', 'show']);
  assert.ok(!('contact' in contract.commands) && !('contacts' in contract.commands));
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_contact_addon_test_${process.pid}`;
const RESTORE_DB = `scout_contact_addon_restore_test_${process.pid}`;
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
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-addon-export-'));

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
const addonOf = async address => (await sql('select addon from contact_points where lower(address) = lower($1)', [address]))[0]?.addon;
const count = async address => (await sql('select count(*)::int as n from contact_points where lower(address) = lower($1)', [address]))[0].n;
const contact = (address, ...extra) => soc(['contact', '--person', 'ann', '--channel', 'email', '--address', address, ...extra]);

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
  // `phone` and `sms` are not seed channels; a contact point on either needs its `channels` row first (contact_points_channel_fkey).
  await sql(`insert into channels (name, label) values ('phone', 'Phone'), ('sms', 'SMS') on conflict (name) do nothing`);
  assert.equal((await soc(['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'])).code, 0);
  assert.equal((await soc(['person', '--id', 'bob', '--name', 'Bob', '--network', 'linkedin'])).code, 0);
  for (const name of ['importer-a', 'importer-b']) {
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
  const r = await contact('trail@example.com', '--addon');
  assert.equal(r.code, 2, r.output);
  assert.equal(await count('trail@example.com'), 0);
});

test('a new contact point named by an add-on stores the name and still prints {id, inserted}', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await contact('new1@example.com', '--addon', 'importer-a');
  assert.equal(r.code, 0, r.output);
  const out = JSON.parse(r.stdout);
  assert.deepEqual(Object.keys(out), ['id', 'inserted']);
  assert.equal(out.inserted, true);
  assert.equal(await addonOf('new1@example.com'), 'importer-a');
  assert.equal((await contact('bare1@example.com')).code, 0);
  assert.equal(await addonOf('bare1@example.com'), null, 'no --addon stays NULL');
});

test('an unregistered add-on is exit 3 naming how to register it, and no row is written', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await contact('ghosted@example.com', '--addon', 'ghost');
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /add-on "ghost" is not registered: run soc addon --name "ghost" first/);
  assert.equal(await count('ghosted@example.com'), 0);
});

test('an unregistered add-on on an existing address changes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await contact('exist1@example.com', '--addon', 'importer-a', '--label', 'work')).code, 0);
  const r = await contact('exist1@example.com', '--addon', 'ghost', '--label', 'home');
  assert.equal(r.code, 3, r.output);
  const row = (await sql(`select addon, label from contact_points where address = 'exist1@example.com'`))[0];
  assert.deepEqual(row, { addon: 'importer-a', label: 'work' });
});

test('a paused add-on is still accepted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const pause = await soc(['addon', '--name', 'paused-one', '--enabled', 'false', '--reason', 'stopped']);
  assert.equal(pause.code, 0, pause.output);
  const r = await contact('paused1@example.com', '--addon', 'paused-one');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('paused1@example.com'), 'paused-one');
});

test('a re-run naming another registered add-on re-attributes the contact point', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await contact('reattr1@example.com', '--addon', 'importer-a')).code, 0);
  const r = await contact('reattr1@example.com', '--addon', 'importer-b');
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).inserted, false);
  assert.equal(await addonOf('reattr1@example.com'), 'importer-b');
});

test('a bare re-run (no --addon) keeps the stored name', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await contact('keep1@example.com', '--addon', 'importer-a')).code, 0);
  const r = await contact('keep1@example.com', '--label', 'refreshed');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('keep1@example.com'), 'importer-a');
});

test('every soc contacts row ends with addon: the registered name, null when unattributed', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['contacts', '--limit', '1000']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  for (const x of rows) assert.equal(Object.keys(x).at(-1), 'addon', 'the LAST key');
  const by = Object.fromEntries(rows.map(x => [x.address, x.addon]));
  assert.equal(by['new1@example.com'], 'importer-a');
  assert.equal(by['bare1@example.com'], null);
  assert.equal(by['reattr1@example.com'], 'importer-b');
  assert.equal(by['keep1@example.com'], 'importer-a');
});

test('soc contacts --addon keeps only that add-on\'s contact points; unattributed rows never match', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['contacts', '--addon', 'importer-a', '--limit', '1000']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  const addrs = rows.map(x => x.address);
  assert.ok(addrs.includes('new1@example.com') && addrs.includes('keep1@example.com'));
  assert.ok(!addrs.includes('bare1@example.com') && !addrs.includes('reattr1@example.com'));
  for (const x of rows) assert.equal(x.addon, 'importer-a');
  assert.equal(Object.keys(rows[0]).at(-1), 'addon');
});

test('soc contacts --addon with an unregistered name is exit 3 naming how to register it, stdout empty', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['contacts', '--addon', 'ghost']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /add-on "ghost" is not registered: run soc addon --name "ghost" first/);
});

test('soc contacts --addon ANDs with --channel/--person and applies --limit after the filter', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['contact', '--person', 'bob', '--channel', 'sms', '--address', '+100', '--addon', 'importer-b'])).code, 0);
  assert.equal((await contact('and-email@example.com', '--addon', 'importer-b')).code, 0);
  const ch = JSON.parse((await soc(['contacts', '--addon', 'importer-b', '--channel', 'sms'])).stdout);
  assert.deepEqual(ch.map(x => x.address), ['+100']);
  const pe = JSON.parse((await soc(['contacts', '--addon', 'importer-b', '--person', 'bob', '--channel', 'email'])).stdout);
  assert.deepEqual(pe, []);
  const one = JSON.parse((await soc(['contacts', '--addon', 'importer-b', '--limit', '1'])).stdout);
  assert.equal(one.length, 1);
  assert.equal(one[0].addon, 'importer-b');
});

test('soc contacts --addon filters normally for a paused add-on', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const rows = JSON.parse((await soc(['contacts', '--addon', 'paused-one'])).stdout);
  assert.deepEqual(rows.map(x => x.address), ['paused1@example.com']);
});

test('export then import into a fresh database keeps contact_points.addon (restore arm, ids kept)', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql('select id::int, addon from contact_points order by id');
  assert.ok(source.some(r => r.addon !== null) && source.some(r => r.addon === null), 'fixture: attributed and bare contact points');
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await sql('select id::int, addon from contact_points order by id', [], restoreUrl), source);
});

test('an id-less operator record keeps its add-on through import', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-addon-import-'));
  try {
    fs.writeFileSync(path.join(dir, 'contact_points.jsonl'),
      JSON.stringify({ person: 'bob', channel: 'email', address: 'op1@example.com', addon: 'importer-b' }) + '\n' +
      JSON.stringify({ person: 'bob', channel: 'email', address: 'op2@example.com' }) + '\n');
    const r = await run(importPath, ['--dir', dir], restoreUrl);
    assert.equal(r.code, 0, r.output);
    const rows = await sql(`select address, addon from contact_points where address like 'op%@example.com' order by address`, [], restoreUrl);
    assert.deepEqual(rows, [{ address: 'op1@example.com', addon: 'importer-b' }, { address: 'op2@example.com', addon: null }]);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('an id-less record naming an unregistered add-on rolls the import back naming the contact_points.jsonl line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-addon-import-'));
  try {
    fs.writeFileSync(path.join(dir, 'contact_points.jsonl'),
      JSON.stringify({ person: 'bob', channel: 'email', address: 'zed@example.com' }) + '\n' +
      JSON.stringify({ person: 'bob', channel: 'email', address: 'zoe@example.com', addon: 'nobody' }) + '\n');
    const before = (await sql('select count(*)::int as n from contact_points', [], restoreUrl))[0].n;
    const r = await run(importPath, ['--dir', dir], restoreUrl);
    assert.notEqual(r.code, 0, r.output);
    assert.match(r.output, /contact_points\.jsonl line 2/);
    assert.match(r.output, /add-on "nobody"/);
    assert.equal((await sql('select count(*)::int as n from contact_points', [], restoreUrl))[0].n, before, 'the whole import rolled back');
    assert.equal((await sql(`select count(*)::int as n from contact_points where address = 'zed@example.com'`, [], restoreUrl))[0].n, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('a restore record (with an id) naming an unregistered add-on is refused by the foreign key and rolls back', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-addon-import-'));
  try {
    fs.writeFileSync(path.join(dir, 'contact_points.jsonl'),
      JSON.stringify({ id: 9001, person: 'bob', channel: 'email', address: 'fk1@example.com' }) + '\n' +
      JSON.stringify({ id: 9002, person: 'bob', channel: 'email', address: 'fk2@example.com', addon: 'nobody' }) + '\n');
    const r = await run(importPath, ['--dir', dir], restoreUrl);
    assert.notEqual(r.code, 0, r.output);
    assert.equal((await sql(`select count(*)::int as n from contact_points where id in (9001, 9002)`, [], restoreUrl))[0].n, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
