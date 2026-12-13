// Pins add-on attribution on posts (scout-256): `posts.addon` in schema.sql, `soc post --addon`
// and `soc posts --addon` in bin/soc.mjs, and the `addon` column in the posts leg of bin/import.mjs.
//
// What it is for. An importer or enricher could not be named: `soc post --addon x` was accepted and
// the name stored nowhere. This slice stores it (a registered name only), lets `soc posts` filter on
// it, and keeps it through `soc export` / bin/import.mjs. `post` is not one of the eight contract
// commands, so `soc contract` is unchanged (contract_version stays 1).
//
// Two groups, the convention of test/soc-post.test.mjs:
//   1. no database: help line, usage refusals, `soc contract`.
//   2. a real Postgres (scratch databases, dropped again); skipped honestly without one.
//      DSN search order: TEST_DATABASE_URL, then the usual local ones.
//
// Mutation checks (recorded on the ticket): dropping `addon` from the import column list fails the
// round trip; removing the registry check in commands.post fails the exit-3 test; replacing
// coalesce(excluded.addon, posts.addon) with excluded.addon fails the bare-refresh test.
//
// Run: npm test   (or: node --test test/soc-post-addon.test.mjs)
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
const BASE = ['post', '--person', 'ann', '--url', 'https://x.example/p/1', '--kind', 'post'];

test('help names --addon on both the post and the posts line', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  assert.ok(lines.find(l => l.startsWith('post ')).includes('--addon'), 'the post line should name --addon');
  assert.ok(lines.find(l => l.startsWith('posts ')).includes('--addon'), 'the posts line should name --addon');
});

test('a trailing --addon with no value is a usage refusal (exit 2) on soc post and soc posts, before any database', () => {
  for (const args of [[...BASE, '--addon'], ['posts', '--addon']]) {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), /--addon/);
  }
});

