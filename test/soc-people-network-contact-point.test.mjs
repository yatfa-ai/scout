// Pins `soc people --network <n>` answering through contact points too (roadmap scout-95, people
// without a channel, slice 5): a person matches when people.network = <n> OR they hold a contact point
// on channel <n> (any status), by EXISTS so a person is one row however many contact points match.
//
// Runner — built-in node:test, a real Postgres (scratch database, TEST_DATABASE_URL), skipped
// honestly without one, like test/soc-person-contact-point.test.mjs.
//
// Run: node --test test/soc-people-network-contact-point.test.mjs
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

const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-people-net-cp-'));
const SCRATCH_DB = `scout_people_net_cp_test_${process.pid}`;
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
const dbNeeded = 'no live Postgres (set TEST_DATABASE_URL) — soc people --network checks skipped';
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
  // `phone` is not a seed channel; a contact point on it needs its `channels` row first (contact_points_channel_fkey).
  await sql(`insert into channels (name, label) values ('phone', 'Phone') on conflict (name) do nothing`);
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
const contact = (id, channel, address, extra = []) => soc(['contact', '--person', id, '--channel', channel, '--address', address, ...extra]);
const people = async args => {
  const r = await soc(['people', ...args]);
  assert.equal(r.code, 0, r.output);
  return JSON.parse(r.stdout);
};
const ids = async args => (await people(args)).map(p => p.id);

test('--network answers through contact points: linkedin person with an email contact point is listed once under each, network still prints linkedin',
  { timeout: 90_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    for (const [id, net] of [['pn-both', 'linkedin'], ['pn-li', 'linkedin'], ['pn-x', 'x']]) {
      const r = await person(id, net);
      assert.equal(r.code, 0, r.output);
    }
    const c = await contact('pn-both', 'email', 'both@example.org');
    assert.equal(c.code, 0, c.output);

    const email = await people(['--network', 'email']);
    assert.deepEqual(email.map(p => p.id), ['pn-both'], 'once, and only the person holding the contact point');
    assert.equal(email[0].network, 'linkedin', 'the network key still prints people.network');
    assert.deepEqual(await ids(['--network', 'linkedin']), ['pn-both', 'pn-li'], 'people.network match kept; listed once');
    assert.deepEqual(await ids(['--network', 'x']), ['pn-x']);
    assert.deepEqual(await ids(['--network', 'reddit']), []);
  });

test('a person with two contact points on the same channel appears once; a bounced one still matches', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await person('pn-two', 'x')).code, 0);
  assert.equal((await contact('pn-two', 'email', 'one@example.org')).code, 0);
  assert.equal((await contact('pn-two', 'email', 'two@example.org')).code, 0);
  assert.deepEqual(await ids(['--network', 'email']), ['pn-both', 'pn-two']);

  assert.equal((await person('pn-bounce', 'x')).code, 0);
  assert.equal((await contact('pn-bounce', 'phone', '+100', ['--status', 'bounced'])).code, 0);
  assert.deepEqual(await ids(['--network', 'phone']), ['pn-bounce'], 'contact point status is not considered');
});

