// Pins `soc failed <id> --reason "..."` (bin/soc.mjs#commands.failed): the third report an add-on
// must be able to make, beside `sent` (done) and `inbound` (reply received).
//
// What it is for, and the one thing it must never be used for. An add-on that tried to send an
// approved draft and failed used to have nowhere to put that: the draft stayed `approved`, so
// `soc approved` kept offering it, both approval screens kept reading "the agent will send it", and
// the reason lived only in the add-on's own state file. `soc failed` hands the draft back to the
// approver — `status = 'waiting'`, `approved_at = null`, the same pair `soc revise` and both edit
// routes already write — with the reason and a stamp on the row. A send that DID go out and whose
// report failed is a different event with a different recovery (`soc sent <id> --url …`): returning
// such a draft to `waiting` would re-offer a message that is already published, which is why the
// command's refusal and its help line both say "a send attempt that did not go out".
//
// Five properties are pinned here, none of them provable from stdout:
//
//   * the schema. `schema.sql` is the only way the schema changes and `soc migrate` applies the
//     whole file, so both ALTERs must be safe on a database that already holds rows.
//   * the write. One `update` and nothing else: no `ledger` row (that table is the send log, one
//     row per publication) and no `interactions` row, because nothing went out. The draft leaves
//     `soc approved`.
//   * the guard. Any status other than `approved` is refused with exit 3 and the row is untouched;
//     a missing `--reason` refuses and the row is untouched too, even though `need()` exits the
//     process from inside the open transaction (the dropped connection is rolled back by the
//     server).
//   * atomicity, the guarantee scout-101 asked of a report (there, for `sent`). The report runs in
//     one transaction on one connection, so a failing write leaves the draft exactly as it was, and
//     the `for update` guard re-reads a status another writer committed instead of resurrecting a
//     draft that has since been sent or skipped.
//   * the restore half. `bin/import.mjs`'s `draftCols` is an explicit column list, so a new drafts
//     column is carried out by `soc export` (which is `select *`) and silently dropped on restore
//     with exit 0 — the project's own recurring defect (scout-20/34 ledger, scout-57/62 drafts,
//     scout-14/61 leads, campaigns/`drafts.campaign_id`). The round trip is asserted here.
//
// Nothing in the database enforces any of it: `drafts.status` is a plain CHECK over the five legal
// values with no trigger, and `fail_reason`/`failed_at` are nullable columns with no default.
// commands.failed is the only enforcement point for this path.
//
// Runner — built-in node:test, no extra dependencies (the convention of test/soc-cli.test.mjs,
// test/soc-sent-atomic.test.mjs and test/import-ledger.test.mjs). A real Postgres is needed: every
// claim is about rows. DSN search order: TEST_DATABASE_URL, then the usual local ones; with no live
// Postgres these tests are skipped honestly.
//
// A failing write is injected with a BEFORE UPDATE trigger on `drafts` that raises, and the trigger
// is dropped again inside the test that installed it, so the tests do not depend on each other's
// order.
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

// The export directory is temporary: the round-trip test never touches ./data.
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-failed-report-'));

