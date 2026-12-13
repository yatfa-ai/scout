// Pins the atomicity of `soc sent` (bin/soc.mjs#commands.sent): one report is one transaction,
// so a report either lands whole — the drafts update, the ledger row and the out-interaction —
// or leaves the draft exactly as it was, and two concurrent reports of one approved draft record
// the send once.
//
// The regression this suite exists for: sent used to run its guard SELECT and then three separate
// writes through lib/db.mjs's q(), which is `pool.query(...)` — a pooled, auto-committing single
// statement each, with no begin, commit or rollback anywhere in the command. Two consequences.
//
//   * A torn report was unrecoverable. If the ledger INSERT failed, the drafts update had already
//     committed: the row read `sent` with sent_at and sent_url set while the send log had no row
//     and the thread no direction = 'out' interaction for a later `soc inbound --reply-to` to
//     point at. No write site in the project admits a sent draft (`soc sent` and `soc revise` both
//     exit 3, the web routes and web-django/social/queue.py all carry a waiting/approved
//     precondition, and the Django drafts admin is view-only), so the recovery line scout-ext's
//     runner prints after a `SENT BUT NOT RECORDED` failure — `soc sent <id> --url …` — exited 3.
//
//   * The guard read the status in one statement and wrote in another, with nothing locked and no
//     status predicate on the UPDATE (`where id = $1`). Two concurrent reports on one approved
//     draft — the operator's manual `soc sent` racing scout-ext's runner — both passed the JS
//     guard and both inserted a ledger row: `ledger` is a bare bigserial PK with no other unique
//     index, so nothing there dedupes. (`interactions` survived on its deterministic id plus
//     `on conflict (id) do nothing`.)
//
// Nothing in the database enforces either property: drafts.status is a plain CHECK over the five
// legal values with no trigger, and the project's own rule is written down as prose in
// web-django/social/queue.py's module docstring ("A row is never loaded and then saved — that
// would read the status in one statement and write in another"). The transaction in
// commands.sent is the only enforcement point for this path, so it is pinned here.
//
// Runner — built-in node:test, no extra dependencies (the convention of test/soc-cli.test.mjs,
// test/soc-revise-guard.test.mjs and test/import-ledger.test.mjs).
//
// All of it needs a real Postgres: every claim here is about rows and about what two processes do
// to one row, neither of which can be proved from stdout. DSN search order: TEST_DATABASE_URL,
// then the usual local ones; with no live Postgres these tests are skipped honestly.
//
// A failing write is injected with a BEFORE INSERT trigger on the target table that raises — the
// smallest way to fail one statement of the three without touching the command's own code — and
// the trigger is dropped again inside the test that installed it, so the tests do not depend on
// each other's order.
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_sent_atomic_test_${process.pid}`;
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

// Make the next INSERT into `table` fail, and hand back the undo.
async function failInsertsInto(table) {
  const fn = `fail_insert_${table}`;
  await sql(`create or replace function ${fn}() returns trigger language plpgsql as
             $$ begin raise exception 'injected failure: insert into ${table}'; end $$`);
  await sql(`create trigger ${fn} before insert on ${table} for each row execute function ${fn}()`);
  return async () => {
    await sql(`drop trigger if exists ${fn} on ${table}`);
    await sql(`drop function if exists ${fn}()`);
  };
}

// True once some backend in the scratch database is waiting on a lock — how the race test knows the
// second reporter has reached the draft row before the first one commits. pg_stat_activity shows
// other sessions' wait state to a superuser (which every DSN probed above connects as) and only the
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
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — atomicity checks skipped';

test('a report whose ledger INSERT fails leaves the draft approved with no send record, and the same command then succeeds on re-run',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'ledger insert fails';
    const id = await approvedDraft(body);
    const before = await draft(id);
    const undo = await failInsertsInto('ledger');

    try {
      const torn = await soc(['sent', String(id), '--url', SENT_URL]);
      assert.notEqual(torn.code, 0, `a failed report must not exit 0:\n${torn.output}`);

      assert.deepEqual(await draft(id), before,
        'the drafts update must roll back with the failed ledger INSERT: the row stays approved, sent_at and sent_url unset');
      assert.deepEqual(await counts(id, body), { ledger: 0, interactions: 0 },
        'a rolled-back report leaves no ledger row and no out-interaction');
    } finally {
      await undo();
    }

    // This is the line scout-ext's runner prints for the operator after a failed markSent. It used
    // to exit 3, because the torn report had already committed the draft as sent.
    const rerun = await soc(['sent', String(id), '--url', SENT_URL]);
    assert.equal(rerun.code, 0, `the recovery re-run must succeed, got ${rerun.code}:\n${rerun.output}`);
    assert.equal(JSON.parse(rerun.stdout).status, 'sent');

    assert.equal((await draft(id)).status, 'sent');
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 },
      'the successful re-run writes exactly one ledger row and one out-interaction');
  });

test('a report whose interactions INSERT fails rolls back the drafts update and the ledger row with it',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'interactions insert fails';
    const id = await approvedDraft(body);
    const before = await draft(id);
    const undo = await failInsertsInto('interactions');

    try {
      const torn = await soc(['sent', String(id), '--url', SENT_URL]);
      assert.notEqual(torn.code, 0, `a failed report must not exit 0:\n${torn.output}`);

      assert.deepEqual(await draft(id), before, 'the row stays approved when the third write fails');
      assert.deepEqual(await counts(id, body), { ledger: 0, interactions: 0 },
        'the ledger row written earlier in the same report must roll back too: no send is half-logged');
    } finally {
      await undo();
    }
  });

test('a report blocked by another reporter re-reads the draft after it commits: it is refused with exit 3 and writes no ledger row',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'a reporter that lost the race';
    const id = await approvedDraft(body);

    // The race, made deterministic. `other` plays the reporter that wins — scout-ext's runner, say,
    // while the operator runs `soc sent` by hand — holding the draft in an uncommitted send. `soc
    // sent` is then started and waits on that row lock, and only once it is demonstrably waiting
    // does the winner commit. So the guard's read is forced to the far side of another reporter's
    // commit, which is the interleaving the two-process test below cannot be made to produce
    // reliably. Without `for update` the guard reads the still-committed `approved`, passes, and its
    // own UPDATE lands on top of the winner's: a second ledger row for one approval.
    const other = await connectOnce(dbUrl);
    let soIsRefused;
    try {
      await other.query('begin');
      await other.query(`update drafts set status = 'sent', sent_at = now(), sent_url = $2 where id = $1`,
        [id, 'https://linkedin.example/posts/the-winner']);

      soIsRefused = soc(['sent', String(id), '--url', SENT_URL]);
      // Best effort by design: the wait is observable to a login that can read other sessions' wait
      // state (every DSN probed above connects as a superuser), and on a restricted login this
      // times out and the race degrades to the same timing-dependent check as the test below —
      // rather than failing on a question about Postgres privileges.
      await waitForLockWaiter();

      await other.query('commit');
    } finally {
      await other.end();
    }

    const r = await soIsRefused;
    assert.equal(r.code, 3, `the losing report must be refused with exit 3, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(r.stderr, /not approved/,
      'the refusal must name the status the draft is actually in by the time the guard writes');

    assert.deepEqual(await counts(id, body), { ledger: 0, interactions: 0 },
      'one approval is one send: the losing report must add no ledger row (ledger has no unique index to dedupe on)');
  });

test('two identical reports started at once record the send once: one gets the receipt, the other the same receipt marked already',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const body = 'two reporters at once';
    const id = await approvedDraft(body);

    // End to end, with two real processes — the operator's manual `soc sent` against scout-ext's
    // runner. Which of the two reaches the row first is up to the scheduler, and so is whether they
    // overlap at all: this asserts the outcome rather than the interleaving, and the test above is
    // the one that pins the guard against a commit landing between its read and its write. Both
    // reports are IDENTICAL (same url, bare), so the loser is not refused: it re-reads `sent` after
    // the winner commits and answers the winner's receipt with `already: true` (scout-244). The
    // different-url loser is the test above, and stays exit 3.
    const [a, b] = await Promise.all([
      soc(['sent', String(id), '--url', SENT_URL]),
      soc(['sent', String(id), '--url', SENT_URL]),
    ]);

    assert.deepEqual([a.code, b.code], [0, 0],
      `both identical reports must exit 0, got ${a.code}/${b.code}:\n${a.output}\n---\n${b.output}`);
    const receipts = [JSON.parse(a.stdout), JSON.parse(b.stdout)];
    const firsts = receipts.filter(r => !('already' in r));
    const repeats = receipts.filter(r => r.already === true);
    assert.equal(firsts.length, 1, 'exactly one report is the first report, with no `already` key');
    assert.equal(repeats.length, 1, 'exactly one report is the repeat, with already: true');
    assert.deepEqual(repeats[0], { ...firsts[0], already: true }, 'the repeat carries the first report\'s receipt');

    assert.equal((await draft(id)).status, 'sent');
    assert.deepEqual(await counts(id, body), { ledger: 1, interactions: 1 },
      'one approval is one send: a second ledger row would double-count it');
  });
