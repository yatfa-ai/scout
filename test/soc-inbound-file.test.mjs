// Pins `soc inbound --file <path|->` (bin/soc.mjs#inboundBatch): the JSONL half of the add-on
// contract's ingestion path, beside the one-report-per-process flag form.
//
// What it is for. Before it, an add-on bringing back N replies spawned `soc inbound` N times -- a node
// start and a pg connection per reply -- and a crash left a stored prefix of the batch. The file form
// validates the WHOLE file before the first statement, writes every line in ONE transaction and is
// retry-safe line by line (`on conflict (id) do nothing`).
//
// Properties pinned, every assertion on rows and exit codes:
//   * a valid file stores one row per line, the add-on's name on each;
//   * the same file again exits 0, `inserted: 0`, row count unchanged;
//   * a file that fails validation (an unknown key) is exit 2, names the line, writes nothing, and
//     one the DATABASE refuses (a network outside linkedin/x/reddit) is exit 1, names the line and
//     rolls back the lines before it -- the transaction really wraps every statement;
//   * `reply_to` may name an interaction filed by an earlier line of the same file;
//   * the same report by flags and then by file is ONE row (one shared id derivation);
//   * an unregistered --addon is exit 3 with nothing written; --file with a per-report flag is exit 2;
//   * `-` reads stdin; the flag path is unchanged.
//
// Runner -- built-in node:test, a scratch database created from schema.sql (the convention of
// test/soc-inbound-idempotent.test.mjs). Skipped without a live Postgres.
//
// Run: npm test   (or: node --test test/soc-inbound-file.test.mjs)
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

const SCRATCH_DB = `scout_soc_inbound_file_test_${process.pid}`;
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

const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-inbound-file-'));
let seq = 0;
// A JSONL file of the given line objects (strings pass through verbatim), written to disk.
function jsonl(lines) {
  const file = path.join(workDir, `batch-${++seq}.jsonl`);
  fs.writeFileSync(file, lines.map(l => (typeof l === 'string' ? l : JSON.stringify(l))).join('\n') + '\n');
  return file;
}

// Rows are scoped by the post_url prefix each example owns.
const rowsFor = post => sql(
  `select id, ts, network, kind, person, post_url, in_reply_to, text, note, addon
     from interactions where direction = 'in' and post_url like $1 order by post_url, id`, [post + '%']);

const TS = '2026-03-04 09:15';
const PERSON = 'p-inbound-file';
const NAME = 'file-addon';
const line = (post, n, extra = {}) => ({
  network: 'linkedin', person: PERSON, url: `${post}/${n}`, ts: TS, text: `reply number ${n}`, ...extra,
});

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
  fs.rmSync(workDir, { recursive: true, force: true });
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- inbound --file checks skipped';

async function register(name = NAME) {
  const r = await soc(['addon', '--name', name, '--note', 'inbound --file test']);
  assert.equal(r.code, 0, `soc addon failed:\n${r.output}`);
}

test('three lines store three rows, each attributed to --addon, and the receipt lists them in input order',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await register();
    const post = 'https://linkedin.example/file-three';
    const file = jsonl([line(post, 1), line(post, 2, { kind: 'dm', note: 'seen' }), line(post, 3)]);

    const r = await soc(['inbound', '--file', file, '--addon', NAME]);
    assert.equal(r.code, 0, `exit 0 expected:\n${r.output}`);
    assert.equal(r.stderr, '');
    const receipt = JSON.parse(r.stdout);
    assert.equal(receipt.count, 3);
    assert.equal(receipt.inserted, 3);
    assert.equal(receipt.results.length, 3);
    assert.ok(receipt.results.every(x => x.inserted === true && /^li-in-\d{12}-[0-9a-f]{12}$/.test(x.id)),
      `every default id must be the derived one: ${r.stdout}`);

    const rows = await rowsFor(post);
    assert.equal(rows.length, 3);
    assert.deepEqual(rows.map(x => x.addon), [NAME, NAME, NAME], 'the add-on is on every row');
    assert.deepEqual(rows.map(x => x.id), receipt.results.map(x => x.id), 'receipt is in input order and names the stored ids');
    assert.equal(rows[1].kind, 'dm');
    assert.equal(rows[1].note, 'seen');
    assert.equal(rows[0].kind, 'reply', 'kind defaults to reply');
  });

test('the same file again exits 0 with inserted: 0 and stores nothing new', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await register();
  const post = 'https://linkedin.example/file-retry';
  const file = jsonl([line(post, 1), line(post, 2, { id: 'own-key-1' })]);

  const first = JSON.parse((await soc(['inbound', '--file', file, '--addon', NAME])).stdout);
  assert.equal(first.inserted, 2);
  const again = await soc(['inbound', '--file', file, '--addon', NAME]);
  assert.equal(again.code, 0, again.output);
  const receipt = JSON.parse(again.stdout);
  assert.equal(receipt.count, 2);
  assert.equal(receipt.inserted, 0, 'a retry of the whole file inserts nothing');
  assert.deepEqual(receipt.results, first.results.map(x => ({ id: x.id, inserted: false })));
  assert.equal((await rowsFor(post)).length, 2, 'row count unchanged');
});

test('an unknown key on line 2 is exit 2, stderr names line 2 and the accepted keys, and nothing is written',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/file-unknown-key';
    const file = jsonl([line(post, 1), line(post, 2, { colour: 'red' }), line(post, 3)]);
    const r = await soc(['inbound', '--file', file]);
    assert.equal(r.code, 2, r.output);
    assert.equal(r.stdout, '');
    assert.match(r.stderr, /line 2: unknown key "colour"; accepted: network text id person address url reply_to draft kind ts note/);
    assert.equal((await rowsFor(post)).length, 0, 'validation precedes the first write: line 1 is not stored');
  });

