// Pins the ATTRIBUTION of a report: which add-on filed it (`interactions.addon` and `ledger.addon`
// in schema.sql, written by bin/soc.mjs#commands.sent / #commands.inbound, restored by
// bin/import.mjs).
//
// What it used to do, measured at 88c1c5a: slice 4 gave an add-on an identity (the `addons` table,
// `soc addon`, and the registry gate on the hand-out path `commands.approved`), and the REPORT path
// never consulted it. `addons.name` was the only add-on name in all eight tables — neither `ledger`
// nor `interactions` carried one — and because lib/cli.mjs#makeFlag only reads a flag somebody asks
// for, `soc sent 1 --url … --addon runner-a` exited 0 and discarded the name silently. So no report
// said who made it, and the per-day and per-gap limits that `schema.sql`'s own `addons` comment
// calls "the next slice" had nothing to count: `select count(*) from ledger where addon = 'runner-a'`
// could not be written, and a per-add-on cap would have counted every add-on's sends against each one.
//
// Seven properties are pinned here, and every assertion is on ROWS and EXIT CODES, never on stdout
// prose — a name stored or dropped is invisible in the output text either way:
//
//   * the schema. `schema.sql` is the only way the schema changes and `soc migrate` applies the whole
//     file, so the two new columns must be safe on a database that already holds rows, and the rows
//     written before attribution existed must read NULL rather than anything invented.
//   * the writes. An attributed `sent` puts the name on BOTH rows the report creates (the ledger row
//     AND the out-interaction) — the ledger half is what makes `select addon, count(*) from ledger
//     group by addon` answerable, the interactions half is what attributes the message itself.
//   * the guard. An UNREGISTERED name is refused with exit 3 and writes nothing — no ledger row, no
//     interaction — and leaves the draft `approved`, so the add-on's retry succeeds once it
//     registers. A typo must never be stored as an identity.
//   * the control that keeps the gate off the reporting path: a PAUSED add-on's report still succeeds
//     and is attributed. It may already have published the message, and refusing the report would
//     lose a send from the ledger for good — it cannot retry while paused. Only `soc approved
//     --addon` refuses a paused add-on.
//   * the flag binding. makeFlag returns undefined when the flag is the LAST token, so a naive
//     `flag('addon')` would store NULL for `soc sent 1 --url x --addon` without a word. Both commands
//     ask whether the token is present and then insist on a value: exit 2, nothing written.
//   * compatibility. Bare `sent` / `inbound` store NULL and are otherwise unchanged — the pin for the
//     existing add-on, scout-ext/lib/scout.mjs#markSent, which calls `soc(['sent', id, '--url', url,
//     '--outcome', outcome])` and names nobody. The flag is optional by decision.
//   * the restore half. `soc export` is `select *`, so the new columns ride out for free, while
//     `bin/import.mjs` inserts an EXPLICIT column list per table — so a column left out of those two
//     lists is dropped on restore with exit 0 and no warning, the class this project has paid for
//     five times (scout-20/34 ledger, scout-57/62 drafts, scout-14/61 leads, scout-99 campaigns,
//     scout-110). Both halves ship together.
//
// Attribution records a CLAIM, not a proof of identity: an add-on states its own name, exactly as on
// `soc approved --addon`. Nothing in the database enforces more than the foreign key on
// `addons(name)`, and the only thing that keeps that key from being hit is the refusal pinned here.
//
// Runner — built-in node:test, no extra dependency (the convention of test/soc-addon-registry.test.mjs
// and test/soc-inbound-idempotent.test.mjs). A real Postgres is needed: every claim is about rows.
// This suite creates its own scratch database from schema.sql and drops it again. DSN search order:
// TEST_DATABASE_URL, then the usual local ones; with no live Postgres these tests are skipped honestly.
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

// The export directory is temporary: the round-trip example never touches ./data.
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-report-attribution-'));

