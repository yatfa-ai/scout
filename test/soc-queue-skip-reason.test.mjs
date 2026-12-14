// Pins the trailing `skip_reason` key of `soc queue` (bin/soc.mjs#commands.queue): the approver's
// stored decline reason, cut to 200 characters, so a skipped draft says why it was declined.
//
//   (a) a skipped draft with a stored reason shows it; one with a NULL reason shows `skip_reason: null`.
//   (b) a waiting draft shows null; the existing keys keep their names and order, skip_reason is LAST.
//   (c) a reason longer than 200 characters is cut to exactly 200, not trimmed or reinterpreted.
//   (d) `--status all` carries the key on every row.
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_queue_skip_reason_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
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

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // env wins over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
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

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// Every example starts from an empty ledger so the hand-out can be compared as a WHOLE SET rather
// than by membership: "these rows and no others" is what catches a row that should have been
// withheld. interactions references drafts(id) with no ON DELETE, so it goes first.
async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
}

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — queue skip_reason checks skipped';

const KEYS = ['id', 'network', 'kind', 'status', 'target_url', 'body', 'created_at', 'skip_reason'];

const draft = async (status, reason = null, body = 'body') => (await sql(
  `insert into drafts (network, kind, status, body, skip_reason) values ('linkedin', 'comment', $1, $2, $3) returning id`,
  [status, body, reason]))[0].id;

const queue = async (...args) => JSON.parse((await socOk(['queue', ...args])).stdout);

test('soc queue --status skipped shows the stored reason, and null where none is stored (a, b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const withReason = await draft('skipped', 'too salesy for this thread');
  const noReason = await draft('skipped');
  const rows = await queue('--status', 'skipped');
  assert.equal(rows.length, 2);
  const byId = Object.fromEntries(rows.map(r => [String(r.id), r]));
  assert.equal(byId[String(withReason)].skip_reason, 'too salesy for this thread');
  assert.equal(byId[String(noReason)].skip_reason, null);
  for (const r of rows) assert.deepEqual(Object.keys(r), KEYS, 'skip_reason is the new last key; the others keep their order');
});

test('soc queue: a waiting draft shows skip_reason null (b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await draft('waiting');
  const rows = await queue();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].skip_reason, null);
  assert.deepEqual(Object.keys(rows[0]), KEYS);
});

test('soc queue: a reason over 200 characters is cut to exactly 200 and a shorter one is untouched (c)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const long = 'x'.repeat(150) + ' ' + 'y'.repeat(100);
  await draft('skipped', long);
  const exact = 'z'.repeat(200);
  await draft('skipped', exact);
  const rows = await queue('--status', 'skipped');
  assert.equal(rows[0].skip_reason.length, 200);
  assert.equal(rows[0].skip_reason, long.slice(0, 200));
  assert.equal(rows[1].skip_reason, exact);
});

test('soc queue --status all includes the skip_reason key on every row (d)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const s of ['draft', 'waiting', 'approved', 'sent', 'skipped']) await draft(s, s === 'skipped' ? 'no fit' : null);
  const rows = await queue('--status', 'all');
  assert.equal(rows.length, 5);
  for (const r of rows) {
    assert.ok('skip_reason' in r, `row ${r.id} (${r.status}) carries skip_reason`);
    assert.deepEqual(Object.keys(r), KEYS);
    assert.equal(r.skip_reason, r.status === 'skipped' ? 'no fit' : null);
  }
});