const SCRATCH_DB = `scout_soc_failed_report_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

const REASON = 'cdp: timeout waiting for the composer to open';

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

// Run a CLI (soc/import) against the scratch database. stdout and stderr are kept apart: which
// stream a message goes to is part of the contract (the refusal is on stderr, the report on stdout).
function runCli(script, args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, SCOUT_DATA_DIR: seedDir },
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

const draft = async id => (await sql(
  `select id, status, body, approved_at, sent_at, sent_url, skip_reason, fail_reason, failed_at
     from drafts where id = $1`, [id]))[0];

// What a report wrote elsewhere, counted per draft so the tests do not see each other's rows:
// `ledger` has no draft_id, and its `topic` is the draft's note or body — distinct per test by
// construction. A failure report must add to neither.
const counts = async (id, topic) => ({
  ledger: Number((await sql('select count(*)::int as n from ledger where topic = $1', [topic]))[0].n),
  interactions: Number(
    (await sql('select count(*)::int as n from interactions where draft_id = $1', [id]))[0].n),
});

// A draft in `status`, created the way the console can and then moved with SQL (approving is the
// web surface's job, exactly as test/soc-sent-atomic.test.mjs seeds it).
async function draftInStatus(body, status) {
  const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--note', body,
    '--body', body, '--status', 'waiting']);
  assert.equal(r.code, 0, `soc add failed:\n${r.output}`);
  const id = Number(JSON.parse(r.stdout).id);
  if (status === 'approved') {
    await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  } else if (status === 'sent') {
    await sql(`update drafts set status = 'sent', sent_at = now(), sent_url = $2 where id = $1`,
      [id, 'https://linkedin.example/posts/already-out']);
  } else if (status === 'skipped') {
    await sql(`update drafts set status = 'skipped', skip_reason = 'not now' where id = $1`, [id]);
  } else if (status !== 'waiting') {
    throw new Error(`the seed does not know the status ${status}`);
  }
  return id;
}

// Make the next UPDATE of `drafts` fail, and hand back the undo.
async function failUpdatesOfDrafts() {
  await sql(`create or replace function fail_update_drafts() returns trigger language plpgsql as
             $$ begin raise exception 'injected failure: update drafts'; end $$`);
  await sql(`create trigger fail_update_drafts before update on drafts
             for each row execute function fail_update_drafts()`);
  return async () => {
    await sql('drop trigger if exists fail_update_drafts on drafts');
    await sql('drop function if exists fail_update_drafts()');
  };
}

// True once some backend in the scratch database is waiting on a lock — how the race test knows the
// reporter has reached the draft row before the other writer commits. pg_stat_activity shows other
// sessions' wait state to a superuser (which every DSN probed above connects as) and only the
// caller's own rows otherwise, so a restricted login makes this time out: the race then runs with
// whatever interleaving it gets rather than failing a check about Postgres privileges.
async function waitForLockWaiter(timeoutMs = 10_000) {
  const deadline = Date.now() + timeoutMs;
  while (Date.now() < deadline) {
    const n = Number((await sql(`select count(*)::int as n from pg_stat_activity
                                   where datname = current_database() and wait_event_type = 'Lock'`))[0].n);
    if (n > 0) return true;
    await new Promise(r => setTimeout(r, 100));
  }
  return false;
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
  fs.rmSync(seedDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — failure-report checks skipped';

test('running the schema twice adds fail_reason and failed_at and leaves an existing draft byte-identical',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `schema.sql` is the only way the schema changes, and `soc migrate` applies the whole file, so
    // the two ALTERs must be safe on a database that already holds rows — the only guard against
    // the second migrate of the day being the one that breaks production.
    const id = await draftInStatus('migrate is idempotent', 'waiting');
    const before = await sql('select * from drafts where id = $1', [id]);

    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);

    assert.deepEqual(await sql('select * from drafts where id = $1', [id]), before,
      'a repeated migrate must leave every existing draft exactly as it was');

    const cols = await sql(`select column_name, is_nullable, column_default, data_type
                              from information_schema.columns
                             where table_name = 'drafts' and column_name in ('fail_reason', 'failed_at')
                             order by column_name`);
    assert.deepEqual(cols, [
      { column_name: 'fail_reason', is_nullable: 'YES', column_default: null, data_type: 'text' },
      { column_name: 'failed_at', is_nullable: 'YES', column_default: null, data_type: 'timestamp with time zone' },
    ], 'both columns must exist, nullable and with no default: an adoption, not a replacement');
  });

test('an approved draft reporting a failed attempt goes back to waiting with the reason, and writes no ledger row and no interaction',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'a send attempt that did not go out';
    const id = await draftInStatus(body, 'approved');

    const r = await soc(['failed', String(id), '--reason', REASON]);
    assert.equal(r.code, 0, `the report must succeed, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '', 'a successful report prints nothing on stderr');
    assert.deepEqual(JSON.parse(r.stdout), { id, status: 'waiting' });

    const d = await draft(id);
    assert.equal(d.status, 'waiting', 'the draft must go back to the approver');
    assert.equal(d.approved_at, null, 'the approval must be cleared: the add-on loses it until a human grants it again');
    assert.equal(d.fail_reason, REASON, 'the reason must land on the draft, not only in the add-on state file');
    assert.ok(d.failed_at instanceof Date, `failed_at must be stamped, got ${d.failed_at}`);
    assert.equal(d.sent_at, null, 'nothing went out: sent_at stays unset');
    assert.equal(d.sent_url, null, 'nothing went out: sent_url stays unset');
    assert.equal(d.skip_reason, null,
      'a failed attempt is not the approver declining: skip_reason is not this command to write');

    assert.deepEqual(await counts(id, body), { ledger: 0, interactions: 0 },
      'nothing went out, so the send log gets no row and the thread no interaction');

    const approved = await soc(['approved']);
    assert.equal(approved.code, 0, `soc approved failed:\n${approved.output}`);
    assert.ok(!JSON.parse(approved.stdout).some(row => Number(row.id) === id),
      'soc approved must stop offering a draft whose send attempt failed');
  });

for (const status of ['waiting', 'sent', 'skipped']) {
  test(`a ${status} draft is refused with exit 3 and left unchanged: there is no send attempt to report`,
    { timeout: 60_000 }, async t => {
      if (!dbUrl) return t.skip(dbNeeded);
      const id = await draftInStatus(`report refused on ${status}`, status);
      const before = await draft(id);

      const r = await soc(['failed', String(id), '--reason', REASON]);
      assert.equal(r.code, 3, `the report must be refused with exit 3, got ${r.code}:\n${r.output}`);
      assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
      assert.match(r.stderr, new RegExp(`draft ${id} has status "${status}", not approved`),
        'the refusal must name the status the draft is actually in');
      assert.match(r.stderr, /no send attempt to report as failed/,
        'the refusal must say what is missing, so the wording separates this verb from soc sent');

      assert.deepEqual(await draft(id), before, 'a refused report must change nothing');
    });
}

