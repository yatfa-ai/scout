// Pins the contact-point BACKFILL in schema.sql: `soc migrate` files one contact point per person on
// the person's own network, additively and idempotently, and leaves `people.network` alone.
//
// What it is for. Today a person is identified by `people.network` alone and no person has a
// contact point. The statement after `contact_points.addon` turns each (person, network) into a
// contact point of that channel (address = trimmed `profile`, else the person's `id`). It is the
// interaction of three things no reader of the SQL can be sure of without a database: the NOT EXISTS
// guard (a contact point an operator already filed is left as filed), the unique index on
// (channel, lower(address)) with ON CONFLICT DO NOTHING (two people on one profile must not abort
// the migrate), and re-running (every `soc migrate` re-runs the file).
//
// Properties pinned, on rows and never on stdout prose:
//   * each person ends with exactly one contact point on their network, address = trimmed profile,
//     or the id for a NULL or blank profile; status `active`, label and addon NULL, created_at the
//     person's own;
//   * two people sharing a profile (and two differing only in case) collide: the earlier one by
//     created_at wins, the other has none, and the migrate still exits 0;
//   * a person with a contact point already filed on their network under another address keeps
//     exactly that row and gains no second;
//   * a second `soc migrate` leaves the contact point set identical;
//   * `people.network` is unchanged;
//   * no new table and no new restore leg: `soc export` then bin/import.mjs restores the same set.
//
// Runner — built-in node:test, a real Postgres (scratch database, TEST_DATABASE_URL), skipped
// honestly without one, like test/channels.test.mjs.
//
// Run: npm test   (or: node --test test/)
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

const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-cp-backfill-'));
const SCRATCH_DB = `scout_cp_backfill_test_${process.pid}`;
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
const dbNeeded = 'no live Postgres (set TEST_DATABASE_URL) — contact point backfill checks skipped';

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  await dropDb(SCRATCH_DB);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();
  // The first migrate builds the schema on an empty database (so it backfills nothing): the people
  // below are then inserted as a database that predates the backfill would hold them.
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

// id, network, profile, created_at (distinct, so "the earlier one wins" is decidable)
const PEOPLE = [
  ['li-ann',   'linkedin', 'https://linkedin.com/in/ann',   '2026-01-01T00:00:00Z'],
  ['li-pad',   'linkedin', '  https://linkedin.com/in/pad  ', '2026-01-02T00:00:00Z'],
  ['x-bob',    'x',        'https://x.com/bob',             '2026-01-03T00:00:00Z'],
  ['x-noprof', 'x',        null,                            '2026-01-04T00:00:00Z'],
  ['rd-blank', 'reddit',   '  ',                            '2026-01-05T00:00:00Z'],
  ['rd-cy',    'reddit',   'https://reddit.com/u/cy',       '2026-01-06T00:00:00Z'],
  ['rd-dup1',  'reddit',   'https://reddit.com/u/shared',   '2026-01-07T00:00:00Z'],
  ['rd-dup2',  'reddit',   'https://reddit.com/u/shared',   '2026-01-08T00:00:00Z'],
  ['x-case1',  'x',        'https://x.com/Case',            '2026-01-09T00:00:00Z'],
  ['x-case2',  'x',        'https://x.com/case',            '2026-01-10T00:00:00Z'],
  ['li-filed', 'linkedin', 'https://linkedin.com/in/filed', '2026-01-11T00:00:00Z'],
];

const contactSet = () => sql(
  `select person, channel, address, label, status, status_reason, addon, created_at
     from contact_points order by person, channel, address`);

