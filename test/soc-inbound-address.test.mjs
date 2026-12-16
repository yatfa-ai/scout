// Pins `soc inbound --address <a>` and a `--file` line's `address` (bin/soc.mjs#commands.inbound,
// #inboundBatch): a mailbox reply names an address, not a person id, and Scout resolves the person
// through `contact_points` (one person per (channel, lower(address))) -- never inventing one.
//
// Properties pinned, every assertion on rows and exit codes:
//   * an address resolves and the row stores that person, case-insensitively;
//   * `--address a` and `--person <that id>` are ONE row (the second answers inserted:false);
//   * an unknown address is exit 3 naming network and address, and writes nothing;
//   * `--address` with `--person`, an empty or trailing `--address`, is exit 2;
//   * a bounced or opted_out contact point still resolves (status only gates sending);
//   * --file: a line's address resolves; one unknown address writes nothing (exit 3 naming the line);
//     a line with both person and address, or an empty address, is exit 2; the file and the flag form
//     of the same report are one row.
//
// Run: npm test   (or: node --test test/soc-inbound-address.test.mjs)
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

const SCRATCH_DB = `scout_soc_inbound_address_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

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

// Run bin/soc.mjs against the scratch database. `input` is written to stdin (the `--file -` form).
function soc(args, { input = '', env = {} } = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, ...env },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    c.stdout.on('data', d => { stdout += d; });
    c.stderr.on('data', d => { stderr += d; });
    c.on('exit', code => resolve({ code, stdout, stderr, output: stdout + stderr }));
    c.on('error', reject);
    c.stdin.on('error', () => {});
    c.stdin.end(input);
  });
}

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-inbound-address-'));
let seq = 0;
function jsonl(lines) {
  const file = path.join(workDir, `batch-${++seq}.jsonl`);
  fs.writeFileSync(file, lines.map(l => (typeof l === 'string' ? l : JSON.stringify(l))).join('\n') + '\n');
  return file;
}

const rowsFor = post => sql(
  `select id, network, person, post_url, text from interactions
    where direction = 'in' and post_url like $1 order by post_url, id`, [post + '%']);

const TS = '2026-03-04 09:15';
const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- inbound --address checks skipped';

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

  // `soc person` files each person's own-network contact point (their id); the mailbox ones are
  // filed on the `linkedin` channel here because the report's --network is the channel.
  for (const [id, address, status] of [
    ['p-addr-ann', 'Ann@Example.com', 'active'],
    ['p-addr-bob', 'bob@example.com', 'active'],
    ['p-addr-bounced', 'bounced@example.com', 'bounced'],
    ['p-addr-optout', 'optout@example.com', 'opted_out'],
  ]) {
    const p = await soc(['person', '--id', id, '--name', id, '--network', 'linkedin']);
    assert.equal(p.code, 0, p.output);
    const c = await soc(['contact', '--person', id, '--channel', 'linkedin', '--address', address, '--status', status]);
    assert.equal(c.code, 0, c.output);
  }
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
  fs.rmSync(workDir, { recursive: true, force: true });
});

const report = (post, extra = []) =>
  soc(['inbound', '--network', 'linkedin', '--text', 'hello', '--url', post, '--ts', TS, ...extra]);

test('--address resolves the person through contact_points and the row stores that person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-resolve';
  const r = await report(post, ['--address', 'bob@example.com']);
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).inserted, true);
  const rows = await rowsFor(post);
  assert.equal(rows.length, 1);
  assert.equal(rows[0].person, 'p-addr-bob');
});

test('the address match is case-insensitive in both directions', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-case';
  // stored "Ann@Example.com", reported lowercase
  assert.equal((await report(post + '/1', ['--address', 'ann@example.com'])).code, 0);
  // stored "bob@example.com", reported upper case
  assert.equal((await report(post + '/2', ['--address', 'BOB@EXAMPLE.COM'])).code, 0);
  const rows = await rowsFor(post);
  assert.deepEqual(rows.map(r => r.person), ['p-addr-ann', 'p-addr-bob']);
});

test('--address a@x and --person <that id> are one row: the second call answers inserted:false', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-same-as-person';
  const first = JSON.parse((await report(post, ['--address', 'bob@example.com'])).stdout);
  assert.equal(first.inserted, true);
  const second = await report(post, ['--person', 'p-addr-bob']);
  assert.equal(second.code, 0, second.output);
  const receipt = JSON.parse(second.stdout);
  assert.equal(receipt.id, first.id, 'the resolved person feeds the id digest exactly as --person does');
  assert.equal(receipt.inserted, false);
  assert.equal((await rowsFor(post)).length, 1);
});

test('an address with no contact point is exit 3 naming network and address, and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-unknown';
  const before = (await sql(`select count(*)::int as n from people`))[0].n;
  const r = await report(post, ['--address', 'stranger@example.com']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /linkedin/);
  assert.match(r.stderr, /stranger@example\.com/);
  assert.equal((await rowsFor(post)).length, 0, 'no interaction stored');
  assert.equal((await sql(`select count(*)::int as n from people`))[0].n, before, 'no person invented');
});

test('the same address on another channel is not a match (the report\'s --network is the channel)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-other-channel';
  const r = await soc(['inbound', '--network', 'x', '--text', 'hi', '--url', post, '--address', 'bob@example.com']);
  assert.equal(r.code, 3, r.output);
  assert.equal((await rowsFor(post)).length, 0);
});

test('--address together with --person is exit 2 and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-and-person';
  const r = await report(post, ['--address', 'bob@example.com', '--person', 'p-addr-bob']);
  assert.equal(r.code, 2, r.output);
  assert.match(r.stderr, /--address and --person/);
  assert.equal((await rowsFor(post)).length, 0);
});

test('a trailing or empty --address is exit 2 and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-empty';
  for (const extra of [['--address'], ['--address', ''], ['--address', '  ']]) {
    const r = await report(post, extra);
    assert.equal(r.code, 2, `${JSON.stringify(extra)}:\n${r.output}`);
  }
  assert.equal((await rowsFor(post)).length, 0);
});

test('a bounced or opted_out contact point still resolves: status only gates sending', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/addr-status';
  assert.equal((await report(post + '/1', ['--address', 'bounced@example.com'])).code, 0);
  assert.equal((await report(post + '/2', ['--address', 'optout@example.com'])).code, 0);
  assert.deepEqual((await rowsFor(post)).map(r => r.person), ['p-addr-bounced', 'p-addr-optout']);
});

test('--file: a line\'s address resolves, and the file and flag forms of one report are one row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-addr';
  const file = jsonl([
    { network: 'linkedin', address: 'BOB@example.com', url: post + '/1', ts: TS, text: 'one' },
    { network: 'linkedin', address: 'ann@example.com', url: post + '/2', ts: TS, text: 'two' },
    { network: 'linkedin', address: 'bob@example.com', url: post + '/3', ts: TS, text: 'three' },
  ]);
  const r = await soc(['inbound', '--file', file]);
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).inserted, 3);
  assert.deepEqual((await rowsFor(post)).map(x => x.person), ['p-addr-bob', 'p-addr-ann', 'p-addr-bob']);

  const flagForm = await soc(['inbound', '--network', 'linkedin', '--text', 'one', '--url', post + '/1', '--ts', TS, '--person', 'p-addr-bob']);
  assert.equal(JSON.parse(flagForm.stdout).inserted, false, 'same report by --person is the row the file already stored');
});

test('--file: one unknown address is exit 3 naming the line and nothing at all is written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-addr-unknown';
  const file = jsonl([
    { network: 'linkedin', address: 'bob@example.com', url: post + '/1', ts: TS, text: 'one' },
    { network: 'linkedin', address: 'nobody@example.com', url: post + '/2', ts: TS, text: 'two' },
  ]);
  const r = await soc(['inbound', '--file', file]);
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /line 2/);
  assert.match(r.stderr, /nobody@example\.com/);
  assert.equal((await rowsFor(post)).length, 0, 'line 1 is not stored either');
});

test('--file: a line with both person and address, or an empty address, is exit 2 naming the line', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-addr-usage';
  const both = jsonl([
    { network: 'linkedin', address: 'bob@example.com', url: post + '/1', ts: TS, text: 'one' },
    { network: 'linkedin', address: 'bob@example.com', person: 'p-addr-bob', url: post + '/2', ts: TS, text: 'two' },
  ]);
  const r = await soc(['inbound', '--file', both]);
  assert.equal(r.code, 2, r.output);
  assert.match(r.stderr, /line 2: "person" and "address"/);

  const empty = jsonl([{ network: 'linkedin', address: '', url: post + '/3', ts: TS, text: 'three' }]);
  const e = await soc(['inbound', '--file', empty]);
  assert.equal(e.code, 2, e.output);
  assert.match(e.stderr, /line 1: "address" must not be empty/);
  assert.equal((await rowsFor(post)).length, 0);
});

test('--file with a per-report --address flag is exit 2 (the flag is a per-report flag)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const file = jsonl([{ network: 'linkedin', url: 'https://linkedin.example/file-addr-clash', text: 'x' }]);
  const r = await soc(['inbound', '--file', file, '--address', 'bob@example.com']);
  assert.equal(r.code, 2, r.output);
  assert.match(r.stderr, /--file cannot be combined with --address/);
});