test('a person never given a contact point still matches on people.network (strict superset)', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('pn-raw', 'Raw', 'reddit')`);
  assert.deepEqual(await sql(`select 1 from contact_points where person = 'pn-raw'`), []);
  assert.deepEqual(await ids(['--network', 'reddit']), ['pn-raw']);
});

test('--network through a contact point ANDs with --status and --limit', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`update people set status = 'replied' where id = 'pn-two'`);
  assert.deepEqual(await ids(['--network', 'email', '--status', 'replied']), ['pn-two']);
  assert.deepEqual(await ids(['--network', 'email', '--status', 'watching']), ['pn-both']);
  assert.equal((await ids(['--network', 'email', '--limit', '1'])).length, 1);
});

// ---------------------------------------------------------------------------------------------
// `soc people --no-contact-point` (roadmap scout-95, slice 22): the people whose OWN network has no
// contact point -- the shared-profile collisions the schema.sql backfill skipped. The read that must be
// empty before people.network can be dropped.

test('--no-contact-point lists only the later person of a shared-profile collision, not people with an own contact point (any status)',
  { timeout: 90_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // (a) two people share a linkedin profile; (b) one holds a contact point on their own network;
    // (c) one holds a BOUNCED contact point on their own network. Inserted raw, then `soc migrate` runs the backfill.
    await sql(`insert into people (id, name, network, profile, created_at) values
      ('nc-first',  'First',  'linkedin', 'https://linkedin.com/in/shared', '2026-01-01T00:00:00Z'),
      ('nc-second', 'Second', 'linkedin', 'https://linkedin.com/in/shared', '2026-01-02T00:00:00Z'),
      ('nc-own',    'Own',    'linkedin', 'https://linkedin.com/in/own',    '2026-01-03T00:00:00Z'),
      ('nc-bounce', 'Bounce', 'linkedin', 'https://linkedin.com/in/bounce', '2026-01-04T00:00:00Z'),
      ('nc-x',      'XOnly',  'x',        'https://x.com/shared-x',         '2026-01-05T00:00:00Z'),
      ('nc-x2',     'XTwo',   'x',        'https://x.com/shared-x',         '2026-01-06T00:00:00Z')`);
    const migrated = await soc(['migrate']);
    assert.equal(migrated.code, 0, migrated.output);
    await sql(`update contact_points set status = 'bounced' where person = 'nc-bounce' and channel = 'linkedin'`);

    assert.deepEqual(await sql(`select person from contact_points where person like 'nc-%' order by person, channel`).then(r => r.map(x => x.person)),
      ['nc-bounce', 'nc-first', 'nc-own', 'nc-x'], 'fixture: the backfill filed nothing for the later person of each pair');

    const listed = await people(['--no-contact-point']);
    const mine = listed.filter(p => p.id.startsWith('nc-')).map(p => p.id);
    assert.deepEqual(mine, ['nc-second', 'nc-x2'], 'only the colliding later people; a bounced contact point still counts as present');
  });

test('--no-contact-point composes with --network, --status and --limit', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const mine = async args => (await ids(['--no-contact-point', ...args])).filter(id => id.startsWith('nc-'));
  assert.deepEqual(await mine(['--network', 'x']), ['nc-x2']);
  assert.deepEqual(await mine(['--network', 'linkedin']), ['nc-second']);
  assert.deepEqual(await mine(['--network', 'reddit']), []);
  await sql(`update people set status = 'replied' where id = 'nc-second'`);
  assert.deepEqual(await mine(['--status', 'replied']), ['nc-second']);
  assert.deepEqual(await mine(['--status', 'watching']), ['nc-x2']);
  // --limit applies after the filter: with the flag, limit 1 still yields a colliding person, never an unfiltered one.
  const limited = await people(['--no-contact-point', '--limit', '1']);
  assert.equal(limited.length, 1);
  assert.equal((await sql(`select 1 from contact_points where person = $1 and channel = $2`, [limited[0].id, limited[0].network])).length, 0, 'the limited row is one with no own-network contact point');
  assert.deepEqual(
    (await sql(`select count(*)::int as n from people p where not exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = p.network)`))[0].n,
    (await people(['--no-contact-point', '--limit', '500'])).length, 'the flag lists exactly the people with no own-network contact point');
});

test('without --no-contact-point the output is unchanged: same rows, same keys, collisions included', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const all = await soc(['people', '--limit', '500']);
  assert.equal(all.code, 0, all.output);
  const rows = JSON.parse(all.stdout);
  assert.ok(rows.some(p => p.id === 'nc-second') && rows.some(p => p.id === 'nc-first'), 'default read still lists everybody');
  assert.deepEqual(Object.keys(rows[0]), ['id', 'name', 'network', 'channels', 'status', 'segment', 'location', 'timezone',
    'role', 'company', 'job_hunting', 'researched_at', 'last_published_at', 'addon']);
  const flagged = JSON.parse((await soc(['people', '--no-contact-point', '--limit', '500'])).stdout);
  assert.ok(flagged.length > 0);
  assert.deepEqual(Object.keys(flagged[0]), Object.keys(rows[0]), 'the flag adds no key');
  const byId = new Map(rows.map(r => [r.id, r]));
  for (const f of flagged) assert.deepEqual(f, byId.get(f.id), 'a flagged row is byte-identical to its default-read row');
});