const SCRATCH_DB = `scout_soc_report_attribution_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

// An explicit --ts keeps the inbound examples deterministic: the default ts is UTC to the minute and
// is part of the defaulted id, so a pair of calls straddling a minute boundary would otherwise be two
// different reports by construction (test/soc-inbound-idempotent.test.mjs pins that digest).
const TS = '2026-05-06 11:22';
const PERSON = 'p-report-attribution';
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

// Run a CLI (soc/import) against the scratch database. stdout and stderr are kept apart: which stream
// a message goes to is part of the contract (a refusal is on stderr, the report on stdout).
function runCli(script, args, env = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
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

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// An approved draft: created the way the console can and then moved with SQL, because approving is
// the web surface's job (exactly as test/soc-sent-atomic.test.mjs and test/soc-addon-registry.test.mjs
// seed it). Each draft carries its own note, which becomes the ledger row's topic — that is how an
// example finds its own ledger row without depending on ids.
async function approvedDraft(body) {
  const r = await socOk(['add', '--network', 'linkedin', '--kind', 'comment', '--note', body,
    '--body', body, '--status', 'waiting']);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  return id;
}

const draftStatus = async id => (await sql(`select status from drafts where id = $1`, [id]))[0].status;
const ledgerFor = async topic => (await sql(`select id, topic, url, outcome, addon from ledger where topic = $1`, [topic]));
const outFor = async id => (await sql(
  `select id, direction, draft_id, addon from interactions where direction = 'out' and draft_id = $1`, [id]));
const inFor = async post => (await sql(
  `select id, direction, text, note, addon from interactions where direction = 'in' and post_url = $1 order by id`, [post]));

const counts = async () => (await sql(
  `select (select count(*)::int from ledger) l, (select count(*)::int from interactions) i`))[0];

function report({ text = 'thanks, that is exactly what we needed', post, extra = [] }) {
  return ['inbound', '--network', 'linkedin', '--person', PERSON, '--url', post,
    '--text', text, '--ts', TS, ...extra];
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — report attribution checks skipped';

test('running the schema twice adds both addon columns, nullable, and leaves existing rows untouched reading NULL',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // Attribution is PROSPECTIVE: every row written before it landed reads NULL, correctly — Scout
    // genuinely does not know who filed those reports, and no backfill can invent it. A report filed
    // with no flag reads NULL for the same reason. The second migrate of the day must not be the one
    // that breaks production, so a database holding rows is migrated again here.
    const topic = 'migrate twice with attribution in the file';
    const id = await approvedDraft(topic);
    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/pre-attribution']);
    const beforeLedger = await sql(`select * from ledger where topic = $1`, [topic]);
    const beforeOut = await sql(`select * from interactions where direction = 'out' and draft_id = $1`, [id]);
    assert.equal(beforeLedger.length, 1, 'the seed report did not write a ledger row');
    assert.equal(beforeLedger[0].addon, null, 'a report filed with no --addon reads NULL, not a guess');
    assert.equal(beforeOut[0].addon, null, 'and so does the out-interaction it wrote');

    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);

    assert.deepEqual(await sql(`select * from ledger where topic = $1`, [topic]), beforeLedger,
      'a repeated migrate must leave every existing ledger row exactly as it was');
    assert.deepEqual(await sql(`select * from interactions where direction = 'out' and draft_id = $1`, [id]), beforeOut,
      'a repeated migrate must leave every existing interaction exactly as it was');

    const cols = await sql(
      `select table_name, is_nullable, data_type, column_default from information_schema.columns
        where column_name = 'addon' and table_name in ('interactions','ledger') order by table_name`);
    assert.deepEqual(cols, [
      { table_name: 'interactions', is_nullable: 'YES', data_type: 'text', column_default: null },
      { table_name: 'ledger', is_nullable: 'YES', data_type: 'text', column_default: null },
    ], 'one nullable, defaultless text column per report table — NULL is the honest unattributed reading');
  });

test('an attributed sent stores the name on BOTH the ledger row and the out-interaction',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // Two writes, two assertions: the interactions half is what attributes the message AND what the
    // per-add-on limits count (it carries `draft_id`, so it reaches `drafts.sent_at`); the ledger
    // half is what makes `select addon, count(*) from ledger group by addon` answerable. Dropping
    // the parameter from either insert is invisible in the command's output — `soc sent` reports
    // the same JSON either way.
    const name = 'runner-attributed-sent';
    const topic = 'an attributed send';
    await socOk(['addon', '--name', name, '--note', 'the linkedin runner']);
    const id = await approvedDraft(topic);

    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/attributed',
      '--outcome', 'posted', '--addon', name]);

    const ledger = await ledgerFor(topic);
    assert.equal(ledger.length, 1, 'the report must write exactly one ledger row');
    assert.equal(ledger[0].addon, name, 'the ledger row must carry the add-on that filed the report');

    const out = await outFor(id);
    assert.equal(out.length, 1, 'the report must write exactly one out-interaction');
    assert.equal(out[0].addon, name, 'the out-interaction must carry the add-on that filed the report');

    assert.equal(await draftStatus(id), 'sent', 'and the report must still do its own job');
  });

test('an attributed inbound stores the name on the in-interaction', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const name = 'runner-attributed-inbound';
  const post = 'https://linkedin.example/posts/attributed-reply';
  await socOk(['addon', '--name', name, '--note', 'the one that reads replies']);

  const r = await socOk(report({ post, extra: ['--addon', name] }));
  assert.equal(JSON.parse(r.stdout).inserted, true, 'the seed report did not insert');

  const rows = await inFor(post);
  assert.equal(rows.length, 1, 'the report must write exactly one in-interaction');
  assert.equal(rows[0].addon, name, 'the in-interaction must carry the add-on that filed the report');
});

test('an unregistered name on sent exits 3, writes nothing, leaves the draft approved — and the retry succeeds once registered',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // A typo must never be stored as an identity, and refusing is only safe because this report is a
    // transaction: the rollback leaves the draft `approved`, so the add-on's retry works. If the
    // refusal did not roll back, the draft would be `sent` with no ledger row and no out-interaction,
    // and no command in this project can put such a row back (`soc sent` and `soc revise` both refuse
    // a sent draft).
    const name = 'runner-registered-later';
    const topic = 'a send from a name Scout does not know yet';
    const id = await approvedDraft(topic);
    const before = await counts();

    const r = await soc(['sent', String(id), '--url', 'https://linkedin.example/posts/unknown-name',
      '--addon', name]);
    assert.equal(r.code, 3, `an unregistered name must be refused with exit 3, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(r.stderr, new RegExp(`add-on "${name}" is not registered`), 'the refusal must name the add-on');
    assert.match(r.stderr, new RegExp(`soc addon --name "${name}"`), 'and must say how to register it');

    assert.deepEqual(await counts(), before, 'the refused report must write no ledger row and no interaction');
    assert.equal(await draftStatus(id), 'approved',
      'the refused report must leave the draft approved, or the add-on can never retry it');

    await socOk(['addon', '--name', name, '--note', 'registered after the refusal']);
    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/unknown-name', '--addon', name]);
    assert.equal(await draftStatus(id), 'sent', 'the retry after registering must succeed');
    assert.equal((await ledgerFor(topic))[0].addon, name, 'and must be attributed');
    assert.equal((await outFor(id))[0].addon, name, 'on both rows');
  });