test('soc contract still lists exactly the eight commands and version 1', () => {
  const contract = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.deepEqual(Object.keys(contract.commands).sort(), ['addon', 'addons', 'approved', 'failed', 'inbound', 'pace', 'sent', 'show']);
  assert.ok(!('post' in contract.commands) && !('posts' in contract.commands));
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_post_addon_test_${process.pid}`;
const RESTORE_DB = `scout_post_addon_restore_test_${process.pid}`;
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
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-post-addon-export-'));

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
const addonOf = async url => (await sql('select addon from posts where url = $1', [url]))[0]?.addon;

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
  const p = await soc(['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin']);
  assert.equal(p.code, 0, p.output);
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
const post = (url, ...extra) => soc(['post', '--person', 'ann', '--url', url, '--kind', 'post', ...extra]);

test('an attributed insert stores the add-on name and prints the same keys as before', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await post('https://x.example/a/1', '--addon', 'importer-a');
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(Object.keys(JSON.parse(r.stdout)), ['id', 'url', 'inserted']);
  assert.equal(await addonOf('https://x.example/a/1'), 'importer-a');
  const bare = await post('https://x.example/a/none');
  assert.equal(bare.code, 0, bare.output);
  assert.equal(await addonOf('https://x.example/a/none'), null, 'no --addon stays NULL');
});

test('an unregistered add-on is exit 3 naming how to register it, and no row is written', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await post('https://x.example/a/ghost', '--addon', 'ghost');
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /add-on "ghost" is not registered: run soc addon --name "ghost" first/);
  assert.equal((await sql(`select count(*)::int as n from posts where url = 'https://x.example/a/ghost'`))[0].n, 0);
});

test('the same url refreshed by another registered add-on is re-attributed', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const u = 'https://x.example/a/reattr';
  assert.equal((await post(u, '--addon', 'importer-a')).code, 0);
  const r = await post(u, '--addon', 'importer-b');
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).inserted, false);
  assert.equal(await addonOf(u), 'importer-b');
});

test('a bare refresh (no --addon) keeps the stored name', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const u = 'https://x.example/a/keep';
  assert.equal((await post(u, '--addon', 'importer-a')).code, 0);
  const r = await post(u, '--text', 'refreshed');
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).inserted, false);
  assert.equal(await addonOf(u), 'importer-a');
});

test('a paused add-on is still accepted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const pause = await soc(['addon', '--name', 'paused-one', '--enabled', 'false', '--reason', 'stopped']);
  assert.equal(pause.code, 0, pause.output);
  const r = await post('https://x.example/a/paused', '--addon', 'paused-one');
  assert.equal(r.code, 0, r.output);
  assert.equal(await addonOf('https://x.example/a/paused'), 'paused-one');
});

test('soc posts --addon returns only that add-on\'s rows, each ending in an addon key naming it; an unknown name is exit 3', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['posts', '--addon', 'importer-b', '--limit', '500']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  assert.deepEqual(rows.map(x => x.url), ['https://x.example/a/reattr']);
  assert.deepEqual(Object.keys(rows[0]), ['id', 'person', 'url', 'kind', 'text', 'published_at', 'reactions', 'comments', 'parent_url', 'collected_at', 'addon']);
  assert.deepEqual(rows.map(x => x.addon), ['importer-b']);
  const all = JSON.parse((await soc(['posts', '--limit', '500'])).stdout);
  assert.ok(all.length > rows.length, 'without --addon every post is listed');
  const ghost = await soc(['posts', '--addon', 'ghost']);
  assert.equal(ghost.code, 3, ghost.output);
  assert.match(ghost.stderr, /add-on "ghost" is not registered/);
});

test('soc posts and soc dossier read the addon key per row: the registered name, null when unattributed, never an empty string', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const addonByUrl = rows => Object.fromEntries(rows.map(x => [x.url, x.addon]));
  const posts = addonByUrl(JSON.parse((await soc(['posts', '--person', 'ann', '--limit', '500'])).stdout));
  const dossier = JSON.parse((await soc(['dossier', 'ann', '--posts', '100'])).stdout);
  const recent = addonByUrl(dossier.posts.recent);
  for (const view of [posts, recent]) {
    assert.equal(view['https://x.example/a/1'], 'importer-a', 'filed with --addon importer-a');
    assert.equal(view['https://x.example/a/none'], null, 'a bare post is null, not omitted');
    assert.equal(view['https://x.example/a/reattr'], 'importer-b', 're-attributed by another registered add-on');
    assert.equal(view['https://x.example/a/keep'], 'importer-a', 'a bare re-file keeps the stored name');
    assert.ok(Object.values(view).every(v => v === null || (typeof v === 'string' && v !== '')), 'never an empty string');
  }
  assert.deepEqual(Object.keys(dossier.posts.recent[0]).slice(-2), ['addon', 'touches'], 'addon sits before touches, touches stays last');
});

test('export then import into a fresh database keeps posts.addon', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql('select url, addon from posts order by id');
  assert.ok(source.some(r => r.addon !== null) && source.some(r => r.addon === null), 'fixture: attributed and bare posts');
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await sql('select url, addon from posts order by id', [], restoreUrl), source);
});

test('a post naming an add-on missing from addons.jsonl and the database rolls the import back naming the posts.jsonl line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-post-addon-import-'));
  try {
    fs.writeFileSync(path.join(dir, 'people.jsonl'), JSON.stringify({ id: 'zed', name: 'Zed', network: 'linkedin' }) + '\n');
    fs.writeFileSync(path.join(dir, 'posts.jsonl'),
      JSON.stringify({ person: 'zed', url: 'https://x.example/ok', kind: 'post' }) + '\n' +
      JSON.stringify({ person: 'zed', url: 'https://x.example/bad', kind: 'post', addon: 'nobody' }) + '\n');
    const before = (await sql('select count(*)::int as n from posts', [], restoreUrl))[0].n;
    const r = await run(importPath, ['--dir', dir], restoreUrl);
    assert.notEqual(r.code, 0, r.output);
    assert.match(r.output, /posts\.jsonl line 2/);
    assert.match(r.output, /add-on "nobody"/);
    assert.equal((await sql('select count(*)::int as n from posts', [], restoreUrl))[0].n, before, 'the whole import rolled back');
    assert.equal((await sql(`select count(*)::int as n from people where id = 'zed'`, [], restoreUrl))[0].n, 0);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
