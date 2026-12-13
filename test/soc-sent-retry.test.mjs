// Pins the retry contract of `soc sent` (bin/soc.mjs#commands.sent, scout-244): the IDENTICAL report
// repeated (same --url, same recorded add-on) exits 0 with the existing receipt and `already: true`
// and writes nothing; every other second report on a sent draft stays the exit-3 status refusal.
// Exit 3 on a second report is also the only detector of two add-on instances sending one draft, so
// the url AND the add-on must both match.
//
// Needs a real Postgres (DSN search order: TEST_DATABASE_URL, then the usual local ones); with none
// the tests are skipped honestly. Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_sent_retry_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

const SENT_URL = 'https://linkedin.example/posts/reported-one';
const OTHER_URL = 'https://linkedin.example/posts/reported-two';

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

// Run soc against the scratch database. stdout and stderr are kept apart: which stream a message
// goes to is part of the contract (the refusal is on stderr, the report on stdout).
function soc(args) {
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

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

const draft = async id =>
  (await sql('select id, status, body, approved_at, sent_at, sent_url from drafts where id = $1', [id]))[0];

// What one report wrote, counted per draft so the tests do not see each other's rows: `ledger` has
// no draft_id, and its `topic` is the draft's note or body — distinct per test by construction.
const counts = async (id, topic) => ({
  ledger: Number((await sql('select count(*)::int as n from ledger where topic = $1', [topic]))[0].n),
  interactions: Number(
    (await sql(`select count(*)::int as n from interactions where direction = 'out' and draft_id = $1`, [id]))[0].n),
});

// An approved draft, created the way the console can and then approved with SQL (approving is the
// web surface's job, exactly as test/soc-revise-guard.test.mjs seeds it).
async function approvedDraft(body) {
  const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', body, '--status', 'waiting']);
  assert.equal(r.code, 0, `soc add failed:\n${r.output}`);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  return id;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — retry checks skipped';

const registerAddon = async name => {
  const r = await soc(['addon', '--name', name]);
  assert.equal(r.code, 0, `soc addon failed:\n${r.output}`);
};
const outRow = async id =>
  (await sql(`select id, addon, text from interactions where direction = 'out' and draft_id = $1`, [id]))[0];
const ledgerAddon = async topic => (await sql('select addon from ledger where topic = $1', [topic])).map(r => r.addon);

test('an identical retry of a bare report exits 0 with already: true and the existing receipt, writing nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'retry bare';
    const id = await approvedDraft(body);
    const first = await soc(['sent', String(id), '--url', SENT_URL, '--outcome', 'ok']);
    assert.equal(first.code, 0, first.output);
    const receipt = JSON.parse(first.stdout);
    assert.ok(!('already' in receipt), 'a first report keeps the original receipt shape: no `already` key');
    const before = await draft(id);

    const retry = await soc(['sent', String(id), '--url', SENT_URL, '--outcome', 'ok']);
    assert.equal(retry.code, 0, `the identical retry must exit 0, got ${retry.code}:\n${retry.output}`);
    assert.deepEqual(JSON.parse(retry.stdout), { ...receipt, already: true });
    assert.equal(JSON.parse(retry.stdout).interaction, (await outRow(id)).id, 'the receipt names the existing out-interaction');
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 });
    assert.deepEqual(await draft(id), before, 'sent_at and sent_url are untouched');
  });

test('an identical retry of a named report exits 0 with already: true and leaves the attribution alone',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('retry-a');
    const body = 'retry named';
    const id = await approvedDraft(body);
    const first = await soc(['sent', String(id), '--url', SENT_URL, '--addon', 'retry-a']);
    assert.equal(first.code, 0, first.output);
    const receipt = JSON.parse(first.stdout);
    const before = await draft(id);

    const retry = await soc(['sent', String(id), '--url', SENT_URL, '--addon', 'retry-a']);
    assert.equal(retry.code, 0, retry.output);
    assert.deepEqual(JSON.parse(retry.stdout), { ...receipt, already: true });
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 });
    assert.deepEqual(await draft(id), before);
    assert.equal((await outRow(id)).addon, 'retry-a');
    assert.deepEqual(await ledgerAddon(body), ['retry-a']);
  });

test('a retry with another url is refused with exit 3 naming the status, and writes nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'retry other url';
    const id = await approvedDraft(body);
    assert.equal((await soc(['sent', String(id), '--url', SENT_URL])).code, 0);
    const before = await draft(id);

    const r = await soc(['sent', String(id), '--url', OTHER_URL]);
    assert.equal(r.code, 3, r.output);
    assert.equal(r.stdout, '');
    assert.match(r.stderr, /status "sent", not approved/);
    assert.deepEqual(await draft(id), before);
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 });
  });

test('a retry naming a different add-on is refused with exit 3 and the attribution is not overwritten',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('retry-b1');
    await registerAddon('retry-b2');
    const body = 'retry other addon';
    const id = await approvedDraft(body);
    assert.equal((await soc(['sent', String(id), '--url', SENT_URL, '--addon', 'retry-b1'])).code, 0);

    const r = await soc(['sent', String(id), '--url', SENT_URL, '--addon', 'retry-b2']);
    assert.equal(r.code, 3, r.output);
    assert.match(r.stderr, /not approved/);
    assert.equal((await outRow(id)).addon, 'retry-b1');
    assert.deepEqual(await ledgerAddon(body), ['retry-b1']);
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 });
  });

test('a bare retry after a named report, and a named retry after a bare one, are both refused with exit 3',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('retry-c');
    const namedBody = 'named then bare';
    const namedId = await approvedDraft(namedBody);
    assert.equal((await soc(['sent', String(namedId), '--url', SENT_URL, '--addon', 'retry-c'])).code, 0);
    const bareAfterNamed = await soc(['sent', String(namedId), '--url', SENT_URL]);
    assert.equal(bareAfterNamed.code, 3, bareAfterNamed.output);
    assert.equal((await outRow(namedId)).addon, 'retry-c', 'attribution not cleared');
    assert.deepEqual(await counts(namedId, namedBody), { ledger: 1, interactions: 1 });

    const bareBody = 'bare then named';
    const bareId = await approvedDraft(bareBody);
    assert.equal((await soc(['sent', String(bareId), '--url', SENT_URL])).code, 0);
    const namedAfterBare = await soc(['sent', String(bareId), '--url', SENT_URL, '--addon', 'retry-c']);
    assert.equal(namedAfterBare.code, 3, namedAfterBare.output);
    assert.equal((await outRow(bareId)).addon, null, 'attribution not filled in');
    assert.deepEqual(await counts(bareId, bareBody), { ledger: 1, interactions: 1 });
  });

test('a retry with no --url is refused with exit 3, and a retry on a waiting draft is still refused',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'retry no url';
    const id = await approvedDraft(body);
    assert.equal((await soc(['sent', String(id), '--url', SENT_URL])).code, 0);
    const r = await soc(['sent', String(id)]);
    assert.equal(r.code, 3, r.output);
    assert.match(r.stderr, /not approved/);
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 });

    const w = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', 'still waiting', '--status', 'waiting']);
    const wid = Number(JSON.parse(w.stdout).id);
    const wr = await soc(['sent', String(wid), '--url', SENT_URL]);
    assert.equal(wr.code, 3, wr.output);
    assert.match(wr.stderr, /"waiting"/);
  });

test('an unknown id is still exit 0 with the plain string no such draft', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['sent', '99999999', '--url', SENT_URL]);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout.trim(), 'no such draft');
});
