// Pins the unknown-flag refusal on the EIGHT add-on contract commands of bin/soc.mjs -- `approved`,
// `show`, `pace`, `sent`, `failed`, `inbound`, `addon`, `addons`.
//
// What it is for. lib/cli.mjs#makeFlag is a lookup (`rest.indexOf('--' + name)`) that never looks
// at any other token, and every command that reads `--addon` looked only for that one token
// (`rest.includes('--addon')`, then `flag('addon')`), never at the rest of the line. So before the
// contract's flag table (CONTRACT_FLAGS in bin/soc.mjs) a flag NAME nobody read was the same as no
// flag at all: `soc approved --addonn runner-a` handed out the queue at exit 0 with a PAUSED add-on,
// and `soc sent <id> --url … --addonn runner-a` stored the send with `ledger.addon` NULL -- counted
// against no add-on's cap. A misspelled VALUE was already refused (exit 3, unregistered), so the
// asymmetry was the defect: the name was unchecked and the value was not. This file pins the
// refusal that closes it.
//
// Two groups, on the convention of the sibling suites:
//
//   * NO DATABASE (dummy DATABASE_URL, which env wins over a developer's .env and which is never
//     connected to -- test/addon-contract-doc.test.mjs's harness). Every claim here is about exit
//     codes, streams and ordering, and the dummy DSN is what proves "no database access": the
//     dummy URL is deterministic in all worlds -- no database yields ECONNREFUSED, a live one
//     rejects the `dummy` login -- so a command that reached the pool would end on the failed
//     connection at exit 1, never on a clean exit 2. The accepted-flag list is read back out of
//     that refusal line and compared with `soc help`, so the table in bin/soc.mjs cannot drift from
//     the synopsis an add-on author reads.
//   * WITH A DATABASE (TEST_DATABASE_URL, else the usual local DSNs; skipped honestly without one).
//     The two behaviours the defect was measured through, on rows: a misspelled `--addon` on
//     `soc approved` hands nothing out even to a paused add-on, and on `soc sent` writes no ledger
//     row and leaves the draft `approved`, so the add-on's own retry with the right spelling works.
//
// Both groups fail if the check is removed from the dispatch: without it every unknown-flag example
// reaches either the database (exit 1) or the command's own argument check (a different stderr
// line), and the paused add-on is handed the queue at exit 0.
//
// Runner — built-in node:test, no extra dependency (the convention of test/soc-cli.test.mjs).
//
// Run: npm test   (or: node --test test/soc-unknown-flag.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync, spawn } from 'node:child_process';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const SOC = path.join(repoRoot, 'bin', 'soc.mjs');

// The eight commands of the add-on contract (docs/add-ons.md, its `contract:commands` table).
const CONTRACT = ['approved', 'show', 'pace', 'sent', 'failed', 'inbound', 'addon', 'addons'];
// A flag no command accepts, so every example below is an UNKNOWN one by construction.
const UNKNOWN = '--no-such-flag';

// `soc help` and the refusal lines need no database. The dummy URL only satisfies
// lib/db.mjs#loadEnv so the command can start; it is never connected to, and env wins over a
// developer's .env either way.
const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' };

const socSync = (...args) =>
  spawnSync(process.execPath, [SOC, ...args], { env: DUMMY_ENV, timeout: 10_000, encoding: 'utf8' });

