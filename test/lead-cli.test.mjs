// Pins the operator contract of bin/lead.mjs — the lead funnel console: the
// `add` command binds the VALUE of --person (not the flag name), a missing
// --person is refused before any SQL runs, every failure prints the
// "error: <message>" line with a non-zero exit instead of an unhandled
// rejection stack, and `list` / `stage` / the upsert leg keep their behaviour.
//
// The `deferred` stage pins: `stage --stage deferred --until YYYY-MM-DD` stores the due-back
// date in the same write, a bad --until (wrong stage, not a date, an impossible calendar day)
// is refused before any SQL runs, and the DATABASE clears the date when the stage moves on —
// the trigger runs before the row's CHECKs, so the move never hits leads_deferred_until_check.
//
// The first property is the regression this suite exists for: `add` used to
// pass the literal string '--person' to the INSERT, so every lead insert
// violated the people foreign key and the lead funnel had no working creation
// path at all. The stored row is read back from the database instead of being
// trusted from stdout: what the funnel is for is the row, and the foreign key
// that made the old bug loud is a database-level backstop rather than a
// guarantee of this CLI — without it the literal would have been stored
// quietly.
//
// Runner — built-in node:test, no extra dependencies (the convention of
// test/soc-cli.test.mjs and test/import-ledger.test.mjs).
//
// Two harnesses, deliberately:
//   * the usage refusals run with a dummy DATABASE_URL (env wins over .env in
//     lib/db.mjs#loadEnv, so no developer .env is read). The dummy DSN is
//     deterministic in all worlds — no database yields ECONNREFUSED, a live one
//     rejects the `dummy` login — so a command that reached the database could
//     not produce these clean refusals; that is what pins «before any SQL».
//   * the funnel behaviour needs a real Postgres: a lead row that exists cannot
//     be proved without one. DSN search order: TEST_DATABASE_URL, then the
//     usual local ones; with no live Postgres those tests are skipped honestly.
//
// The funnel tests share one scratch database and run in file order (add ->
// list -> upsert -> stage -> refusals -> deferred -> migrate), so each reads
// the state the previous one left; the scratch database is created in before() and dropped in after().
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const leadPath = path.join(repoRoot, 'bin', 'lead.mjs');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const PERSON_ID = 'p-lead-test';
const MISSING_PERSON_ID = 'p-does-not-exist';

// --- usage refusals: no database -------------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' };