test('an unregistered name on inbound exits 3 and writes no row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // The same refusal on the untransactional command: `commands.inbound` is a single pooled insert
  // with no `cli` and nothing to roll back, so the guard runs BEFORE the insert instead.
  const post = 'https://linkedin.example/posts/unknown-name-reply';
  const before = await counts();

  const r = await soc(report({ post, extra: ['--addon', 'never-registered'] }));
  assert.equal(r.code, 3, `an unregistered name must be refused with exit 3, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
  assert.match(r.stderr, /add-on "never-registered" is not registered/, 'the refusal must name the add-on');

  assert.deepEqual(await inFor(post), [], 'the refused report must write no in-interaction');
  assert.deepEqual(await counts(), before, 'and must write nothing anywhere else either');
});

test('a PAUSED add-on reports successfully and is attributed: the gate stays on the hand-out path only',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The control. A paused add-on may already have PUBLISHED the message, and it cannot retry while
    // paused, so refusing its report would lose that send from the ledger permanently. `soc approved
    // --addon x` keeps refusing it (pinned in test/soc-addon-registry.test.mjs); the two reports keep
    // succeeding, and both are attributed.
    const name = 'runner-paused-but-reporting';
    const topic = 'a send reported by a paused add-on';
    const post = 'https://linkedin.example/posts/paused-reply';
    await socOk(['addon', '--name', name, '--note', 'the misbehaving one']);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    assert.equal((await soc(['approved', '--addon', name])).code, 3,
      'the seed did not pause: the hand-out path must already refuse this add-on');

    const id = await approvedDraft(topic);
    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/paused-send', '--addon', name]);
    assert.equal((await ledgerFor(topic))[0].addon, name,
      'a paused add-on`s send must still reach the ledger, attributed');
    assert.equal((await outFor(id))[0].addon, name, 'and its out-interaction too');

    await socOk(report({ post, extra: ['--addon', name] }));
    assert.equal((await inFor(post))[0].addon, name, 'and its reply report as well');
  });

