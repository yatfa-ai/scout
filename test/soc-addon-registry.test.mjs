// Pins the add-on registry (`addons` in schema.sql, bin/soc.mjs#commands.addon / #commands.addons),
// the per-add-on limits stored on it, and the one place both are enforced:
// `soc approved --addon <name>`.
//
// What it is for. Scout used to hold no add-on identity at all: `soc approved` and `soc approved
// --addon some-runner` produced byte-identical output with exit 0 (the flag was simply unread),
// there was no verb to register or pause anything (`addon`, `addons`, `pause`, `resume` all exited
// 2 as unknown commands), and the only "stop" an operator had was declining approved drafts one at
// a time in a browser — which says the TEXTS were wrong, never that the add-on was. The registry is
// that stop: a name, a one-line note, an `enabled` flag and the two limits below, read at the
// single path that hands approved work out.
//
// Seven properties are pinned here, and the assertions are on ROWS and EXIT CODES, never on stdout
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
//   * the limits. `daily_cap` and `min_gap_min` are nullable, so each carries THREE states that
//     must stay distinct: NULL is no limit of that kind, `0` is a measured zero ("hand this add-on
//     nothing" / "no waiting"), and `n` is the ceiling. The figure they are compared against is
//     per ADD-ON — before this, an add-on pacing itself off `soc pace` counted every other
//     add-on's sends against its own cap — and it is computed from `drafts.sent_at` by the
//     database, never from a cast of the two text stamps.
//   * the flag binding. lib/cli.mjs#makeFlag returns undefined when the flag is the LAST token, so
//     `soc approved --addon` under a naive `flag('addon')` looked exactly like no flag at all:
//     measured exit 0 with the full queue from a PAUSED add-on. This is the scout-23 flag-binding
//     class on a new flag, and only the "last token" example catches it. The same example is
//     repeated for `--daily-cap` / `--min-gap-min`, where the field that would silently keep its
//     old value is the operator's own ceiling.
//   * compatibility. Bare `soc approved` and bare `soc pace` are unchanged while an add-on is
//     paused or capped. The existing add-on fetches the queue as `soc(['approved'])` with no flag
//     (scout-ext/lib/scout.mjs), so the gate can only ever WITHHOLD work from a caller that names
//     itself, never release any.
//   * the restore half. `soc export` is `select *`, so a new table or column rides out for free,
//     while `bin/import.mjs` inserts explicit column lists per table — measured without the new
//     leg, the dump wrote `addons.jsonl` and the restore answered exit 0 with `count(*) from
//     addons` = 0, and with the leg but without the two limit columns it answered exit 0 with
//     every add-on back to UNLIMITED. The project's own recurring defect (scout-20/34 ledger,
//     scout-57/62 drafts, scout-14/61 leads, scout-99 campaigns). Both halves ship together.
//
// Nothing in the database enforces any of this beyond the primary key and the two non-negative
// CHECKs: `addons.enabled` is a plain boolean with a default and no trigger, the limits are plain
// nullable integers, and commands.approved is the only reader of all three.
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
  `select name, enabled, note, daily_cap, min_gap_min, disabled_reason, disabled_at, created_at
     from addons where name = $1`,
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

