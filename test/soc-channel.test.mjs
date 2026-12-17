// Pins `soc channels` and `soc channel --name <n> [--label <l>]` (bin/soc.mjs), the console's way to
// read and add to the `channels` vocabulary table (schema.sql) that raw `insert into channels` used
// to be the only writer of.
//
// VOCABULARY ONLY: a channel is a place a record belongs to, never a promise that something can
// send there. Neither command is in the add-on contract. Assertions are about ROWS and EXIT CODES;
// stdout prose is not asserted except where it is the contract (the JSON the commands print).
//
// Two groups, the convention of test/soc-contact.test.mjs:
//   1. no database (dummy DATABASE_URL): every usage refusal fires before the first query.
//   2. a real Postgres (a scratch database built from schema.sql): the upsert, `inserted`, the
//      relabel rules, and that a new channel is then accepted by `soc contact` and `soc template`.
//
// Run: npm test   (or: node --test test/soc-channel.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');

// --- no database: every refusal that precedes the first query ---------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

test('help documents channels and channel as vocabulary only, and neither is in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  const channels = lines.find(l => l.startsWith('channels '));
  const channel = lines.find(l => l.startsWith('channel '));
  assert.ok(channels && channel, 'help should carry both lines');
  for (const f of ['--name', '--label']) assert.ok(channel.includes(f), `channel line names ${f}`);
  for (const l of [channels, channel]) assert.match(l, /never a promise that something can send there/);
  const c = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('channel' in c.commands) && !('channels' in c.commands));
});

const REFUSALS = [
  ['no --name', ['channel'], /--name/],
  ['a trailing --name with no value', ['channel', '--name'], /--name/],
  ['an upper-case name', ['channel', '--name', 'Mastodon'], /Mastodon/],
  ['a name starting with a digit', ['channel', '--name', '1x'], /1x/],
  ['a name with a space', ['channel', '--name', 'my space'], /my space/],
  ['an empty name', ['channel', '--name', ''], /--name/],
  ['a trailing --label with no value', ['channel', '--name', 'mastodon', '--label'], /--label/],
];
for (const [what, args, token] of REFUSALS) {
  test(`${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good channel call gets past validation (it only fails at the dummy database, exit 1)', () => {
  const r = socDummy('channel', '--name', 'mastodon', '--label', 'Mastodon');
  assert.equal(r.status, 1, `validation must pass and the database refuse:\n${r.stderr}`);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_channel_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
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
const soc = args => run(args);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};
const json = r => JSON.parse(r.stdout);
const channelRow = async name => (await sql('select * from channels where name = $1', [name]))[0];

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };

test('soc channels lists the seed vocabulary as {name, label, created_at}, ordered by name', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['channels']);
  assert.equal(r.code, 0, r.output);
  const rows = json(r);
  assert.deepEqual(rows.map(x => x.name), ['email', 'linkedin', 'reddit', 'x']);
  assert.deepEqual(rows.map(x => x.label), ['Email', 'LinkedIn', 'Reddit', 'X']);
  for (const row of rows) assert.deepEqual(Object.keys(row), ['name', 'label', 'created_at']);
});

test('a new channel is inserted (inserted true) and then listed by soc channels', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['channel', '--name', 'mastodon', '--label', 'Mastodon']);
  assert.equal(r.code, 0, r.output);
  const o = json(r);
  assert.equal(o.name, 'mastodon');
  assert.equal(o.label, 'Mastodon');
  assert.equal(o.inserted, true);
  assert.ok(o.created_at);
  const listed = json(await soc(['channels']));
  assert.deepEqual(listed.map(x => x.name), ['email', 'linkedin', 'mastodon', 'reddit', 'x']);
  assert.equal(listed.find(x => x.name === 'mastodon').label, 'Mastodon');
});

test('a new channel without --label takes its name as the label', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['channel', '--name', 'bluesky']);
  assert.equal(r.code, 0, r.output);
  const o = json(r);
  assert.equal(o.inserted, true);
  assert.equal(o.label, 'bluesky');
});

test('a re-run without --label changes nothing and prints inserted false', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await channelRow('mastodon');
  const r = await soc(['channel', '--name', 'mastodon']);
  assert.equal(r.code, 0, r.output);
  const o = json(r);
  assert.equal(o.inserted, false);
  assert.equal(o.label, 'Mastodon');
  const after = await channelRow('mastodon');
  assert.deepEqual(after, before, 'the row is byte-identical');
});

test('a re-run with --label relabels, and the name and created_at never change', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await channelRow('mastodon');
  const r = await soc(['channel', '--name', 'mastodon', '--label', 'Mastodon (fediverse)']);
  assert.equal(r.code, 0, r.output);
  assert.equal(json(r).inserted, false);
  const after = await channelRow('mastodon');
  assert.equal(after.label, 'Mastodon (fediverse)');
  assert.equal(after.name, before.name);
  assert.equal(after.created_at.getTime(), before.created_at.getTime());
});

test('a bad token (Mastodon, 1x, empty) is exit 2 and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const count = async () => (await sql('select count(*)::int as n from channels'))[0].n;
  const n = await count();
  for (const bad of ['Mastodon', '1x', '']) {
    const r = await soc(['channel', '--name', bad]);
    assert.equal(r.code, 2, `--name "${bad}" got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '');
  }
  assert.equal(await count(), n);
});

test('a missing --name is exit 2', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['channel', '--label', 'Orphan']);
  assert.equal(r.code, 2, r.output);
  assert.equal((await sql(`select count(*)::int as n from channels where label = 'Orphan'`))[0].n, 0);
});

test('a channel added by soc channel is then accepted by soc contact --channel and soc template --network', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['channel', '--name', 'phone', '--label', 'Phone'])).code, 0);
  assert.equal((await soc(['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'])).code, 0);
  const c = await soc(['contact', '--person', 'ann', '--channel', 'phone', '--address', '+15550100']);
  assert.equal(c.code, 0, c.output);
  assert.equal((await sql(`select count(*)::int as n from contact_points where channel = 'phone'`))[0].n, 1);

  const camp = await soc(['campaign', '--name', 'chan-camp']);
  assert.equal(camp.code, 0, camp.output);
  const tpl = await soc(['template', '--campaign', 'chan-camp', '--name', 'hello', '--network', 'phone', '--kind', 'dm', '--body', 'Hi {{name}}']);
  assert.equal(tpl.code, 0, tpl.output);
  assert.equal((await sql(`select network from templates where name = 'hello'`))[0].network, 'phone');

  // The positive control's mirror: a name no row holds is still refused.
  const bad = await soc(['contact', '--person', 'ann', '--channel', 'fax', '--address', '555']);
  assert.equal(bad.code, 2, bad.output);
});

test('relabelling a seed channel (email) leaves drafts, people and contact points intact', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['person', '--id', 'eve', '--name', 'Eve', '--network', 'email'])).code, 0);
  const snap = async () => ({
    people: await sql(`select * from people where network = 'email' order by id`),
    drafts: await sql(`select * from drafts where network = 'email' order by id`),
    points: await sql(`select * from contact_points where channel = 'email' order by id`),
  });
  const before = await snap();
  assert.ok(before.people.length >= 1, 'a person on email exists');
  const r = await soc(['channel', '--name', 'email', '--label', 'E-mail']);
  assert.equal(r.code, 0, r.output);
  const o = json(r);
  assert.equal(o.inserted, false);
  assert.equal(o.label, 'E-mail');
  assert.deepEqual(await snap(), before);
});
