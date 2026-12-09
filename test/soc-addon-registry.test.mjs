// Pins the add-on registry (`addons` in schema.sql, bin/soc.mjs#commands.addon / #commands.addons)
// and the one place it is enforced: `soc approved --addon <name>`.
//
// What it is for. Scout used to hold no add-on identity at all: `soc approved` and `soc approved
// --addon some-runner` produced byte-identical output with exit 0 (the flag was simply unread),
// there was no verb to register or pause anything (`addon`, `addons`, `pause`, `resume` all exited
// 2 as unknown commands), and the only "stop" an operator had was declining approved drafts one at
// a time in a browser — which says the TEXTS were wrong, never that the add-on was. The registry is
// that stop at its smallest: a name, a one-line note and an `enabled` flag, read at the single path
// that hands approved work out.
//
// Five properties are pinned here, and the assertions are on ROWS and EXIT CODES, never on stdout
// prose, because every one of them is invisible in the output text:
//
//   * the schema. `schema.sql` is the only way the schema changes and `soc migrate` applies the
//     whole file, so the new table must be safe on a database that already holds rows.
//   * the lever. `--enabled false` pauses with the operator's reason and a stamp, `--enabled true`
//     resumes and clears both, and an upsert that does NOT name `--enabled` leaves the flag alone
//     (commands.person resets a field that was not given — scout-41 recorded that as a trap — and
//     here the field that would reset is the operator's stop, so `soc addon --name x --note "..."`
//     must not resume a paused add-on).
//   * the gate. A paused add-on is refused with exit 3 and NOTHING on stdout, so a caller parsing
//     stdout as JSON cannot read a refusal as an empty queue; an unregistered name is refused too,
//     which is the direction that fails safe.
//   * the flag binding. lib/cli.mjs#makeFlag returns undefined when the flag is the LAST token, so
//     `soc approved --addon` under a naive `flag('addon')` looked exactly like no flag at all:
//     measured exit 0 with the full queue from a PAUSED add-on. This is the scout-23 flag-binding
//     class on a new flag, and only the "last token" example catches it.
//   * compatibility. Bare `soc approved` is unchanged while an add-on is paused. The existing
//     add-on fetches the queue as `soc(['approved'])` with no flag (scout-ext/lib/scout.mjs), so
//     the gate can only ever WITHHOLD work from a caller that names itself, never release any.
//   * the restore half. `soc export` is `select *`, so a new table rides out for free, while
//     `bin/import.mjs` inserts explicit column lists per table — measured without the new leg, the
//     dump wrote `addons.jsonl` and the restore answered exit 0 with `count(*) from addons` = 0,
//     the project's own recurring defect (scout-20/34 ledger, scout-57/62 drafts, scout-14/61
//     leads, scout-99 campaigns). Both halves ship together or not at all.
//
// Nothing in the database enforces any of this beyond the primary key: `addons.enabled` is a plain
// boolean with a default and no trigger, and commands.approved is the only reader of it.
//
// Runner — built-in node:test, no extra dependency (the convention of
// test/soc-failed-report.test.mjs and test/soc-inbound-idempotent.test.mjs). A real Postgres is
// needed: every claim is about rows. This suite creates its own scratch database from schema.sql
// and drops it again. DSN search order: TEST_DATABASE_URL, then the usual local ones; with no live
// Postgres these tests are skipped honestly.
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
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-addon-registry-'));

