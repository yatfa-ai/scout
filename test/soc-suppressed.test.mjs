// Pins `soc suppressed [--channel <c>]` in bin/soc.mjs: the read-only, plain-text list of bounced and
// opted_out contact addresses that `scout_mail send --suppress-file` reads (mail/scout_mail/__main__.py
// `_read_address_file`: one address per line, blank and `#` lines skipped).
//
// Two groups, the convention of test/soc-contact.test.mjs:
//
//   1. no database (dummy DATABASE_URL): help, the contract, and the usage refusal that precedes
//      the first query.
//   2. a real Postgres (a scratch database built from schema.sql): what is selected, how it is
//      normalised, and the refusal of an address the file reader would misread.
//
// Run: npm test   (or: node --test test/soc-suppressed.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');

// --- no database -----------------------------------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

test('help carries the suppressed line, and suppressed is not in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('suppressed '));
  assert.ok(line, 'help should carry a suppressed line');
  for (const f of ['--channel', 'bounced', 'opted_out', '--suppress-file']) assert.ok(line.includes(f), `suppressed line names ${f}`);
  const c = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('suppressed' in c.commands));
});

for (const [what, args, token] of [
  ['an upper-case --channel', ['suppressed', '--channel', 'Email'], /Email/],
  ['a --channel starting with a digit', ['suppressed', '--channel', '1x'], /1x/],
  ['a --channel with a space', ['suppressed', '--channel', 'e mail'], /e mail/],
  ['a trailing --channel with no value', ['suppressed', '--channel'], /--channel/],
]) {
  test(`${what} is a usage refusal (exit 2) before any query`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good call gets past validation (it only fails at the dummy database, exit 1)', () => {
  assert.equal(socDummy('suppressed').status, 1);
  assert.equal(socDummy('suppressed', '--channel', 'phone').status, 1);
});

// --- real Postgres -----------------------------------------------------------------

const SCRATCH_DB = `scout_soc_suppressed_test_${process.pid}`;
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

test('an empty ledger prints nothing and exits 0', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  const r = await soc(['suppressed']);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout, '');
});

test('bounced and opted_out addresses are listed, active ones are not', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'bounced@example.org', 'bounced');
  await add('email', 'optout@example.org', 'opted_out');
  await add('email', 'fine@example.org', 'active');
  const r = await soc(['suppressed']);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout, 'bounced@example.org\noptout@example.org\n');
});

test('the default channel is email; --channel selects another', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'mail@example.org', 'bounced');
  await add('phone', '+10000000000', 'bounced');
  assert.equal((await soc(['suppressed'])).stdout, 'mail@example.org\n');
  assert.equal((await soc(['suppressed', '--channel', 'email'])).stdout, 'mail@example.org\n');
  assert.equal((await soc(['suppressed', '--channel', 'phone'])).stdout, '+10000000000\n');
  const none = await soc(['suppressed', '--channel', 'sms']);
  assert.equal(none.code, 0);
  assert.equal(none.stdout, '');
});

test('addresses are lowercased, de-duplicated across case and sorted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'Zed@Example.ORG', 'bounced');
  await add('email', 'alice@example.org', 'opted_out');
  await add('email', 'Mid@example.org', 'bounced');
  // another channel may hold the same address: a different address space, but it is not listed here
  await add('phone', 'Mid@example.org', 'bounced');
  const r = await soc(['suppressed']);
  assert.equal(r.stdout, 'alice@example.org\nmid@example.org\nzed@example.org\n');
  // the same address under two statuses in two channels still prints once per query
  await add('email', 'dup@example.org', 'bounced');
  assert.equal((await soc(['suppressed'])).stdout.split('\n').filter(l => l === 'dup@example.org').length, 1);
});

test('output is exactly what the send reader keeps: no blank line, no # line, newline-terminated', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'a@example.org', 'bounced');
  await add('email', 'b@example.net', 'opted_out');
  const r = await soc(['suppressed']);
  assert.ok(r.stdout.endsWith('\n') && !r.stdout.endsWith('\n\n'));
  const lines = r.stdout.slice(0, -1).split('\n');
  assert.equal(lines.length, 2);
  for (const l of lines) assert.ok(l === l.trim() && l !== '' && !l.startsWith('#'), `unreadable line ${JSON.stringify(l)}`);
});

for (const [what, address] of [
  ['an embedded space', 'a b@example.org'],
  ['a leading #', '#hash@example.org'],
  ['an embedded tab', 'a\tb@example.org'],
  ['an embedded newline', 'a\nb@example.org'],
]) {
  test(`${what} is exit 3 with empty stdout, naming the contact point id on stderr`, T, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await clear();
    await add('email', 'good@example.org', 'bounced');
    const [{ id }] = await add('email', address, 'opted_out');
    const r = await soc(['suppressed']);
    assert.equal(r.code, 3, r.output);
    assert.equal(r.stdout, '', 'nothing is printed, not even the readable addresses');
    assert.ok(r.stderr.includes(String(id)), `stderr should name id ${id}: ${r.stderr}`);
  });
}

test('an unreadable address that is only active does not matter, and one in another channel does not block', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await clear();
  await add('email', 'good@example.org', 'bounced');
  await add('email', 'a b@example.org', 'active');
  await add('phone', '#odd', 'bounced');
  const r = await soc(['suppressed']);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout, 'good@example.org\n');
});