test('soc migrate files one contact point per person on their network, idempotently, people.network untouched',
  { timeout: 120_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);

    for (const [id, network, profile, createdAt] of PEOPLE) {
      await sql(`insert into people (id, name, network, profile, created_at) values ($1, $1, $2, $3, $4)`,
        [id, network, profile, createdAt]);
    }
    // An operator already filed a contact point for li-filed on its own network, under another address.
    await sql(`insert into contact_points (person, channel, address, label, status)
               values ('li-filed', 'linkedin', 'filed-by-hand', 'mine', 'bounced')`);
    const networksBefore = await sql('select id, network from people order by id');

    const migrated = await soc(['migrate']);
    assert.equal(migrated.code, 0, `soc migrate must exit 0 even with colliding profiles:\n${migrated.output}`);

    const addressOf = async person => (await sql(
      `select channel, address, label, status, status_reason, addon from contact_points where person = $1`, [person]));

    const plain = { label: null, status: 'active', status_reason: null, addon: null };
    assert.deepEqual(await addressOf('li-ann'),
      [{ channel: 'linkedin', address: 'https://linkedin.com/in/ann', ...plain }]);
    assert.deepEqual(await addressOf('li-pad'),
      [{ channel: 'linkedin', address: 'https://linkedin.com/in/pad', ...plain }],
      'the profile is stored trimmed');
    assert.deepEqual(await addressOf('x-bob'),
      [{ channel: 'x', address: 'https://x.com/bob', ...plain }]);
    assert.deepEqual(await addressOf('x-noprof'),
      [{ channel: 'x', address: 'x-noprof', ...plain }], 'no profile -> the person id is the address');
    assert.deepEqual(await addressOf('rd-blank'),
      [{ channel: 'reddit', address: 'rd-blank', ...plain }], 'a blank profile -> the person id is the address');
    assert.deepEqual(await addressOf('rd-cy'),
      [{ channel: 'reddit', address: 'https://reddit.com/u/cy', ...plain }]);

    // Collisions lose nothing: the earlier person by created_at wins, the later has none.
    assert.equal((await addressOf('rd-dup1')).length, 1, 'the earlier of two people sharing a profile gets it');
    assert.deepEqual(await addressOf('rd-dup2'), [], 'the second person on a shared profile has no contact point');
    assert.equal((await addressOf('x-case1')).length, 1);
    assert.deepEqual(await addressOf('x-case2'), [], 'a profile differing only in case collides on lower(address)');
    assert.deepEqual(
      await sql(`select id, network from people where id in ('rd-dup2','x-case2')`).then(r => r.sort((a, b) => a.id.localeCompare(b.id))),
      [{ id: 'rd-dup2', network: 'reddit' }, { id: 'x-case2', network: 'x' }],
      'the person left without a contact point keeps people.network');

    // The pre-filed contact point is exactly as filed and no second one is added for that channel.
    assert.deepEqual(await addressOf('li-filed'),
      [{ channel: 'linkedin', address: 'filed-by-hand', label: 'mine', status: 'bounced', status_reason: null, addon: null }]);

    // created_at is the person's own.
    const created = await sql(
      `select cp.created_at = p.created_at as same from contact_points cp join people p on p.id = cp.person
        where cp.person = 'li-ann'`);
    assert.deepEqual(created, [{ same: true }]);

    assert.deepEqual(await sql('select id, network from people order by id'), networksBefore,
      'people.network must be untouched');

    // Re-running migrate is a no-op: same rows, same ids.
    const first = await sql('select * from contact_points order by id');
    assert.equal(first.length, 9, 'nine people end with a contact point (11 minus the two collisions)');
    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);
    assert.deepEqual(await sql('select * from contact_points order by id'), first,
      'a second migrate must add, change and remove nothing');
  });

test('the backfilled rows are listed by soc contacts and the duplicate guard refuses their address for another person',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const listed = await soc(['contacts', '--person', 'x-bob']);
    assert.equal(listed.code, 0, listed.output);
    const rows = JSON.parse(listed.stdout);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].channel, 'x');
    assert.equal(rows[0].address, 'https://x.com/bob');

    const refused = await soc(['contact', '--person', 'x-noprof', '--channel', 'x', '--address', 'https://x.com/bob']);
    assert.equal(refused.code, 3, `the existing duplicate guard must refuse:\n${refused.output}`);
    assert.match(refused.stderr, /x-bob/);
    assert.match(refused.stderr, /x-noprof/);
  });

test('export -> truncate -> import restores the same contact point set with no new restore leg',
  { timeout: 120_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await contactSet();
    assert.ok(before.length > 0);

    const exported = await soc(['export', '--dir', seedDir]);
    assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);

    await sql('truncate people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
    assert.deepEqual(await sql('select count(*)::int as n from contact_points'), [{ n: 0 }]);

    const imported = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
    assert.deepEqual(await contactSet(), before, 'the restore must bring back exactly the same contact points');

    // Migrating the restored database adds nothing (no trigger raced the restore, nothing is missing).
    const migrated = await soc(['migrate']);
    assert.equal(migrated.code, 0, migrated.output);
    assert.deepEqual(await contactSet(), before);
  });