const SCRATCH_DB = `scout_soc_addon_registry_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

const PAUSE_REASON = 'posting the same comment twice on every retry';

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
// stream a message goes to is part of the contract (the refusal is on stderr, the queue on stdout).
function runCli(script, args, env = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      // The help example runs with no scratch database, so a dummy DSN is passed instead: env wins
      // over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
      env: { ...process.env, DATABASE_URL: dbUrl ?? 'postgres://dummy@127.0.0.1/dummy', SCOUT_DATA_DIR: seedDir, ...env },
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

const addonRow = async name => (await sql(
  `select name, enabled, note, disabled_reason, disabled_at, created_at from addons where name = $1`,
  [name]))[0] ?? null;

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// An approved draft: created the way the console can and then moved with SQL, because approving is
// the web surface's job (exactly as test/soc-sent-atomic.test.mjs and test/soc-failed-report.test.mjs
// seed it).
async function approvedDraft(body) {
  const r = await socOk(['add', '--network', 'linkedin', '--kind', 'comment', '--note', body,
    '--body', body, '--status', 'waiting']);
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
  fs.rmSync(seedDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — add-on registry checks skipped';

test('running the schema twice adds the addons table and leaves existing rows byte-identical',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `schema.sql` is the only way the schema changes and `soc migrate` applies the whole file, so
    // the new table must be safe on a database that already holds rows — the only guard against the
    // second migrate of the day being the one that breaks production.
    const id = await approvedDraft('migrate is idempotent with addons in the file');
    await socOk(['addon', '--name', 'migrate-twice', '--note', 'registered before the second migrate']);
    const beforeDrafts = await sql('select * from drafts where id = $1', [id]);
    const beforeAddon = await addonRow('migrate-twice');

    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);

    assert.deepEqual(await sql('select * from drafts where id = $1', [id]), beforeDrafts,
      'a repeated migrate must leave every existing draft exactly as it was');
    assert.deepEqual(await addonRow('migrate-twice'), beforeAddon,
      'a repeated migrate must leave an already registered add-on exactly as it was');

    const cols = await sql(`select column_name, is_nullable, data_type
                              from information_schema.columns
                             where table_name = 'addons' order by column_name`);
    assert.deepEqual(cols, [
      { column_name: 'created_at', is_nullable: 'NO', data_type: 'timestamp with time zone' },
      { column_name: 'disabled_at', is_nullable: 'YES', data_type: 'timestamp with time zone' },
      { column_name: 'disabled_reason', is_nullable: 'YES', data_type: 'text' },
      { column_name: 'enabled', is_nullable: 'NO', data_type: 'boolean' },
      { column_name: 'name', is_nullable: 'NO', data_type: 'text' },
      { column_name: 'note', is_nullable: 'YES', data_type: 'text' },
    ], 'the registry is identity plus one flag: no credential column of any kind');
  });

test('a registered add-on is enabled, and soc approved --addon hands it the same rows as bare soc approved',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const name = 'runner-enabled';
    const id = await approvedDraft('work for a registered add-on');

    const registered = await socOk(['addon', '--name', name, '--note', 'the linkedin runner']);
    const reported = JSON.parse(registered.stdout);
    assert.equal(reported.name, name);
    assert.equal(reported.enabled, true, 'a freshly registered add-on is enabled');

    const row = await addonRow(name);
    assert.equal(row.enabled, true);
    assert.equal(row.note, 'the linkedin runner', 'the operator note must land on the row');
    assert.equal(row.disabled_reason, null, 'an enabled add-on carries no pause reason');
    assert.equal(row.disabled_at, null, 'an enabled add-on carries no pause stamp');

    const gated = await socOk(['approved', '--addon', name]);
    const bare = await socOk(['approved']);
    assert.equal(gated.stdout, bare.stdout,
      'a registered, enabled add-on must get exactly what the ungated command returns');
    assert.ok(JSON.parse(gated.stdout).some(r => Number(r.id) === id),
      'the approved draft must be handed out');
  });

test('a paused add-on gets exit 3 with the reason on stderr and NOTHING on stdout, and the row records the pause',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The operator's central stop. Without it, stopping a misbehaving add-on meant declining its
    // approved drafts one at a time in a browser — and nothing recorded that the ADD-ON was the
    // problem. The empty stdout is load-bearing: a caller that parses stdout as JSON must not read
    // a refusal as an empty queue and conclude there is nothing to send.
    const name = 'runner-paused';
    await approvedDraft('work withheld from a paused add-on');
    await socOk(['addon', '--name', name, '--note', 'the misbehaving one']);

    const paused = await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    assert.equal(JSON.parse(paused.stdout).enabled, false);

    const row = await addonRow(name);
    assert.equal(row.enabled, false, 'the flag must be off');
    assert.equal(row.disabled_reason, PAUSE_REASON, 'the operator reason must be stored');
    assert.ok(row.disabled_at instanceof Date, `disabled_at must be stamped, got ${row.disabled_at}`);
    assert.equal(row.note, 'the misbehaving one', 'pausing must not disturb the note');

    const r = await soc(['approved', '--addon', name]);
    assert.equal(r.code, 3, `a paused add-on must be refused with exit 3, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout: an empty queue is not a refusal');
    assert.match(r.stderr, new RegExp(`add-on "${name}" is paused`),
      'the refusal must name the add-on and say it is paused');
    assert.ok(r.stderr.includes(PAUSE_REASON), `the refusal must carry the operator reason:\n${r.stderr}`);
  });