test('a line that is not a JSON object, a non-string value, a missing network or text, and an addon key are each exit 2 with nothing written',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/file-invalid';
    const cases = [
      [['not json'], /line 1: not valid JSON/],
      [['[1,2]'], /line 1: expected a JSON object/],
      [[line(post, 1, { ts: 5 })], /line 1: "ts" must be a string/],
      [[{ text: 'no network' }], /line 1: "network" is required/],
      [[{ network: 'linkedin', text: '' }], /line 1: "text" must not be empty/],
      [[line(post, 1), line(post, 2, { addon: 'x' })], /line 2: a line cannot carry "addon"/],
    ];
    for (const [lines, pattern] of cases) {
      const r = await soc(['inbound', '--file', jsonl(lines)]);
      assert.equal(r.code, 2, `${JSON.stringify(lines)}: ${r.output}`);
      assert.equal(r.stdout, '');
      assert.match(r.stderr, pattern);
    }
    assert.equal((await rowsFor(post)).length, 0, 'nothing written by any refused file');
  });

test('an empty file is exit 0 with count 0', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const file = path.join(workDir, 'empty.jsonl');
  fs.writeFileSync(file, '');
  const r = await soc(['inbound', '--file', file]);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout), { count: 0, inserted: 0, results: [] });
});

test('a database refusal on line 3 is exit 1, names line 3 and rolls back lines 1-2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-rollback';
  const file = jsonl([line(post, 1), line(post, 2), line(post, 3, { network: 'mastodon' })]);
  const r = await soc(['inbound', '--file', file]);
  assert.equal(r.code, 1, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /line 3:/);
  assert.equal((await rowsFor(post)).length, 0, 'lines 1 and 2 were rolled back with the refused line 3');

  const missingParent = jsonl([line(post, 1), line(post, 2, { reply_to: 'no-such-interaction' })]);
  const r2 = await soc(['inbound', '--file', missingParent]);
  assert.equal(r2.code, 1, r2.output);
  assert.match(r2.stderr, /line 2:/);
  assert.equal((await rowsFor(post)).length, 0, 'a reply_to naming no interaction rolls the file back too');
});

test('a reply_to naming an interaction filed by an earlier line of the same file resolves', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-thread';
  const parent = line(post, 1, { id: 'file-thread-parent' });
  const file = jsonl([parent, line(post, 2, { reply_to: 'file-thread-parent' })]);
  const r = await soc(['inbound', '--file', file]);
  assert.equal(r.code, 0, r.output);
  const rows = await rowsFor(post);
  assert.equal(rows.length, 2);
  assert.equal(rows.find(x => x.text === 'reply number 2').in_reply_to, 'file-thread-parent');
});

test('the same report by flags and then by file is one row: both doors derive the same id',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/file-cross-door';
    const l = line(post, 1, { kind: 'dm', note: 'n', reply_to: undefined });
    const flags = await soc(['inbound', '--network', 'linkedin', '--person', PERSON, '--url', l.url,
      '--ts', TS, '--kind', 'dm', '--note', 'n', '--text', l.text]);
    assert.equal(flags.code, 0, flags.output);
    const viaFlags = JSON.parse(flags.stdout);
    assert.equal(viaFlags.inserted, true);

    const r = await soc(['inbound', '--file', jsonl([l])]);
    assert.equal(r.code, 0, r.output);
    const receipt = JSON.parse(r.stdout);
    assert.deepEqual(receipt.results, [{ id: viaFlags.id, inserted: false }], 'the file line lands on the flag path\'s id');
    assert.equal((await rowsFor(post)).length, 1);
  });

test('an unregistered --addon is exit 3 and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-unregistered';
  const r = await soc(['inbound', '--file', jsonl([line(post, 1)]), '--addon', 'never-registered']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /add-on "never-registered" is not registered/);
  assert.equal((await rowsFor(post)).length, 0);
});

test('--file combined with any per-report flag is exit 2 and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/file-clash';
  const file = jsonl([line(post, 1)]);
  for (const extra of [['--text', 'x'], ['--network', 'linkedin'], ['--id', 'k'], ['--ts', TS]]) {
    const r = await soc(['inbound', '--file', file, ...extra]);
    assert.equal(r.code, 2, `${extra[0]}: ${r.output}`);
    assert.equal(r.stdout, '');
    assert.match(r.stderr, new RegExp(`--file cannot be combined with ${extra[0]}`));
  }
  assert.equal((await rowsFor(post)).length, 0);
});

test('--file - reads the batch from stdin', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await register();
  const post = 'https://linkedin.example/file-stdin';
  const input = [line(post, 1), line(post, 2)].map(l => JSON.stringify(l)).join('\n') + '\n';
  const r = await soc(['inbound', '--file', '-', '--addon', NAME], { input });
  assert.equal(r.code, 0, r.output);
  const receipt = JSON.parse(r.stdout);
  assert.equal(receipt.inserted, 2);
  assert.equal((await rowsFor(post)).length, 2);
});

test('the bare flag path is unchanged: one report, the {id, inserted} receipt, and the repeat answers inserted: false',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/file-bare';
    const args = ['inbound', '--network', 'linkedin', '--person', PERSON, '--url', post, '--ts', TS, '--text', 'bare report'];
    const first = JSON.parse((await soc(args)).stdout);
    assert.match(first.id, /^li-in-\d{12}-[0-9a-f]{12}$/);
    assert.equal(first.inserted, true);
    assert.deepEqual(JSON.parse((await soc(args)).stdout), { id: first.id, inserted: false });
    assert.equal((await rowsFor(post)).length, 1);
  });
