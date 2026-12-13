// Pins the retry contract of `soc failed` (bin/soc.mjs#commands.failed, scout-250): the IDENTICAL
// report repeated (same --reason compared exactly, same recorded add-on) exits 0 with
// `{id, status: 'waiting', already: true}` and writes nothing (failed_at is not refreshed); every other
// non-approved case stays the exit-3 status refusal.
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

const SCRATCH_DB = `scout_soc_failed_retry_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

const REASON = 'the browser session had expired';
const OTHER_REASON = 'the network call timed out';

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
  (await sql('select id, status, body, approved_at, sent_at, sent_url, fail_reason, failed_at, fail_addon from drafts where id = $1', [id]))[0];
// failed_at as text so "byte-equal" is literal, not a Date comparison at millisecond precision.
const failedAtText = async id => (await sql('select failed_at::text as t from drafts where id = $1', [id]))[0].t;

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
const noLedgerOrInteractions = async id => {
  assert.equal(Number((await sql('select count(*)::int as n from interactions where draft_id = $1', [id]))[0].n), 0);
};

test('an identical retry of a bare failure report exits 0 with already: true and writes nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const id = await approvedDraft('failed retry bare');
    const first = await soc(['failed', String(id), '--reason', REASON]);
    assert.equal(first.code, 0, first.output);
    assert.deepEqual(JSON.parse(first.stdout), { id, status: 'waiting' }, 'a first report keeps the original receipt: no `already` key');
    const before = await draft(id);
    const beforeAt = await failedAtText(id);

    const retry = await soc(['failed', String(id), '--reason', REASON]);
    assert.equal(retry.code, 0, `the identical retry must exit 0, got ${retry.code}:\n${retry.output}`);
    assert.deepEqual(JSON.parse(retry.stdout), { id, status: 'waiting', already: true });
    assert.deepEqual(await draft(id), before, 'fail_reason, failed_at, fail_addon, status and approved_at are untouched');
    assert.equal(await failedAtText(id), beforeAt, 'failed_at is byte-equal: a retry does not refresh it');
    assert.equal(before.fail_addon, null);
    await noLedgerOrInteractions(id);
  });

test('an identical retry of a named failure report exits 0 with already: true and leaves the attribution alone',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('fretry-a');
    const id = await approvedDraft('failed retry named');
    assert.equal((await soc(['failed', String(id), '--reason', REASON, '--addon', 'fretry-a'])).code, 0);
    const before = await draft(id);
    const beforeAt = await failedAtText(id);

    const retry = await soc(['failed', String(id), '--reason', REASON, '--addon', 'fretry-a']);
    assert.equal(retry.code, 0, retry.output);
    assert.deepEqual(JSON.parse(retry.stdout), { id, status: 'waiting', already: true });
    assert.deepEqual(await draft(id), before);
    assert.equal(await failedAtText(id), beforeAt);
    assert.equal(before.fail_addon, 'fretry-a');
  });

test('a retry with a different reason is refused with exit 3 and nothing changes',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const id = await approvedDraft('failed retry other reason');
    assert.equal((await soc(['failed', String(id), '--reason', REASON])).code, 0);
    const before = await draft(id);
    const beforeAt = await failedAtText(id);

    for (const reason of [OTHER_REASON, REASON + ' ', ' ' + REASON, REASON.toUpperCase()]) {
      const r = await soc(['failed', String(id), '--reason', reason]);
      assert.equal(r.code, 3, `reason ${JSON.stringify(reason)}: ${r.output}`);
      assert.equal(r.stdout, '');
      assert.match(r.stderr, /status "waiting", not approved/);
    }
    assert.deepEqual(await draft(id), before, 'reason matching is exact: no trimming, no case folding');
    assert.equal(await failedAtText(id), beforeAt);
  });

test('a retry naming a different add-on is refused with exit 3 and the attribution is not overwritten',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('fretry-b1');
    await registerAddon('fretry-b2');
    const id = await approvedDraft('failed retry other addon');
    assert.equal((await soc(['failed', String(id), '--reason', REASON, '--addon', 'fretry-b1'])).code, 0);
    const before = await draft(id);
    const beforeAt = await failedAtText(id);

    const r = await soc(['failed', String(id), '--reason', REASON, '--addon', 'fretry-b2']);
    assert.equal(r.code, 3, r.output);
    assert.match(r.stderr, /not approved/);
    assert.deepEqual(await draft(id), before);
    assert.equal(await failedAtText(id), beforeAt);
    assert.equal(before.fail_addon, 'fretry-b1');
  });

test('a bare retry after a named report, and a named retry after a bare one, are both refused with exit 3',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await registerAddon('fretry-c');
    const namedId = await approvedDraft('failed named then bare');
    assert.equal((await soc(['failed', String(namedId), '--reason', REASON, '--addon', 'fretry-c'])).code, 0);
    const namedBefore = await draft(namedId);
    const bareAfterNamed = await soc(['failed', String(namedId), '--reason', REASON]);
    assert.equal(bareAfterNamed.code, 3, bareAfterNamed.output);
    assert.deepEqual(await draft(namedId), namedBefore, 'attribution not cleared');

    const bareId = await approvedDraft('failed bare then named');
    assert.equal((await soc(['failed', String(bareId), '--reason', REASON])).code, 0);
    const bareBefore = await draft(bareId);
    const namedAfterBare = await soc(['failed', String(bareId), '--reason', REASON, '--addon', 'fretry-c']);
    assert.equal(namedAfterBare.code, 3, namedAfterBare.output);
    assert.deepEqual(await draft(bareId), bareBefore, 'attribution not filled in');
  });

test('a retry with no --reason is the exit-3 status refusal (not exit 2), and a trailing --addon matches nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const id = await approvedDraft('failed retry no reason');
    assert.equal((await soc(['failed', String(id), '--reason', REASON])).code, 0);
    const before = await draft(id);
    const r = await soc(['failed', String(id)]);
    assert.equal(r.code, 3, r.output);
    assert.match(r.stderr, /not approved/);
    const trailing = await soc(['failed', String(id), '--reason', REASON, '--addon']);
    assert.equal(trailing.code, 3, trailing.output);
    assert.deepEqual(await draft(id), before);
  });

test('a waiting draft with no failure recorded, a sent draft and a skipped draft are still refused with exit 3',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const w = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', 'failed never reported', '--status', 'waiting']);
    const wid = Number(JSON.parse(w.stdout).id);
    const wr = await soc(['failed', String(wid), '--reason', REASON]);
    assert.equal(wr.code, 3, wr.output);
    assert.match(wr.stderr, /"waiting"/);
    assert.equal((await draft(wid)).fail_reason, null);

    // A waiting draft whose reason is NULL-equal must not match either: no --reason, no failure recorded.
    const wr2 = await soc(['failed', String(wid)]);
    assert.equal(wr2.code, 3, wr2.output);

    for (const status of ['sent', 'skipped']) {
      const id = await approvedDraft(`failed retry on ${status}`);
      await sql(
        `update drafts set status = $2, approved_at = null, fail_reason = $3, failed_at = now() where id = $1`,
        [id, status, REASON]);
      const r = await soc(['failed', String(id), '--reason', REASON]);
      assert.equal(r.code, 3, `${status}: ${r.output}`);
      assert.match(r.stderr, new RegExp(`status "${status}", not approved`));
      assert.equal((await draft(id)).status, status);
    }
  });

test('after a human re-approves the draft, the next report is a new failure and refreshes the trio',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const id = await approvedDraft('failed re-approved');
    assert.equal((await soc(['failed', String(id), '--reason', REASON])).code, 0);
    const firstAt = await failedAtText(id);
    await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
    const r = await soc(['failed', String(id), '--reason', REASON]);
    assert.equal(r.code, 0, r.output);
    assert.deepEqual(JSON.parse(r.stdout), { id, status: 'waiting' }, 'the approved path is unchanged: no `already` key');
    assert.notEqual(await failedAtText(id), firstAt, 'a new failure stamps failed_at again');
  });

test('an unknown id is still exit 0 with the plain string no such draft', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['failed', '99999999', '--reason', REASON]);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stdout.trim(), 'no such draft');
});