// `soc help`, one entry per line and trimmed: `<command> [flags]   <synopsis>`.
function helpLines() {
  const r = socSync('help');
  assert.equal(r.status, 0, `soc help must exit 0, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stderr, '', `soc help prints nothing on stderr, got:\n${r.stderr}`);
  return r.stdout.split('\n').map(line => line.trim());
}

// The flags a command's `soc help` line names, in the line's order. The synopsis ends at the first
// run of two or more spaces, which is where every described line puts its prose (`show <id>` and
// `addons` carry none, so the whole line is the synopsis). Every `--word` in the synopsis is a flag
// the line names -- including the ones inside brackets, `[--daily-cap <n>|none]`.
function helpFlags(command) {
  const line = helpLines().find(l => l === command || l.startsWith(command + ' '));
  assert.ok(line, `soc help should carry a ${command} line`);
  return [...line.split(/\s{2,}/)[0].matchAll(/--[a-z][a-z-]*/g)].map(m => m[0]);
}

// The accepted list out of a refusal line: `…; accepted: --url --outcome --addon`, or `none`.
function acceptedFromRefusal(stderr) {
  const m = /; accepted: (.*)$/.exec(stderr.trimEnd());
  assert.ok(m, `the refusal should name the flags the command accepts, got:\n${stderr}`);
  return m[1] === 'none' ? [] : m[1].split(' ');
}

test('each contract command refuses a flag it does not accept: exit 2, nothing on stdout, one stderr line naming the flag', () => {
  for (const command of CONTRACT) {
    const r = socSync(command, UNKNOWN);
    assert.equal(r.status, 2, `soc ${command} ${UNKNOWN} must exit 2, got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout, '', `soc ${command} ${UNKNOWN} must print nothing on stdout`);
    assert.match(r.stderr, new RegExp(`^unknown flag ${UNKNOWN} for ${command}; accepted: `),
      'the refusal must name the unknown flag and the command it was given to');
    assert.equal(r.stderr.trimEnd().split('\n').length, 1, `the refusal must be one line, got:\n${r.stderr}`);
  }
});

test('the refusal fires before the command\'s own argument checks and before the database', () => {
  // No id and no --url: were the check after the command's own validation this would be
  // `required: id`. The dummy DATABASE_URL is never connected to, and a call that reached the pool
  // would end on the failed connection at exit 1 -- so exit 2 with this line is also the proof that
  // the refusal touched no database.
  const r = socSync('sent', UNKNOWN);
  assert.equal(r.status, 2, `an unknown flag must exit 2, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /^unknown flag --no-such-flag for sent; accepted: /);
  assert.doesNotMatch(r.stderr, /required: id/,
    'the flag check runs in the dispatch, before the command function and its own guards');
});

test('a value that begins with "--" is read as the value of the flag before it, not as an unknown flag', () => {
  // `--not-a-flag` follows `--daily-cap`, a flag `soc addon` accepts, so it is that flag's VALUE --
  // and the command's own value check is what refuses it. A naive walk that treated every `--x`
  // token as a flag would answer `unknown flag --not-a-flag for addon` here instead: a real reason,
  // note or text beginning with `--` must never be misread as a flag.
  const r = socSync('addon', '--name', 'runner-a', '--daily-cap', '--not-a-flag');
  assert.equal(r.status, 2, `a non-numeric cap must exit 2, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
  assert.match(r.stderr, /--daily-cap "--not-a-flag": expected a non-negative whole number, or none/,
    'the token must reach the command as --daily-cap\'s value');
  assert.doesNotMatch(r.stderr, /unknown flag/,
    'a value that looks like a flag must not be refused as one');
});

test('each contract command\'s accepted list equals the flags its soc help line names', () => {
  // The table in bin/soc.mjs (CONTRACT_FLAGS) and the synopsis an add-on author reads are two
  // spellings of one contract; comparing them is what keeps a flag added to one and not the other
  // from passing every other test in this file.
  for (const command of CONTRACT) {
    const r = socSync(command, UNKNOWN);
    assert.equal(r.status, 2, `soc ${command} ${UNKNOWN} must exit 2, got ${r.status}`);
    assert.deepEqual(acceptedFromRefusal(r.stderr).sort(), helpFlags(command).sort(),
      `soc ${command}: the flags bin/soc.mjs accepts must be exactly the flags its soc help line names`);
  }
});

// ---------------------------------------------------------------------------
// The database group. A real Postgres is needed: these claims are about rows. The suite creates
// its own scratch database from schema.sql and drops it again. DSN search order:
// TEST_DATABASE_URL, then the usual local ones; with no live Postgres these are skipped honestly.
// ---------------------------------------------------------------------------

const SCRATCH_DB = `scout_soc_unknown_flag_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

const PAUSE_REASON = 'posting the same comment twice on every retry';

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

// Run `soc` against the scratch database. stdout and stderr are kept apart: which stream a message
// goes to is part of the contract (the refusal is on stderr, the queue on stdout).
function runSoc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [SOC, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, SCOUT_DATA_DIR: os.tmpdir() },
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
  const r = await runSoc(args);
  assert.equal(r.code, 0, `soc ${args.join(' ')} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful call prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// An approved draft: created the way the console can and then moved with SQL, because approving is
// the web surface's job (exactly as test/soc-addon-registry.test.mjs and test/soc-sent-atomic.test.mjs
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

  const migrated = await runSoc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — unknown-flag row checks skipped';

test('a misspelled --addon on soc approved exits 2 and hands nothing out, even to a PAUSED add-on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);

    const name = 'paused-runner';
    await socOk(['addon', '--name', name]);
    await socOk(['addon', '--name', name, '--enabled', 'false', '--reason', PAUSE_REASON]);
    const id = await approvedDraft('a misspelled --addon must not hand this to a paused add-on');

    // The scenario is real: spelled correctly, the gate refuses the paused add-on with exit 3.
    // Before the flag table the misspelling below returned this same queue at exit 0.
    const spelled = await runSoc(['approved', '--addon', name]);
    assert.equal(spelled.code, 3, `a paused add-on must be refused with exit 3, got ${spelled.code}:\n${spelled.output}`);
    assert.equal(spelled.stdout, '', 'a refusal prints nothing on stdout');

    const misspelled = await runSoc(['approved', '--addonn', name]);
    assert.equal(misspelled.code, 2, `soc approved --addonn must exit 2, got ${misspelled.code}:\n${misspelled.output}`);
    assert.equal(misspelled.stdout, '', 'nothing may be handed out');
    assert.equal(misspelled.stderr, 'unknown flag --addonn for approved; accepted: --addon\n',
      'the refusal must name the misspelled flag and the one the command accepts');

    // Nothing was consumed or written: bare `soc approved` still hands the draft out.
    const rows = JSON.parse((await socOk(['approved'])).stdout);
    assert.ok(rows.some(r => Number(r.id) === id),
      'the refused call must leave the approved draft where it was, still in the hand-out');
    assert.equal((await sql(`select status from drafts where id = $1`, [id]))[0].status, 'approved');
  });