test('a report without --reason refuses with exit 2 and leaves the approved draft untouched',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const id = await draftInStatus('reason is required', 'approved');
    const before = await draft(id);

    const r = await soc(['failed', String(id)]);
    assert.equal(r.code, 2, `a missing --reason must refuse with exit 2, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(r.stderr, /^required: --reason/,
      'the refusal must name the missing flag, like every other usage refusal in soc');

    // need() exits the process from inside the open transaction; the server rolls the dropped
    // connection back, so a draft is never left half-reported for want of a flag.
    assert.deepEqual(await draft(id), before, 'the draft must be exactly as it was');
  });

test('a report naming no draft says so on stdout and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['failed', '999999', '--reason', REASON]);
  assert.equal(r.code, 0, `an absent draft is reported, not an error, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout.trim(), 'no such draft');
  assert.equal(r.stderr, '');
});

test('a report whose write fails leaves the draft approved, and the same command then succeeds on re-run',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'the write fails';
    const id = await draftInStatus(body, 'approved');
    const before = await draft(id);
    const undo = await failUpdatesOfDrafts();

    try {
      const torn = await soc(['failed', String(id), '--reason', REASON]);
      assert.notEqual(torn.code, 0, `a failed report must not exit 0:\n${torn.output}`);
      assert.deepEqual(await draft(id), before,
        'the report rolls back whole: the draft stays approved with no reason and no stamp');
    } finally {
      await undo();
    }

    const rerun = await soc(['failed', String(id), '--reason', REASON]);
    assert.equal(rerun.code, 0, `the re-run must succeed, got ${rerun.code}:\n${rerun.output}`);
    assert.equal((await draft(id)).status, 'waiting');
    assert.deepEqual(await counts(id, body), { ledger: 0, interactions: 0 });
  });

test('a report blocked by another writer re-reads the draft after it commits: it is refused with exit 3',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'a reporter that lost the race';
    const id = await draftInStatus(body, 'approved');

    // The race, made deterministic. `other` plays the writer that wins — the operator's own `soc
    // sent` for a send that did go out, say, while the add-on reports a failure — holding the draft
    // in an uncommitted send. `soc failed` is then started and waits on that row lock, and only
    // once it is demonstrably waiting does the winner commit. So the guard's read is forced to the
    // far side of another writer's commit. Without `for update` the guard would read the still
    // committed `approved`, pass, and hand a draft that is already published back to `waiting`.
    const other = await connectOnce(dbUrl);
    let reportIsRefused;
    try {
      await other.query('begin');
      await other.query(`update drafts set status = 'sent', sent_at = now(), sent_url = $2 where id = $1`,
        [id, 'https://linkedin.example/posts/the-winner']);

      reportIsRefused = soc(['failed', String(id), '--reason', REASON]);
      // Best effort by design: the wait is observable to a login that can read other sessions' wait
      // state (every DSN probed above connects as a superuser), and on a restricted login this
      // times out and the race runs with whatever interleaving it gets — rather than failing on a
      // question about Postgres privileges.
      await waitForLockWaiter();

      await other.query('commit');
    } finally {
      await other.end();
    }

    const r = await reportIsRefused;
    assert.equal(r.code, 3, `the losing report must be refused with exit 3, got ${r.code}:\n${r.output}`);
    assert.match(r.stderr, /not approved/,
      'the refusal must name the status the draft is actually in by the time the guard writes');

    const d = await draft(id);
    assert.equal(d.status, 'sent', 'a published draft must not be handed back to the approver');
    assert.equal(d.fail_reason, null, 'and must not acquire a failure reason');
  });

test('export -> clean database -> import restores fail_reason and failed_at', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // `soc export` is `select *`, so a new drafts column rides out for free; `bin/import.mjs` inserts
  // an explicit column list, so one missing from `draftCols` is restored as NULL with exit 0 and no
  // warning. Both halves of the column ship together or not at all.
  const id = await draftInStatus('a failure that survives a restore', 'approved');
  const reported = await soc(['failed', String(id), '--reason', REASON]);
  assert.equal(reported.code, 0, `soc failed failed:\n${reported.output}`);

  const snap = () => sql('select id, status, approved_at, fail_reason, failed_at from drafts order by id');
  const before = await snap();
  assert.ok(before.some(r => Number(r.id) === id && r.fail_reason === REASON), 'the seed wrote no reason');

  const exported = await soc(['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  const dumped = fs.readFileSync(path.join(seedDir, 'drafts.jsonl'), 'utf8')
    .trim().split('\n').map(l => JSON.parse(l)).find(r => Number(r.id) === id);
  assert.equal(dumped.fail_reason, REASON, 'soc export did not carry fail_reason out');
  assert.ok(dumped.failed_at, 'soc export did not carry failed_at out');

  await sql('truncate people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
  const imported = await runCli(importPath, ['--dir', seedDir]);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);

  assert.deepEqual(await snap(), before,
    'the restored drafts differ from the exported ones: a column missing from draftCols comes back NULL');
});