// A send ATTRIBUTED to an add-on — the only thing that moves either limit's figure. It goes through
// `soc sent --addon`, the real reporting path, because that is what mints the out-interaction the
// per-add-on query joins through; a hand-made row would not exercise the join.
//
// `minutesAgo` backdates `drafts.sent_at`, the one column both limits are computed from, which is
// how a minimum gap is exercised without sleeping for it.
async function sendAs(addon, body, minutesAgo = 0) {
  const id = await approvedDraft(body);
  await socOk(['sent', String(id), '--url', `https://example.test/${addon}/${id}`, '--addon', addon]);
  if (minutesAgo > 0) {
    await sql(`update drafts set sent_at = now() - make_interval(mins => $2) where id = $1`, [id, minutesAgo]);
  }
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

test('running the schema twice adds the addons table with both nullable limits, and leaves existing rows byte-identical',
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
      { column_name: 'daily_cap', is_nullable: 'YES', data_type: 'integer' },
      { column_name: 'disabled_at', is_nullable: 'YES', data_type: 'timestamp with time zone' },
      { column_name: 'disabled_reason', is_nullable: 'YES', data_type: 'text' },
      { column_name: 'enabled', is_nullable: 'NO', data_type: 'boolean' },
      { column_name: 'min_gap_min', is_nullable: 'YES', data_type: 'integer' },
      { column_name: 'name', is_nullable: 'NO', data_type: 'text' },
      { column_name: 'note', is_nullable: 'YES', data_type: 'text' },
    ], 'the registry is identity, one flag and two integer limits: no credential column of any kind');

    // Both limits must be NULLABLE and carry NO default: that is what makes "no limit of this
    // kind" the reading for every add-on registered before this slice, and what keeps the
    // add-on's own numbers (scout-ext's RUNNER_DAILY_CAP / RUNNER_MIN_GAP_MIN) out of Scout.
    assert.deepEqual(await sql(`select column_name, column_default from information_schema.columns
                                 where table_name = 'addons' and column_name in ('daily_cap','min_gap_min')
                                 order by column_name`),
      [{ column_name: 'daily_cap', column_default: null }, { column_name: 'min_gap_min', column_default: null }],
      'a default on either limit would silently cap every add-on registered before this slice');
    assert.equal(beforeAddon.daily_cap, null, 'an add-on registered without a limit reads NULL');
    assert.equal(beforeAddon.min_gap_min, null, 'an add-on registered without a gap reads NULL');

    // The two CHECKs: a nonsense limit cannot be stored even by hand, and `ADD COLUMN IF NOT
    // EXISTS` skips the whole clause on a repeated migrate, so neither is added twice.
    assert.deepEqual((await sql(`select conname from pg_constraint
                                   where conrelid = 'addons'::regclass and contype = 'c'
                                   order by conname`)).map(r => r.conname),
      ['addons_daily_cap_check', 'addons_min_gap_min_check'],
      'each limit must carry exactly one non-negative CHECK after two migrates');
    await assert.rejects(() => sql(`update addons set daily_cap = -1 where name = $1`, ['migrate-twice']),
      /addons_daily_cap_check/, 'a negative cap must be refused by the database');
    await assert.rejects(() => sql(`update addons set min_gap_min = -1 where name = $1`, ['migrate-twice']),
      /addons_min_gap_min_check/, 'a negative gap must be refused by the database');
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
  await socOk(['addon', '--name', 'aa-listed-first', '--note', 'the first one', '--daily-cap', '7']);

  const r = await socOk(['addons']);
  const rows = JSON.parse(r.stdout);
  const names = rows.map(x => x.name);
  assert.ok(names.includes('aa-listed-first') && names.includes('zz-listed-last'),
    `the registry must list both add-ons, got ${JSON.stringify(names)}`);
  assert.deepEqual(names, [...names].sort(), 'the registry must be ordered by name');

  const listed = rows.find(x => x.name === 'aa-listed-first');
  assert.deepEqual(Object.keys(listed).sort(),
    ['created_at', 'daily_cap', 'disabled_at', 'disabled_reason', 'enabled', 'min_gap_min', 'name', 'note'],
    'the listing must carry the flag, the note, the limits it enforces and why a paused add-on is paused');
  assert.equal(listed.note, 'the first one');
  assert.equal(listed.daily_cap, 7, 'the registry must show the cap it enforces');
  assert.equal(listed.min_gap_min, null, 'and must show an unset limit as null, not as 0');
});