test('bare sent and bare inbound store NULL: the compatibility pin for the existing add-on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // scout-ext/lib/scout.mjs#markSent calls `soc(['sent', id, '--url', url, '--outcome', outcome])`
    // and names no add-on; nothing in scout-ext mentions an add-on at all. The flag is optional by
    // decision, so both reports must be unchanged without it — and must store NULL rather than
    // anything invented.
    const topic = 'a send from the add-on that names nobody';
    const post = 'https://linkedin.example/posts/unattributed-reply';
    const id = await approvedDraft(topic);

    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/unattributed', '--outcome', 'posted']);
    const ledger = await ledgerFor(topic);
    assert.equal(ledger.length, 1, 'the report must still write its ledger row');
    assert.equal(ledger[0].addon, null, 'an unnamed reporter stores NULL on the ledger row');
    assert.equal(ledger[0].outcome, 'posted', 'and the rest of the report is unchanged');
    assert.equal((await outFor(id))[0].addon, null, 'and NULL on the out-interaction');
    assert.equal(await draftStatus(id), 'sent');

    await socOk(report({ post }));
    const rows = await inFor(post);
    assert.equal(rows.length, 1, 'the reply report must still write its row');
    assert.equal(rows[0].addon, null, 'an unnamed reporter stores NULL on the in-interaction');
  });

test('--addon as the last token exits 2 on both reports and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // The flag-binding trap, and the only example that catches it. lib/cli.mjs#makeFlag returns
  // undefined for a flag in the last position, so a naive `const addon = flag('addon')` would make
  // this call store NULL with exit 0 — an add-on that believes it is identified, and a ledger that
  // says nobody sent the message. Asking whether the token is present and then insisting on a value
  // fails safe. The usage refusal on `sent` also has to land BEFORE the writes: the connection it
  // drops is rolled back by the server, so the draft stays approved.
  const name = 'runner-flag-trap';
  const topic = 'a send that must not lose its attribution to a dangling flag';
  const post = 'https://linkedin.example/posts/dangling-reply';
  await socOk(['addon', '--name', name]);
  const id = await approvedDraft(topic);
  const before = await counts();

  const dangling = await soc(['sent', String(id), '--url', 'https://linkedin.example/posts/dangling', '--addon']);
  assert.equal(dangling.code, 2, `a dangling --addon must exit 2, got ${dangling.code}:\n${dangling.output}`);
  assert.equal(dangling.stdout, '', 'a usage refusal prints nothing on stdout');
  assert.equal(dangling.stderr, 'required: --addon <name>\n',
    'the refusal must name the missing value, like every other usage refusal in soc');
  assert.equal(await draftStatus(id), 'approved', 'and must leave the draft approved');

  const danglingIn = await soc(report({ post, extra: ['--addon'] }));
  assert.equal(danglingIn.code, 2, `a dangling --addon must exit 2, got ${danglingIn.code}:\n${danglingIn.output}`);
  assert.equal(danglingIn.stdout, '', 'a usage refusal prints nothing on stdout');
  assert.equal(danglingIn.stderr, 'required: --addon <name>\n', 'and must name the missing value');

  assert.deepEqual(await counts(), before, 'neither refusal may write a ledger row or an interaction');
});

test('an identical inbound retry stores one row, answers inserted:false, and keeps its attribution',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The retry convention `commands.inbound` already follows (pinned in
    // test/soc-inbound-idempotent.test.mjs) must survive attribution: `addon` is deliberately NOT part
    // of the id digest — who reported a reply does not make it a different reply — and `on conflict
    // (id) do nothing` updates no column, so the first report's name stands.
    const name = 'runner-retrying';
    const post = 'https://linkedin.example/posts/retried-reply';
    await socOk(['addon', '--name', name]);

    const first = await socOk(report({ post, extra: ['--addon', name] }));
    const firstJson = JSON.parse(first.stdout);
    assert.equal(firstJson.inserted, true, 'the first report must insert');

    const second = await socOk(report({ post, extra: ['--addon', name] }));
    const secondJson = JSON.parse(second.stdout);
    assert.equal(secondJson.id, firstJson.id, 'the retry must mint the same id, not a new one');
    assert.equal(secondJson.inserted, false, 'and must report that the row was already in');

    const rows = await inFor(post);
    assert.equal(rows.length, 1, 'the same report twice must store one row');
    assert.equal(rows[0].addon, name, 'and must keep its attribution');
  });