test('a misspelled --addon on soc sent exits 2, writes no ledger row, and leaves the draft approved',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);

    const name = 'runner-a';
    await socOk(['addon', '--name', name]);
    const id = await approvedDraft('a misspelled --addon must not store an unattributed send');
    const url = 'https://example.test/posts/typo';

    const r = await runSoc(['sent', String(id), '--url', url, '--addonn', name]);
    assert.equal(r.code, 2, `soc sent --addonn must exit 2, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
    assert.equal(r.stderr, 'unknown flag --addonn for sent; accepted: --url --outcome --addon\n',
      'the refusal must name the misspelled flag and the flags the command accepts');

    // The report is a transaction, so a refusal before it leaves nothing behind: the draft is
    // still approved, and neither the send log nor the out-interaction has a row.
    assert.equal((await sql(`select status from drafts where id = $1`, [id]))[0].status, 'approved',
      'the draft must still be approved');
    assert.deepEqual(await sql(`select count(*)::int as n from ledger`), [{ n: 0 }],
      'a refused report must write no send-log row');
    assert.deepEqual(await sql(`select count(*)::int as n from interactions where direction = 'out'`),
      [{ n: 0 }], 'and no out-interaction');

    // Which is what makes the add-on's own recovery line work: the same report, spelled right.
    const retried = await socOk(['sent', String(id), '--url', url, '--addon', name]);
    assert.equal(JSON.parse(retried.stdout).status, 'sent');
    assert.deepEqual(await sql(`select addon from ledger`), [{ addon: name }],
      'the retried report must be attributed to the add-on');
  });