test('a spent daily cap refuses with exit 3 and nothing on stdout, and one more below the cap flows',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The first of the two limits the operator can now set in Scout instead of in the add-on's own
    // environment. Measured before this slice: four sends in one minute and `soc approved --addon`
    // still handed out the whole queue at exit 0 — the only gate was pause-or-nothing.
    //
    // The queue is deliberately NOT empty at the refusal: an empty queue would answer exit 0 with
    // `[]` and the example would pass against no gate at all.
    const name = 'runner-cap';
    await socOk(['addon', '--name', name, '--daily-cap', '2']);
    await sendAs(name, 'the first send against a cap of two');
    await sendAs(name, 'the second send against a cap of two');
    const waiting = await approvedDraft('work withheld from an add-on at its cap');

    const refused = await soc(['approved', '--addon', name]);
    assert.equal(refused.code, 3, `an add-on at its cap must be refused with exit 3, got ${refused.code}:\n${refused.output}`);
    assert.equal(refused.stdout, '', 'a refusal prints nothing on stdout: an empty queue is not a refusal');
    assert.match(refused.stderr, new RegExp(`add-on "${name}" has sent 2 in the last 24 hours, its cap is 2`),
      `the refusal must carry both figures, got:\n${refused.stderr}`);

    // The cap is reached AT the cap, not one past it: at 2 of 2 the queue is withheld, and raising
    // the ceiling to 3 releases it again with no other change.
    await socOk(['addon', '--name', name, '--daily-cap', '3']);
    const flows = await socOk(['approved', '--addon', name]);
    assert.ok(JSON.parse(flows.stdout).some(r => Number(r.id) === waiting),
      'an add-on below its cap must get the queue');
  });

test('the minimum gap refuses a recent send, and never refuses an add-on that has never sent',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The second limit, and the control that matters most: `max(sent_at)` is NULL for an add-on
    // that has never sent, and NULL must SKIP the gap check rather than read as "0 minutes ago" —
    // otherwise registering a gap would lock a brand-new add-on out of its first piece of work.
    const name = 'runner-gap';
    await socOk(['addon', '--name', name, '--min-gap-min', '60']);
    const first = await approvedDraft('the first work for an add-on with a gap and no sends');

    const fresh = await socOk(['approved', '--addon', name]);
    assert.ok(JSON.parse(fresh.stdout).some(r => Number(r.id) === first),
      'an add-on that has never sent must not be refused by a gap');

    await sendAs(name, 'a send five minutes ago', 5);
    const waiting = await approvedDraft('work withheld inside the gap');

    const refused = await soc(['approved', '--addon', name]);
    assert.equal(refused.code, 3, `a send inside the gap must be refused with exit 3, got ${refused.code}:\n${refused.output}`);
    assert.equal(refused.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(refused.stderr, new RegExp(`add-on "${name}" sent 5 minute\\(s\\) ago, its gap is 60`),
      `the refusal must carry the elapsed minutes and the gap, got:\n${refused.stderr}`);

    await socOk(['addon', '--name', name, '--min-gap-min', '2']);
    const elapsed = await socOk(['approved', '--addon', name]);
    assert.ok(JSON.parse(elapsed.stdout).some(r => Number(r.id) === waiting),
      'once the gap has elapsed the queue must flow again');
  });