test('select addon, count(*) from ledger group by addon answers: the attribution a per-add-on limit is built on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The point of the slice. Before it, every add-on's sends were indistinguishable, so a per-add-on
    // cap would have counted all of them against each one. Two add-ons send here and the counts must
    // come apart; the unattributed rows other examples wrote group under NULL, which is honest.
    //
    // NOTE on what the limits added in scout-119 actually read: they count through
    // `interactions.addon`, not `ledger.addon`, because the out-interaction carries `draft_id` and
    // therefore reaches `drafts.sent_at` -- the one timestamptz clock in the chain, while
    // `ledger.at` is text whose cast is read in the server's timezone. Both columns are written by
    // the same report, so this example still pins the attribution the limits rest on; the query
    // they run is pinned in test/soc-addon-registry.test.mjs.
    const a = 'runner-counted-a';
    const b = 'runner-counted-b';
    await socOk(['addon', '--name', a]);
    await socOk(['addon', '--name', b]);
    for (const [name, n] of [[a, 2], [b, 1]]) {
      for (let k = 0; k < n; k++) {
        const topic = `counted send ${name} ${k}`;
        const id = await approvedDraft(topic);
        await socOk(['sent', String(id), '--url', `https://linkedin.example/posts/counted-${name}-${k}`,
          '--addon', name]);
      }
    }

    const rows = await sql(`select addon, count(*)::int as n from ledger group by addon order by addon`);
    const byName = Object.fromEntries(rows.map(r => [r.addon, r.n]));
    assert.equal(byName[a], 2, `${a} must be credited with its own two sends, got ${JSON.stringify(byName)}`);
    assert.equal(byName[b], 1, `${b} must be credited with exactly one, got ${JSON.stringify(byName)}`);
    assert.ok(rows.some(r => r.addon === null), 'the reports filed with no name must group under NULL');
  });

test('export -> clean database -> import preserves addon on both tables, and the restore is re-runnable',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `soc export` is `select *`, so the new columns ride out for free; `bin/import.mjs` inserts an
    // EXPLICIT column list per table, so a column missing from one of those lists is dropped on
    // restore with exit 0 and no warning — the project's own recurring defect (scout-20/34 ledger,
    // scout-57/62 drafts, scout-14/61 leads, scout-99 campaigns, scout-110). This example truncates
    // every table, so it runs last.
    const name = 'runner-round-trip';
    const topic = 'a send that must survive a restore attributed';
    const post = 'https://linkedin.example/posts/round-trip-reply';
    await socOk(['addon', '--name', name, '--note', 'survives a restore']);
    const id = await approvedDraft(topic);
    await socOk(['sent', String(id), '--url', 'https://linkedin.example/posts/round-trip', '--addon', name]);
    await socOk(report({ post, extra: ['--addon', name] }));

    const snapLedger = () => sql(`select id, at, network, topic, url, outcome, addon from ledger order by id`);
    const snapInter = () => sql(`select id, direction, addon from interactions order by id`);
    const beforeLedger = await snapLedger();
    const beforeInter = await snapInter();
    assert.ok(beforeLedger.some(r => r.topic === topic && r.addon === name), 'the seed send is not attributed');
    assert.ok(beforeInter.some(r => r.direction === 'in' && r.addon === name), 'the seed reply is not attributed');

    const exported = await socOk(['export', '--dir', seedDir]);
    assert.match(exported.stdout, /exported to/);
    const dumpedLedger = fs.readFileSync(path.join(seedDir, 'ledger.jsonl'), 'utf8')
      .trim().split('\n').map(l => JSON.parse(l)).find(r => r.topic === topic);
    assert.equal(dumpedLedger.addon, name, 'soc export did not carry the ledger attribution out');

    await sql('truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
    assert.equal((await snapLedger()).length, 0, 'the ledger must be empty before the restore');

    const imported = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
    assert.deepEqual(await snapLedger(), beforeLedger,
      'the restored ledger differs from the exported one: a column missing from the import leg drops it silently');
    assert.deepEqual(await snapInter(), beforeInter,
      'the restored interactions differ from the exported ones: the attribution was dropped on restore');

    const again = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(again.code, 0, `the second restore must still exit 0:\n${again.output}`);
    assert.deepEqual(await snapLedger(), beforeLedger, 'a re-run of the same restore must change nothing');
    assert.deepEqual(await snapInter(), beforeInter, 'on either table');
  });
