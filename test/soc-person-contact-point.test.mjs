// Pins the network contact point `soc person` files in the same statement (roadmap scout-95, people
// without a channel, slice 2): bin/soc.mjs commands.person wraps its people upsert in a data-modifying
// CTE that also inserts the person's contact point on `--network` (the rule of the schema.sql backfill).
//
// What it is for. The backfill only covers people that exist at `soc migrate` time and there is no
// trigger on people (it would collide with a restore's explicit contact_points ids), so a person filed
// later had no contact point until the next migrate. The CTE depends on behaviour no reader of the SQL
// can be sure of without a database: `ON CONFLICT DO UPDATE ... RETURNING` returns the updated row, so
// the existing-person path reaches the NOT EXISTS guard, and a unique-index collision on another
// person's address is skipped rather than aborting the person write.
//
// Properties pinned, on rows and never on stdout prose:
//   * a new person gets exactly one contact point: address = trimmed profile, the id for a NULL or
//     blank profile; status active, label and addon NULL (--addon is not copied), created_at = the
//     person's own;
//   * a second identical call adds no row; a person stored before the feature gets the missing one on
//     the next call;
//   * a person whose address collides with another person's contact point is stored, with none, exit 0;
//   * a contact point already filed on the network is left exactly as filed;
//   * people.network and the status behaviour are unchanged, output stays `ok`;
//   * `soc export` then bin/import.mjs restores the same contact point set.
//
// Runner — built-in node:test, a real Postgres (scratch database, TEST_DATABASE_URL), skipped
// honestly without one, like test/contact-points-backfill.test.mjs.
//
// Run: npm test   (or: node --test test/soc-person-contact-point.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const importPath = path.join(repoRoot, 'bin', 'import.mjs');

const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-cp-'));
const SCRATCH_DB = `scout_person_cp_test_${process.pid}`;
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

function runCli(script, args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl ?? 'postgres://dummy@127.0.0.1/dummy', SCOUT_DATA_DIR: seedDir },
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
const soc = args => runCli(socPath, args);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

const dropDb = name => adminClient.query(`drop database if exists ${name} with (force)`);
const dbNeeded = 'no live Postgres (set TEST_DATABASE_URL) — soc person contact point checks skipped';

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  await dropDb(SCRATCH_DB);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
});

after(async () => {
  fs.rmSync(seedDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await dropDb(SCRATCH_DB);
    await adminClient.end();
  }
});

const person = (id, network, extra = []) => soc(['person', '--id', id, '--name', id, '--network', network, ...extra]);
const cpOf = id => sql(
  `select channel, address, label, status, status_reason, addon from contact_points where person = $1 order by channel, address`, [id]);
const plain = { label: null, status: 'active', status_reason: null, addon: null };
const contactSet = () => sql(
  `select person, channel, address, label, status, status_reason, addon, created_at from contact_points order by person, channel, address`);

test('a new person gets one contact point on their network: trimmed profile, else the id; created_at is the person\'s own',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);

    let r = await person('li-ann', 'linkedin', ['--profile', '  https://linkedin.com/in/ann  ']);
    assert.equal(r.code, 0, r.output);
    assert.equal(r.stdout.trim(), 'ok');
    assert.deepEqual(await cpOf('li-ann'), [{ channel: 'linkedin', address: 'https://linkedin.com/in/ann', ...plain }]);

    r = await person('x-noprof', 'x');
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(await cpOf('x-noprof'), [{ channel: 'x', address: 'x-noprof', ...plain }], 'no profile -> the id');

    r = await person('rd-blank', 'reddit', ['--profile', '   ']);
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(await cpOf('rd-blank'), [{ channel: 'reddit', address: 'rd-blank', ...plain }], 'blank profile -> the id');

    assert.deepEqual(
      await sql(`select cp.created_at = p.created_at as same, p.network from contact_points cp join people p on p.id = cp.person where cp.person = 'li-ann'`),
      [{ same: true, network: 'linkedin' }]);
  });