const leadWithoutDb = (...args) =>
  spawnSync(process.execPath, [leadPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

test('bare invocation prints the usage line on stdout and exits 0', () => {
  const r = leadWithoutDb();
  assert.equal(r.status, 0);
  assert.equal(r.stderr.toString(), '');
  const usage = r.stdout.toString();
  for (const name of ['list', 'add', 'stage', '--person']) {
    assert.ok(usage.includes(name), `usage should mention ${name}`);
  }
});

test('add without --person refuses with "error: required: --person" on stderr and exits non-zero without reaching the database', () => {
  const r = leadWithoutDb('add', '--stage', 'talking');
  assert.notEqual(r.status, 0, 'a usage refusal must not exit 0');
  assert.equal(r.stderr.toString(), 'error: required: --person\n');
  assert.equal(r.stdout.toString(), '');
});

test('stage without an id refuses with "error: required: lead id" on stderr and exits non-zero without reaching the database', () => {
  const r = leadWithoutDb('stage');
  assert.notEqual(r.status, 0, 'a usage refusal must not exit 0');
  assert.equal(r.stderr.toString(), 'error: required: lead id\n');
  assert.equal(r.stdout.toString(), '');
});

// --- funnel behaviour: real Postgres ---------------------------------------

const SCRATCH_DB = `scout_lead_cli_test_${process.pid}`;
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

// Run a CLI (lead/soc) against the scratch database. stdout and stderr are kept
// apart: which stream a message goes to is part of the contract above.
function runCli(script, args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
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

const lead = args => runCli(leadPath, args);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

const leadRows = () => sql('select id, person, stage, pain, next_step from leads order by id');

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;

  adminClient = await connectOnce(adminUrl);
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();

  const migrated = await runCli(socPath, ['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);

  // leads.person references people(id), so the funnel needs a contact first.
  const seeded = await runCli(socPath,
    ['person', '--id', PERSON_ID, '--name', 'Test', '--network', 'linkedin', '--segment', 'founder']);
  assert.equal(seeded.code, 0, `soc person failed:\n${seeded.output}`);
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — funnel checks skipped';

test('add stores the --person flag VALUE, not the literal flag name', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await lead(['add', '--person', PERSON_ID, '--stage', 'talking', '--pain', 'too expensive', '--next', 'write']);
  assert.equal(r.code, 0, `lead add failed:\n${r.output}`);

  const rows = await leadRows();
  assert.equal(rows.length, 1, 'add should have inserted exactly one lead');
  assert.equal(rows[0].person, PERSON_ID,
    `the lead must point at the person given on the command line, got ${JSON.stringify(rows[0].person)}`);
  assert.equal(rows[0].stage, 'talking');
  assert.equal(rows[0].pain, 'too expensive');
  assert.equal(rows[0].next_step, 'write');
  assert.equal(JSON.parse(r.stdout).person, PERSON_ID, 'the printed row should name the same person');
});

test('list shows the stored lead with its stage and the person it belongs to', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await lead(['list']);
  assert.equal(r.code, 0, `lead list failed:\n${r.output}`);
  const listed = JSON.parse(r.stdout);
  assert.equal(listed.length, 1);
  assert.equal(listed[0].stage, 'talking');
  assert.equal(listed[0].name, 'Test', 'list joins people, so the contact name should come back');
  assert.equal(listed[0].network, 'linkedin', 'network keeps printing people.network');
  assert.deepEqual(listed[0].channels, ['linkedin'], 'a person with no contact points is reached on their network alone');
});

test('list gives a person with two contact points one row whose channels are network plus contact points, sorted', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into contact_points (person, channel, address, status) values
             ($1, 'linkedin', 'https://linkedin.example/in/test', 'active'),
             ($1, 'email', 'test@example.com', 'bounced')`, [PERSON_ID]);
  try {
    const r = await lead(['list']);
    assert.equal(r.code, 0, `lead list failed:\n${r.output}`);
    const listed = JSON.parse(r.stdout);
    assert.equal(listed.length, 1, 'several contact points must not multiply the lead row');
    assert.equal(listed[0].network, 'linkedin', 'network still prints people.network alone');
    assert.deepEqual(listed[0].channels, ['email', 'linkedin'],
      'channels is the distinct sorted union of network and contact-point channels, any status');
  } finally {
    await sql('delete from contact_points where person = $1', [PERSON_ID]);
  }
});

test('add for the same person updates the existing lead instead of inserting a second one (upsert)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await lead(['add', '--person', PERSON_ID, '--stage', 'connected']);
  assert.equal(r.code, 0, `lead add failed:\n${r.output}`);

  const rows = await leadRows();
  assert.equal(rows.length, 1, 'leads.person is unique: the second add must not insert a row');
  assert.equal(rows[0].stage, 'connected', 'the second add should move the stage');
  assert.equal(rows[0].pain, 'too expensive', 'omitted --pain must keep the stored value');
});

test('stage moves the lead to another stage', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [existing] = await leadRows();
  const r = await lead(['stage', String(existing.id), '--stage', 'client']);
  assert.equal(r.code, 0, `lead stage failed:\n${r.output}`);
  assert.equal(JSON.parse(r.stdout).stage, 'client');

  const rows = await leadRows();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].stage, 'client');
});

test('add without --person touches no rows on a live database', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await leadRows();
  const r = await lead(['add', '--stage', 'talking']);
  assert.notEqual(r.code, 0, 'a usage refusal must not exit 0');
  assert.equal(r.stderr, 'error: required: --person\n');
  assert.deepEqual(await leadRows(), before, 'the refused add must not change the leads table');
});

test('add for an unknown person prints one clean "error:" line (no stack) and inserts nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await leadRows();
  const r = await lead(['add', '--person', MISSING_PERSON_ID, '--stage', 'talking']);
  assert.notEqual(r.code, 0, 'a foreign-key failure must not exit 0');
  assert.match(r.stderr, /^error: .*leads_person_fkey/m,
    `the foreign-key failure should be reported as an "error:" line, got:\n${r.stderr}`);
  assert.doesNotMatch(r.stderr, /^\s+at /m, 'the failure must not print a stack trace');
  assert.doesNotMatch(r.stderr, /unhandled|UnhandledPromiseRejection/i,
    'the failure must be caught, not surface as an unhandled rejection');
  assert.deepEqual(await leadRows(), before, 'the failed add must not change the leads table');
});

// --- `invited` stage and leads.stage_at (database-set) -----------------------

const INVITE_PERSON = 'p-invite-test';
const LONG_AGO = '2020-01-02T03:04:05Z';
const stageAt = async id => (await sql('select stage_at, extract(epoch from stage_at) as epoch from leads where id = $1', [id]))[0];

test('add --stage invited and stage <id> --stage invited both reach the invited stage; list shows it with its stage_at', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const seeded = await runCli(socPath, ['person', '--id', INVITE_PERSON, '--name', 'Invitee', '--network', 'linkedin', '--segment', 'founder']);
  assert.equal(seeded.code, 0, `soc person failed:\n${seeded.output}`);

  const added = await lead(['add', '--person', INVITE_PERSON, '--stage', 'invited']);
  assert.equal(added.code, 0, `lead add --stage invited failed:\n${added.output}`);
  const id = JSON.parse(added.stdout).id;
  assert.equal(JSON.parse(added.stdout).stage, 'invited');

  const back = await lead(['stage', String(id), '--stage', 'commented']);
  assert.equal(back.code, 0, `lead stage failed:\n${back.output}`);
  const again = await lead(['stage', String(id), '--stage', 'invited']);
  assert.equal(again.code, 0, `lead stage --stage invited failed:\n${again.output}`);
  assert.equal(JSON.parse(again.stdout).stage, 'invited');

  const listed = JSON.parse((await lead(['list'])).stdout);
  const row = listed.find(r => r.id === id);
  assert.equal(row.stage, 'invited');
  assert.ok(row.stage_at, 'list must show since when the lead has been at this stage');
  assert.equal(new Date(row.stage_at).toISOString(), (await stageAt(id)).stage_at.toISOString(),
    'list shows the stored stage_at');
});

test('list orders invited between connected and commented', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  for (const [person, stage] of [['p-order-commented', 'commented'], ['p-order-connected', 'connected']]) {
    const s = await runCli(socPath, ['person', '--id', person, '--name', person, '--network', 'linkedin', '--segment', 'founder']);
    assert.equal(s.code, 0, s.output);
    const a = await lead(['add', '--person', person, '--stage', stage]);
    assert.equal(a.code, 0, a.output);
  }
  const listed = JSON.parse((await lead(['list'])).stdout);
  const pos = person => listed.findIndex(r => r.name === person);
  assert.ok(pos('p-order-connected') < pos('Invitee'), 'connected comes before invited');
  assert.ok(pos('Invitee') < pos('p-order-commented'), 'invited comes before commented');
});

test('a bad stage is still refused by the CHECK and changes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await sql('select id, stage, stage_at from leads order by id');
  const [row] = before;
  const r = await lead(['stage', String(row.id), '--stage', 'invitedd']);
  assert.notEqual(r.code, 0);
  assert.match(r.stderr, /leads_stage_check/);
  assert.deepEqual(await sql('select id, stage, stage_at from leads order by id'), before);
});

test('stage_at: a same-stage update (re-add, full-row save) does not move it, and a writer cannot set it on such an update', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', [INVITE_PERSON]))[0].id;
  await sql('alter table leads disable trigger leads_stage_at');
  await sql('update leads set stage_at = $2 where id = $1', [id, LONG_AGO]);
  await sql('alter table leads enable trigger leads_stage_at');
  const pinned = (await stageAt(id)).epoch;

  // `lead.mjs add` re-add: `stage = excluded.stage`, updated_at = now()
  const re = await lead(['add', '--person', INVITE_PERSON, '--stage', 'invited', '--pain', 'new words']);
  assert.equal(re.code, 0, re.output);
  assert.equal((await stageAt(id)).epoch, pinned, 'a re-add of the same stage must not move stage_at');

  // Django-style full-row save: every mapped column is written, stage with its old value
  await sql(`update leads set person = person, stage = stage, source_url = source_url, pain = 'edited', next_step = next_step,
             created_at = created_at, updated_at = now() where id = $1`, [id]);
  assert.equal((await stageAt(id)).epoch, pinned, 'a full-row save with an unchanged stage must not move stage_at');

  // a writer naming stage_at on a same-stage update (with and without naming stage)
  await sql(`update leads set stage = stage, stage_at = '2031-05-05T00:00:00Z' where id = $1`, [id]);
  assert.equal((await stageAt(id)).epoch, pinned, 'a made-up stage_at on a same-stage update must be ignored');
  await sql(`update leads set stage_at = '2031-05-05T00:00:00Z' where id = $1`, [id]);
  assert.equal((await stageAt(id)).epoch, pinned, 'an update naming only stage_at must be ignored too');
});

test('stage_at: a stage change moves it (even if the writer names another value); a pain/next_step edit does not', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', [INVITE_PERSON]))[0].id;
  const pinned = (await stageAt(id)).epoch;

  await sql(`update leads set pain = 'p', next_step = 'n', updated_at = now() where id = $1`, [id]);
  assert.equal((await stageAt(id)).epoch, pinned, 'a pain/next_step edit must not move stage_at');

  const moved = await lead(['stage', String(id), '--stage', 'connected']);
  assert.equal(moved.code, 0, moved.output);
  const afterMove = (await stageAt(id)).epoch;
  assert.ok(afterMove > pinned + 1e8, 'a stage change must set stage_at to now()');
  assert.ok(Math.abs(afterMove - Date.now() / 1000) < 300, 'stage_at after a change is the current time');

  await sql(`update leads set stage = 'talking', stage_at = '2001-01-01T00:00:00Z' where id = $1`, [id]);
  assert.ok(Math.abs((await stageAt(id)).epoch - Date.now() / 1000) < 300,
    'a writer-supplied stage_at on a stage change is replaced by now()');
});

test('a new lead gets stage_at = now() by default', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const row = (await sql('select stage_at from leads where person = $1', ['p-order-commented']))[0];
  assert.ok(Math.abs(row.stage_at.getTime() - Date.now()) < 300_000);
});

// --- `deferred` stage and leads.deferred_until (database-cleared) -------------
//
// The deferred slice: `stage --stage deferred --until YYYY-MM-DD` stores the stage and the
// due-back date in one UPDATE, and the database clears the date when the stage moves on —
// the trigger runs BEFORE the row's CHECKs, so every writer that moves a deferred lead on
// (`stage`, an `add` re-add, a hand UPDATE) never hits leads_deferred_until_check.
//
// The deferred lead ends this block at `talking` with the date cleared: the migrate test
// below rebuilds the pre-deferred `leads_stage_check`, and a stored `deferred` row would
// fail that older CHECK's validation.

const DEFER_PERSON = 'p-defer-test';
const DUE_BACK = '2027-03-01';
const deferredRow = async () => (await sql(
  'select stage, deferred_until::text as deferred_until from leads where person = $1', [DEFER_PERSON]))[0];

test('stage --stage deferred --until stores the stage and the due-back date in one write, and list carries the column', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const seeded = await runCli(socPath, ['person', '--id', DEFER_PERSON, '--name', 'Deferrer', '--network', 'linkedin', '--segment', 'founder']);
  assert.equal(seeded.code, 0, `soc person failed:\n${seeded.output}`);
  const added = await lead(['add', '--person', DEFER_PERSON]);
  assert.equal(added.code, 0, `lead add failed:\n${added.output}`);

  const r = await lead(['stage', JSON.parse(added.stdout).id, '--stage', 'deferred', '--until', DUE_BACK]);
  assert.equal(r.code, 0, `lead stage --until failed:\n${r.output}`);
  const printed = JSON.parse(r.stdout);
  assert.equal(printed.stage, 'deferred');
  assert.equal(printed.deferred_until, DUE_BACK, 'the written row is returned with its due-back date');

  const row = await deferredRow();
  assert.equal(row.stage, 'deferred');
  assert.equal(row.deferred_until, DUE_BACK, 'the due-back date is stored as the given calendar day');

  const listed = JSON.parse((await lead(['list'])).stdout);
  const listedRow = listed.find(l => l.name === 'Deferrer');
  assert.ok('deferred_until' in listedRow, 'list must carry the deferred_until column');
  assert.equal(listedRow.deferred_until, DUE_BACK);
});

test('stage --stage deferred without --until stores a null due-back date (re-staging replaces an earlier date)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', [DEFER_PERSON]))[0].id;
  assert.equal((await deferredRow()).deferred_until, DUE_BACK, 'the previous test left a date');
  const r = await lead(['stage', String(id), '--stage', 'deferred']);
  assert.equal(r.code, 0, `lead stage deferred without --until failed:\n${r.output}`);
  assert.equal(JSON.parse(r.stdout).deferred_until, null,
    'staging deferred without a date must not keep the previous deferral\'s date');
  assert.equal((await deferredRow()).deferred_until, null);
});

test('moving a deferred lead on with --stage talking clears the due-back date (returned null, stored null)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', [DEFER_PERSON]))[0].id;
  const r = await lead(['stage', String(id), '--stage', 'talking']);
  assert.equal(r.code, 0, `lead stage failed:\n${r.output}`);
  const printed = JSON.parse(r.stdout);
  assert.equal(printed.stage, 'talking');
  assert.equal(printed.deferred_until, null, 'the returned row must not carry the cleared date');

  const row = await deferredRow();
  assert.equal(row.stage, 'talking');
  assert.equal(row.deferred_until, null, 'the database cleared the date, not the writer');
});

test('a hand UPDATE that moves a deferred lead off its stage succeeds and clears the date (the trigger runs before the CHECK)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', [DEFER_PERSON]))[0].id;
  const re = await lead(['stage', String(id), '--stage', 'deferred', '--until', '2027-06-15']);
  assert.equal(re.code, 0, re.output);
  // The Django-admin shape: a full-row UPDATE moving the stage, written by SQL with no
  // --until knowledge. Without the trigger's clearing (or with the CHECK evaluated
  // before it) this UPDATE is the CHECK violation, so the test kills both mutants.
  await sql(`update leads set stage = 'connected', pain = 'replied with a date' where id = $1`, [id]);
  const row = await deferredRow();
  assert.equal(row.stage, 'connected');
  assert.equal(row.deferred_until, null, 'the hand UPDATE must leave the row CHECK-clean with the date cleared');
});

test('--until refuses before any query: without --stage deferred, a non-date, and an impossible calendar day', () => {
  const withId = ['stage', '1'];
  for (const [args, message] of [
    [[...withId, '--stage', 'talking', '--until', DUE_BACK], 'error: --until belongs to --stage deferred'],
    [[...withId, '--stage', 'deferred', '--until', 'soon'], 'error: --until "soon": expected a real calendar date (YYYY-MM-DD)'],
    [[...withId, '--stage', 'deferred', '--until', '2027-02-30'], 'error: --until "2027-02-30": expected a real calendar date (YYYY-MM-DD)'],
    [[...withId, '--stage', 'deferred', '--until'], 'error: required: --until a calendar date (YYYY-MM-DD)'],
  ]) {
    const r = leadWithoutDb(...args);
    assert.notEqual(r.status, 0, `a refusal must not exit 0: lead.mjs ${args.join(' ')}`);
    assert.equal(r.stderr.toString(), `${message}\n`);
    assert.equal(r.stdout.toString(), '');
  }
});

test('re-running `soc migrate` on a database that predates stage_at backfills it from updated_at and keeps the invited and deferred constraints', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = (await sql('select id from leads where person = $1', ['p-order-commented']))[0].id;
  // Rebuild the pre-slice shape: no trigger, no column, the old constraint.
  await sql('drop trigger leads_stage_at on leads');
  await sql('alter table leads drop column stage_at');
  await sql('alter table leads drop constraint leads_stage_check');
  await sql(`update leads set stage = 'candidate' where stage = 'invited'`);
  await sql(`alter table leads add constraint leads_stage_check check (stage in ('candidate','commented','connected','talking','client','dead'))`);
  await sql(`update leads set updated_at = '2024-03-04T05:06:07Z' where id = $1`, [id]);

  for (let run = 1; run <= 2; run++) { // twice: the migration is idempotent
    const m = await runCli(socPath, ['migrate']);
    assert.equal(m.code, 0, `soc migrate (run ${run}) failed:\n${m.output}`);
  }
  const row = (await sql('select stage_at, updated_at from leads where id = $1', [id]))[0];
  assert.equal(row.stage_at.toISOString(), '2024-03-04T05:06:07.000Z', 'existing rows are backfilled from updated_at');
  const col = (await sql(`select is_nullable, column_default from information_schema.columns where table_name = 'leads' and column_name = 'stage_at'`))[0];
  assert.equal(col.is_nullable, 'NO');
  assert.match(col.column_default, /now\(\)/);
  const moved = await lead(['stage', String(id), '--stage', 'invited']);
  assert.equal(moved.code, 0, `the invited stage is allowed again after the migration:\n${moved.output}`);
  const parked = await lead(['stage', String(id), '--stage', 'deferred', '--until', '2027-01-15']);
  assert.equal(parked.code, 0, `the deferred stage and --until are allowed again after the migration:\n${parked.output}`);
  assert.equal(JSON.parse(parked.stdout).deferred_until, '2027-01-15');
});