test('daily_cap 0 hands out nothing while NULL is no limit at all: a measured zero is not an absent one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // A nullable integer carries three states and all three are meant. `0` is the operator saying
    // "hand this add-on nothing" — refused at `sent 0`, with no send needed to trigger it — while
    // NULL is "no limit of this kind" and hands out the queue after any number of sends. Reading
    // NULL as 0 would withhold work from every add-on registered before this slice.
    const zero = 'runner-zero-cap';
    await socOk(['addon', '--name', zero, '--daily-cap', '0']);
    const waiting = await approvedDraft('work withheld from an add-on capped at zero');

    const refused = await soc(['approved', '--addon', zero]);
    assert.equal(refused.code, 3, `a cap of 0 must refuse with exit 3, got ${refused.code}:\n${refused.output}`);
    assert.equal(refused.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(refused.stderr, new RegExp(`add-on "${zero}" has sent 0 in the last 24 hours, its cap is 0`),
      `a cap of zero must refuse at "sent 0", got:\n${refused.stderr}`);

    // Clearing it back to NULL is the other half of the same pair. The gap is set to a measured
    // ZERO at the same time, deliberately: with both columns NULL the gate skips the limit block
    // entirely, so an add-on carrying ONE limit is the only shape in which "NULL cap" is actually
    // read — and reading it as 0 there would refuse an add-on that has no cap at all.
    await socOk(['addon', '--name', zero, '--daily-cap', 'none', '--min-gap-min', '0']);
    const cleared = await addonRow(zero);
    assert.equal(cleared.daily_cap, null, '--daily-cap none must store NULL');
    assert.equal(cleared.min_gap_min, 0, 'a gap of 0 is a measured zero: no waiting between sends');
    const unlimited = await socOk(['approved', '--addon', zero]);
    assert.ok(JSON.parse(unlimited.stdout).some(r => Number(r.id) === waiting),
      'NULL must mean no limit of this kind');

    // And an add-on with no cap is not refused however much it has sent — again with the gap set,
    // so the NULL cap is genuinely evaluated rather than skipped with the whole block.
    const never = 'runner-no-cap';
    await socOk(['addon', '--name', never, '--note', 'a gap but no cap', '--min-gap-min', '0']);
    for (const n of [1, 2, 3]) await sendAs(never, `send ${n} by an add-on with no cap`);
    const still = await approvedDraft('work for an add-on with no cap at all');
    const r = await socOk(['approved', '--addon', never]);
    assert.ok(JSON.parse(r.stdout).some(x => Number(x.id) === still),
      'a NULL cap must hand out the queue after any number of sends');

    // The pair once more, from the other side: the same add-on with the cap SET to its own count
    // is refused, so the exit 0 above is the NULL and not an accident of the figure.
    await socOk(['addon', '--name', never, '--daily-cap', '3']);
    const capped = await soc(['approved', '--addon', never]);
    assert.equal(capped.code, 3, `the same add-on at a cap of 3 must be refused, got ${capped.code}:\n${capped.output}`);
    assert.match(capped.stderr, new RegExp(`has sent 3 in the last 24 hours, its cap is 3`));

    // Both columns NULL — the state every add-on registered before this slice is in — skips the
    // limit check entirely: such an add-on is read exactly as it was, however much it has sent.
    const neither = 'runner-neither-limit';
    await socOk(['addon', '--name', neither, '--note', 'registered with neither limit']);
    for (const n of [1, 2]) await sendAs(neither, `send ${n} by an add-on with neither limit`);
    const open = await approvedDraft('work for an add-on with neither limit');
    const both = await socOk(['approved', '--addon', neither]);
    assert.ok(JSON.parse(both.stdout).some(x => Number(x.id) === open),
      'an add-on with NULL on both columns must be read exactly as it was before this slice');
  });

test('the cap counts only THIS add-on\'s sends: a busy add-on does not spend a quiet one\'s ceiling',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The defect this slice is really about. `soc pace` reports ONE fleet-wide figure, so an add-on
    // pacing itself off it counted every other add-on's sends against its own cap. The figure the
    // gate uses is joined to the add-on through `interactions.addon`: two add-ons at the same cap,
    // one of them spent, and the other is untouched.
    const busy = 'runner-busy';
    const quiet = 'runner-quiet';
    await socOk(['addon', '--name', busy, '--daily-cap', '2']);
    await socOk(['addon', '--name', quiet, '--daily-cap', '2']);
    await sendAs(busy, 'the busy add-on spends its own cap, send one');
    await sendAs(busy, 'the busy add-on spends its own cap, send two');
    const waiting = await approvedDraft('work the quiet add-on must still receive');

    assert.equal((await soc(['approved', '--addon', busy])).code, 3, 'the busy add-on must be at its cap');

    const r = await socOk(['approved', '--addon', quiet]);
    assert.ok(JSON.parse(r.stdout).some(x => Number(x.id) === waiting),
      'a cap counted fleet-wide would refuse the quiet add-on: its own count is 0');
    assert.equal((await soc(['pace', '--addon', quiet])).code, 0, 'and its own figure must be readable');
    assert.equal(JSON.parse((await socOk(['pace', '--addon', quiet])).stdout).sent_24h, 0,
      'the quiet add-on has sent nothing, whatever the fleet has sent');
  });