test('--addon is not copied to the contact point (addon stays NULL) while the person is attributed',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    assert.equal((await soc(['addon', '--name', 'importer-a'])).code, 0);
    const r = await person('x-attr', 'x', ['--profile', 'https://x.com/attr', '--addon', 'importer-a']);
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(await sql(`select addon from people where id = 'x-attr'`), [{ addon: 'importer-a' }]);
    assert.deepEqual(await cpOf('x-attr'), [{ channel: 'x', address: 'https://x.com/attr', ...plain }]);
  });

test('a second identical call adds no row; a person stored without one gets it on the next call',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await sql('select * from contact_points order by id');
    const r = await person('li-ann', 'linkedin', ['--profile', '  https://linkedin.com/in/ann  ']);
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(await sql('select * from contact_points order by id'), before, 'nothing added, changed or removed');

    // A person that predates the feature: stored with no contact point.
    await sql(`insert into people (id, name, network, profile) values ('x-old', 'x-old', 'x', 'https://x.com/old')`);
    assert.deepEqual(await cpOf('x-old'), []);
    const again = await person('x-old', 'x');
    assert.equal(again.code, 0, again.output);
    assert.equal(again.stdout.trim(), 'ok');
    assert.deepEqual(await cpOf('x-old'), [{ channel: 'x', address: 'https://x.com/old', ...plain }],
      'the existing-person (ON CONFLICT DO UPDATE) path reaches the guard, and the address is the STORED profile (the call carried none)');
    const third = await person('x-old', 'x');
    assert.equal(third.code, 0, third.output);
    assert.equal((await cpOf('x-old')).length, 1);
  });

test('a person whose address collides with another person\'s contact point is stored with none, exit 0',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    assert.equal((await person('rd-dup1', 'reddit', ['--profile', 'https://reddit.com/u/shared'])).code, 0);
    const r = await person('rd-dup2', 'reddit', ['--profile', 'https://reddit.com/u/SHARED']);
    assert.equal(r.code, 0, `the collision must not fail the command:\n${r.output}`);
    assert.equal(r.stdout.trim(), 'ok');
    assert.deepEqual(await sql(`select id, network from people where id = 'rd-dup2'`), [{ id: 'rd-dup2', network: 'reddit' }],
      'the person is still stored');
    assert.equal((await cpOf('rd-dup1')).length, 1);
    assert.deepEqual(await cpOf('rd-dup2'), []);
  });

test('a contact point already filed on the network is left exactly as filed',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // Person exists (stored directly), the operator files a contact point by hand, then soc person runs.
    await sql(`insert into people (id, name, network, profile) values ('li-filed', 'li-filed', 'linkedin', 'https://linkedin.com/in/filed')`);
    assert.equal((await soc(['contact', '--person', 'li-filed', '--channel', 'linkedin', '--address', 'filed-by-hand',
      '--label', 'mine', '--status', 'bounced'])).code, 0);
    const r = await person('li-filed', 'linkedin', ['--profile', 'https://linkedin.com/in/filed']);
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(await cpOf('li-filed'),
      [{ channel: 'linkedin', address: 'filed-by-hand', label: 'mine', status: 'bounced', status_reason: null, addon: null }]);
  });

test('people.network and the status behaviour are unchanged',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    assert.equal((await person('st-1', 'x', ['--status', 'contacted'])).code, 0);
    assert.deepEqual(await sql(`select network, status from people where id = 'st-1'`), [{ network: 'x', status: 'contacted' }]);
    assert.equal((await person('st-1', 'x')).code, 0);
    assert.deepEqual(await sql(`select network, status from people where id = 'st-1'`), [{ network: 'x', status: 'watching' }],
      'a bare soc person still resets the status to watching');
    assert.equal((await cpOf('st-1')).length, 1);
  });

test('export -> truncate -> import restores the same contact point set', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await contactSet();
  assert.ok(before.length > 0);
  const exported = await soc(['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  await sql('truncate people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
  assert.deepEqual(await sql('select count(*)::int as n from contact_points'), [{ n: 0 }]);
  const imported = await runCli(importPath, ['--dir', seedDir]);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  assert.deepEqual(await contactSet(), before);
});