test('resuming a paused add-on clears the reason and the stamp, and the queue flows again',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const name = 'runner-resumed';
    const id = await approvedDraft('work for a resumed add-on');
    await socOk(['addon', '--name', name]);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    assert.equal((await soc(['approved', '--addon', name])).code, 3, 'the seed did not pause');

    const resumed = await socOk(['addon', '--name', name, '--enabled', 'true']);
    assert.equal(JSON.parse(resumed.stdout).enabled, true);

    const row = await addonRow(name);
    assert.equal(row.enabled, true);
    assert.equal(row.disabled_reason, null, 'a resumed add-on must not carry a stale explanation');
    assert.equal(row.disabled_at, null, 'a resumed add-on must not carry a stale stamp');

    const r = await socOk(['approved', '--addon', name]);
    assert.ok(JSON.parse(r.stdout).some(x => Number(x.id) === id),
      'the resumed add-on must get the queue again');
  });

test('an unregistered add-on name is refused with exit 3 and nothing on stdout', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // Fails safe: a name Scout does not know gets no work, and the refusal says how to register it.
  // This is also what a restore that dropped the registry would hit — a hard stop, never a silent
  // re-enable.
  await approvedDraft('work withheld from an unknown name');
  const r = await soc(['approved', '--addon', 'never-registered']);
  assert.equal(r.code, 3, `an unregistered name must be refused with exit 3, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
  assert.match(r.stderr, /add-on "never-registered" is not registered/,
    'the refusal must name the add-on');
  assert.match(r.stderr, /soc addon --name "never-registered"/,
    'the refusal must say how to register it');
});

test('--addon as the last token refuses with exit 2 and hands out no rows', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // The flag-binding trap, and the only example that catches it. lib/cli.mjs#makeFlag returns
  // undefined for a flag in the last position, so a naive `const addon = flag('addon')` made this
  // call indistinguishable from bare `soc approved`: measured exit 0 with the full queue from a
  // PAUSED add-on, the guard skipping itself. Asking whether the token is present and then
  // insisting on a value fails safe in both shapes below.
  const name = 'runner-flag-trap';
  await approvedDraft('work that must not escape through a dangling flag');
  await socOk(['addon', '--name', name]);
  await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);

  const dangling = await soc(['approved', '--addon']);
  assert.equal(dangling.code, 2, `--addon with no value must exit 2, got ${dangling.code}:\n${dangling.output}`);
  assert.equal(dangling.stdout, '', 'a dangling --addon must hand out no rows');
  assert.equal(dangling.stderr, 'required: --addon <name>\n',
    'the refusal must name the missing value, like every other usage refusal in soc');

  // The other shape: the next flag binds as the name, so the call is refused as unregistered
  // rather than falling through to the ungated queue.
  const shifted = await soc(['approved', '--addon', '--outcome', 'x']);
  assert.equal(shifted.code, 3, `a flag bound as the name must be refused, got ${shifted.code}:\n${shifted.output}`);
  assert.equal(shifted.stdout, '', 'and must hand out no rows');
  assert.match(shifted.stderr, /add-on "--outcome" is not registered/);
});

test('bare soc approved is unchanged while an add-on is paused: the compatibility pin for the existing add-on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // scout-ext/lib/scout.mjs fetches the queue as `soc(['approved'])` with no flag. The gate may
    // only ever withhold work from a caller that NAMES itself; an add-on that does not pass
    // `--addon` is exactly as (un)constrained as before this slice.
    const id = await approvedDraft('work for the add-on that names nobody');
    const before = await socOk(['approved']);

    await socOk(['addon', '--name', 'runner-irrelevant', '--enabled', 'false', '--reason', PAUSE_REASON]);

    const after = await socOk(['approved']);
    assert.equal(after.stdout, before.stdout,
      'pausing an add-on must not change what bare soc approved returns');
    assert.ok(JSON.parse(after.stdout).some(r => Number(r.id) === id));
  });

test('an upsert that does not name --enabled leaves the flag alone, and a value other than true|false exits 2',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // commands.person resets a field that was not given (scout-41 recorded that as a trap). Here
    // the field that would reset is the operator's stop, so editing a note must not resume a paused
    // add-on. And `--enabled yes` must refuse rather than quietly read as false and pause it.
    const name = 'runner-upsert';
    await socOk(['addon', '--name', name, '--note', 'first note']);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    const paused = await addonRow(name);

    const noted = await socOk(['addon', '--name', name, '--note', 'a corrected note']);
    assert.equal(JSON.parse(noted.stdout).enabled, false);

    const row = await addonRow(name);
    assert.equal(row.enabled, false, 'an upsert without --enabled must leave the flag off');
    assert.equal(row.note, 'a corrected note', 'the note must be updated');
    assert.equal(row.disabled_reason, PAUSE_REASON, 'the pause reason must survive an unrelated edit');
    assert.deepEqual(row.disabled_at, paused.disabled_at, 'and so must the pause stamp');
    assert.equal((await soc(['approved', '--addon', name])).code, 3,
      'the add-on must still be paused after an edit that did not name --enabled');

    const bad = await soc(['addon', '--name', name, '--enabled', 'yes']);
    assert.equal(bad.code, 2, `--enabled yes must exit 2, got ${bad.code}:\n${bad.output}`);
    assert.equal(bad.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(bad.stderr, /--enabled "yes": expected true or false/);
    assert.deepEqual(await addonRow(name), row, 'a refused upsert must change nothing');

    const noName = await soc(['addon', '--note', 'no name given']);
    assert.equal(noName.code, 2, `a missing --name must exit 2, got ${noName.code}:\n${noName.output}`);
    assert.equal(noName.stderr, 'required: --name\n');
    assert.equal(noName.stdout, '');
  });

test('soc addons lists the registry ordered by name', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await socOk(['addon', '--name', 'zz-listed-last', '--note', 'the last one']);
  await socOk(['addon', '--name', 'aa-listed-first', '--note', 'the first one']);

  const r = await socOk(['addons']);
  const rows = JSON.parse(r.stdout);
  const names = rows.map(x => x.name);
  assert.ok(names.includes('aa-listed-first') && names.includes('zz-listed-last'),
    `the registry must list both add-ons, got ${JSON.stringify(names)}`);
  assert.deepEqual(names, [...names].sort(), 'the registry must be ordered by name');

  const listed = rows.find(x => x.name === 'aa-listed-first');
  assert.deepEqual(Object.keys(listed).sort(),
    ['created_at', 'disabled_at', 'disabled_reason', 'enabled', 'name', 'note'],
    'the listing must carry the flag, the note and why a paused add-on is paused');
  assert.equal(listed.note, 'the first one');
});

test('export -> clean database -> import restores a paused add-on still paused, and the restore is re-runnable',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `soc export` is `select *`, so the new table rides out for free; `bin/import.mjs` inserts an
    // explicit column list per table, so a missing leg restores NOTHING with exit 0 and no warning
    // — measured before the leg existed: `addons.jsonl` written, `count(*) from addons` = 0 after
    // the restore. Both halves of the registry ship together.
    const name = 'runner-round-trip';
    await socOk(['addon', '--name', name, '--note', 'survives a restore']);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);

    const snap = () => sql(`select name, enabled, note, disabled_reason, disabled_at, created_at
                              from addons order by name`);
    const before = await snap();
    assert.ok(before.some(r => r.name === name && r.enabled === false), 'the seed did not pause');

    const exported = await socOk(['export', '--dir', seedDir]);
    assert.match(exported.stdout, /exported to/);
    const dumped = fs.readFileSync(path.join(seedDir, 'addons.jsonl'), 'utf8')
      .trim().split('\n').map(l => JSON.parse(l)).find(r => r.name === name);
    assert.equal(dumped.enabled, false, 'soc export did not carry the flag out');
    assert.equal(dumped.disabled_reason, PAUSE_REASON, 'soc export did not carry the reason out');

    await sql('truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
    assert.equal((await snap()).length, 0, 'the registry must be empty before the restore');

    const imported = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
    assert.deepEqual(await snap(), before,
      'the restored registry differs from the exported one: a missing import leg drops it silently');

    const again = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(again.code, 0, `the second restore must still exit 0:\n${again.output}`);
    assert.deepEqual(await snap(), before, 'a re-run of the same restore must change nothing');

    const r = await soc(['approved', '--addon', name]);
    assert.equal(r.code, 3, `a restored add-on must still be paused, got ${r.code}:\n${r.output}`);
    assert.ok(r.stderr.includes(PAUSE_REASON), 'and must still carry the operator reason');
  });

test('soc help documents the registry verbs and the --addon flag', { timeout: 60_000 }, async t => {
  // The one place an add-on author looks. Before this slice the help text contained no "addon"
  // string at all, so neither the registration step nor the operator's stop was discoverable.
  const r = await runCli(socPath, ['help']);
  assert.equal(r.code, 0, `soc help failed:\n${r.output}`);
  const lines = r.stdout.split('\n');
  const approved = lines.find(l => l.trim().startsWith('approved'));
  assert.ok(approved, `the help must still carry an "approved" line:\n${r.stdout}`);
  assert.ok(approved.includes('--addon'), `the approved line must name --addon:\n${approved}`);

  const addon = lines.find(l => l.trim().startsWith('addon '));
  assert.ok(addon, `the help must carry an "addon" line:\n${r.stdout}`);
  for (const f of ['--name', '--note', '--enabled', '--reason']) {
    assert.ok(addon.includes(f), `the addon line must name ${f}:\n${addon}`);
  }
  assert.ok(lines.some(l => l.trim().startsWith('addons')), `the help must carry an "addons" line:\n${r.stdout}`);
});