test('soc pace --addon answers that add-on\'s own figures, an unregistered name exits 3, and bare soc pace is unchanged',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The "exposes them" half: before this slice `--addon` was accepted and discarded (only
    // `--network` was read, and lib/cli.mjs#makeFlag validates no unknown flag), so the command
    // answered the FLEET's number at exit 0 — a wrong answer that looks like an answer, and the
    // number an add-on paces itself by. `mins_since_last` is new here and is computed by the
    // database, so the add-on host's own clock never enters the decision.
    const mine = 'pace-mine';
    const other = 'pace-other';
    await socOk(['addon', '--name', mine]);
    await socOk(['addon', '--name', other]);
    await sendAs(mine, 'my only send, seven minutes ago', 7);
    await sendAs(other, 'another add-on\'s send');
    await sendAs(other, 'another add-on\'s second send');

    const own = JSON.parse((await socOk(['pace', '--addon', mine])).stdout);
    assert.deepEqual(Object.keys(own), ['sent_24h', 'last_sent_at', 'mins_since_last'],
      'the per-add-on figure must carry the count, the last send and the minutes since it');
    assert.equal(own.sent_24h, 1, 'the count must be this add-on\'s own, not the fleet\'s');
    assert.ok(own.mins_since_last >= 7 && own.mins_since_last <= 8,
      `the elapsed minutes must come from this add-on's own last send, got ${own.mins_since_last}`);
    assert.ok(own.last_sent_at, 'and the last send must be reported');

    const global = JSON.parse((await socOk(['pace'])).stdout);
    assert.deepEqual(Object.keys(global), ['last_sent_at', 'sent_24h'],
      'bare soc pace must answer exactly what it always has');
    assert.ok(global.sent_24h > own.sent_24h,
      `the fleet figure must still count every add-on (${global.sent_24h} vs ${own.sent_24h})`);

    // Refused like its two siblings (commands.approved, commands.sent): a name Scout does not know
    // has no figure, and zeros would read as "you have sent nothing, go ahead".
    const unknown = await soc(['pace', '--addon', 'never-registered-pace']);
    assert.equal(unknown.code, 3, `an unregistered name must exit 3, got ${unknown.code}:\n${unknown.output}`);
    assert.equal(unknown.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(unknown.stderr, /add-on "never-registered-pace" is not registered/);

    const dangling = await soc(['pace', '--addon']);
    assert.equal(dangling.code, 2, `a trailing --addon must exit 2, got ${dangling.code}:\n${dangling.output}`);
    assert.equal(dangling.stdout, '', 'and must answer no figure at all');
    assert.equal(dangling.stderr, 'required: --addon <name>\n');

    const both = await soc(['pace', '--addon', mine, '--network', 'linkedin']);
    assert.equal(both.code, 2, `--addon with --network must exit 2, got ${both.code}:\n${both.output}`);
    assert.equal(both.stdout, '', 'answering one flag and dropping the other is the defect being fixed');
  });

test('the limit flags refuse a trailing, non-numeric or negative value and write nothing; none clears one limit and leaves the other',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The flag-binding class (scout-23) on the two new flags, where the field that would silently
    // keep its old value is the operator's own ceiling: a mistyped `--daily-cap` must be a usage
    // refusal, never a no-op that leaves the add-on running at the previous number.
    const name = 'runner-limit-flags';
    await socOk(['addon', '--name', name, '--note', 'both limits set', '--daily-cap', '5', '--min-gap-min', '15']);
    const seeded = await addonRow(name);
    assert.equal(seeded.daily_cap, 5);
    assert.equal(seeded.min_gap_min, 15);

    for (const [args, stderr] of [
      [['--daily-cap'], 'required: --daily-cap <n> or none\n'],
      [['--min-gap-min'], 'required: --min-gap-min <n> or none\n'],
    ]) {
      const r = await soc(['addon', '--name', name, ...args]);
      assert.equal(r.code, 2, `${args[0]} as the last token must exit 2, got ${r.code}:\n${r.output}`);
      assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
      assert.equal(r.stderr, stderr, 'the refusal must name the missing value, like every other usage refusal in soc');
      assert.deepEqual(await addonRow(name), seeded, 'a refused upsert must change nothing');
    }

    for (const bad of ['abc', '-3', '1.5']) {
      const r = await soc(['addon', '--name', name, '--daily-cap', bad]);
      assert.equal(r.code, 2, `--daily-cap ${bad} must exit 2, got ${r.code}:\n${r.output}`);
      assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
      assert.match(r.stderr, /--daily-cap ".*": expected a non-negative whole number, or none/);
      assert.deepEqual(await addonRow(name), seeded, 'a refused upsert must change nothing');
    }
    const shifted = await soc(['addon', '--name', name, '--daily-cap', '--note', 'x']);
    assert.equal(shifted.code, 2, `the next flag bound as the value must be refused, got ${shifted.code}`);
    assert.deepEqual(await addonRow(name), seeded, 'and must change nothing');

    // Omitting a flag leaves that limit alone — the scout-41 trap, avoided here for the same
    // reason it is avoided for --enabled: an unrelated edit must not lift a ceiling.
    await socOk(['addon', '--name', name, '--note', 'a corrected note']);
    const noted = await addonRow(name);
    assert.equal(noted.note, 'a corrected note', 'the note must be updated');
    assert.equal(noted.daily_cap, 5, 'a note-only edit must leave the cap alone');
    assert.equal(noted.min_gap_min, 15, 'and must leave the gap alone');

    // `none` clears exactly one limit.
    const cleared = JSON.parse((await socOk(['addon', '--name', name, '--daily-cap', 'none'])).stdout);
    assert.equal(cleared.daily_cap, null, '--daily-cap none must clear the cap');
    assert.equal(cleared.min_gap_min, 15, 'and must leave the other limit standing');
    const row = await addonRow(name);
    assert.equal(row.daily_cap, null);
    assert.equal(row.min_gap_min, 15);
    assert.equal(row.note, 'a corrected note', 'clearing a limit must not disturb the note');
    assert.equal((await socOk(['addon', '--name', name, '--min-gap-min', 'none'])).code, 0);
    assert.equal((await addonRow(name)).min_gap_min, null, '--min-gap-min none must clear the gap');
  });

test('a paused add-on with limits reports the PAUSE, not a limit', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // The enabled check runs first, deliberately: the pause is the fact the operator acted on, and
  // telling them about a cap instead would send them to the wrong dial.
  const name = 'runner-paused-with-limits';
  await socOk(['addon', '--name', name, '--daily-cap', '0', '--min-gap-min', '60']);
  await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
  await approvedDraft('work withheld from a paused add-on that also has limits');

  const r = await soc(['approved', '--addon', name]);
  assert.equal(r.code, 3, `a paused add-on must be refused with exit 3, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
  assert.match(r.stderr, new RegExp(`add-on "${name}" is paused`), 'the pause must be the reported reason');
  assert.ok(r.stderr.includes(PAUSE_REASON), 'and must carry the operator reason');
  assert.doesNotMatch(r.stderr, /its cap is|its gap is/,
    'a limit must not be reported in place of the pause the operator set');

  // Pausing and resuming must not disturb either limit.
  const row = await addonRow(name);
  assert.equal(row.daily_cap, 0, 'pausing must leave the cap alone');
  assert.equal(row.min_gap_min, 60, 'and the gap alone');
  await socOk(['addon', '--name', name, '--enabled', 'true']);
  const resumed = await addonRow(name);
  assert.equal(resumed.daily_cap, 0, 'resuming must leave the cap alone');
  assert.equal(resumed.min_gap_min, 60, 'and the gap alone');
});

test('export -> clean database -> import restores a paused add-on still paused, and the restore is re-runnable',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `soc export` is `select *`, so the new table and its new columns ride out for free;
    // `bin/import.mjs` inserts an explicit column list per table, so a missing leg restores
    // NOTHING with exit 0 and no warning — measured before the leg existed: `addons.jsonl`
    // written, `count(*) from addons` = 0 after the restore. Measured again with the leg but
    // WITHOUT the two limit columns: exit 0 and every add-on back to daily_cap NULL /
    // min_gap_min NULL, i.e. silently UNLIMITED — the direction that loses the operator's own
    // ceiling. Every half of the registry ships together.
    const name = 'runner-round-trip';
    await socOk(['addon', '--name', name, '--note', 'survives a restore',
      '--daily-cap', '7', '--min-gap-min', '15']);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    // A second add-on with ONE limit set, so the restore is pinned to carry a NULL limit as NULL
    // rather than as the other add-on's number or as 0.
    await socOk(['addon', '--name', 'runner-round-trip-partial', '--daily-cap', '3']);

    const snap = () => sql(`select name, enabled, note, daily_cap, min_gap_min,
                                   disabled_reason, disabled_at, created_at
                              from addons order by name`);
    const before = await snap();
    assert.ok(before.some(r => r.name === name && r.enabled === false), 'the seed did not pause');

    const exported = await socOk(['export', '--dir', seedDir]);
    assert.match(exported.stdout, /exported to/);
    const dumped = fs.readFileSync(path.join(seedDir, 'addons.jsonl'), 'utf8')
      .trim().split('\n').map(l => JSON.parse(l)).find(r => r.name === name);
    assert.equal(dumped.enabled, false, 'soc export did not carry the flag out');
    assert.equal(dumped.disabled_reason, PAUSE_REASON, 'soc export did not carry the reason out');
    assert.equal(dumped.daily_cap, 7, 'soc export did not carry the cap out');
    assert.equal(dumped.min_gap_min, 15, 'soc export did not carry the gap out');

    await sql('truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
    assert.equal((await snap()).length, 0, 'the registry must be empty before the restore');

    const imported = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
    assert.deepEqual(await snap(), before,
      'the restored registry differs from the exported one: a missing import leg drops it silently');

    const again = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(again.code, 0, `the second restore must still exit 0:\n${again.output}`);
    assert.deepEqual(await snap(), before, 'a re-run of the same restore must change nothing');

    const restored = await addonRow(name);
    assert.equal(restored.daily_cap, 7, 'a restore must not return an add-on to an unlimited cap');
    assert.equal(restored.min_gap_min, 15, 'nor to an unlimited gap');
    assert.equal((await addonRow('runner-round-trip-partial')).min_gap_min, null,
      'and a limit that was never set must come back NULL, not 0');

    const r = await soc(['approved', '--addon', name]);
    assert.equal(r.code, 3, `a restored add-on must still be paused, got ${r.code}:\n${r.output}`);
    assert.ok(r.stderr.includes(PAUSE_REASON), 'and must still carry the operator reason');
  });

test('soc help documents the registry verbs, the --addon flag and the two limit flags', { timeout: 60_000 }, async t => {
  // The one place an add-on author looks. Before slice 4 the help text contained no "addon" string
  // at all, so neither the registration step nor the operator's stop was discoverable; the limits
  // are the same question one level down ("what number am I being held to, and where do I read
  // it?").
  const r = await runCli(socPath, ['help']);
  assert.equal(r.code, 0, `soc help failed:\n${r.output}`);
  const lines = r.stdout.split('\n');
  const approved = lines.find(l => l.trim().startsWith('approved'));
  assert.ok(approved, `the help must still carry an "approved" line:\n${r.stdout}`);
  assert.ok(approved.includes('--addon'), `the approved line must name --addon:\n${approved}`);
  for (const word of ['cap', 'gap']) {
    assert.ok(approved.includes(word),
      `the approved line must say that a limit also withholds work (${word}):\n${approved}`);
  }

  const addon = lines.find(l => l.trim().startsWith('addon '));
  assert.ok(addon, `the help must carry an "addon" line:\n${r.stdout}`);
  for (const f of ['--name', '--note', '--enabled', '--reason', '--daily-cap', '--min-gap-min']) {
    assert.ok(addon.includes(f), `the addon line must name ${f}:\n${addon}`);
  }
  assert.ok(addon.includes('none'), `the addon line must say how a limit is cleared:\n${addon}`);
  assert.ok(lines.some(l => l.trim().startsWith('addons')), `the help must carry an "addons" line:\n${r.stdout}`);

  const pace = lines.find(l => l.trim().startsWith('pace'));
  assert.ok(pace, `the help must carry a "pace" line:\n${r.stdout}`);
  assert.ok(pace.includes('--addon'),
    `the pace line must name --addon: before this slice the flag was accepted and discarded:\n${pace}`);
});
