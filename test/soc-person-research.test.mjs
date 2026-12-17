// Pins the person research columns -- `people.location/timezone/role/company/job_hunting/researched_at`
// in schema.sql, the research flags of `soc person` and the read-only `soc people` in bin/soc.mjs,
// and the people leg of `soc export` / bin/import.mjs.
//
// STORAGE AND READING ONLY: nothing reads these columns to render, approve or send anything. The
// assertions are about ROWS and EXIT CODES, never stdout prose, except where a refusal must name
// the offending token.
//
// Two groups, the convention of test/soc-person-attributes.test.mjs:
//
//   1. no database. Every usage refusal fires before the first query and is pinned with a dummy
//      DATABASE_URL, so a refusal must reach no database at all.
//   2. a real Postgres (scratch databases created from schema.sql and dropped again). DSN search
//      order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres these skip honestly.
//
// Mutation checks (each was run and must fail the named test):
//   * dropping researched_at from the people leg of bin/import.mjs   -> the round-trip test
//   * `nulls first` -> `nulls last` in commands.people               -> the order test
//   * `>=` -> `>` on --published-since                               -> the last_published_at inclusive-bound test
//   * restricting the posts aggregate to `kind = 'post'`             -> the same test (a newer comment counts)
//   * dropping the posts aggregate's `group by person`               -> the same test (one row per person)
//   * removing researchGiven from the status-keeping condition       -> the status test
//
// Run: npm test   (or: node --test test/soc-person-research.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const importPath = path.join(repoRoot, 'bin', 'import.mjs');

// --- no database: every refusal that precedes the first query ---------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

const BASE = ['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'];

test('help documents the research flags on the person line and the people command', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  const personLine = lines.find(l => l.startsWith('person '));
  for (const f of ['--location', '--timezone', '--role', '--company', '--job-hunting', '--researched-at']) {
    assert.ok(personLine.includes(f), `the person help line should name ${f}`);
  }
  const peopleLine = lines.find(l => l.startsWith('people '));
  assert.ok(peopleLine, 'help should carry a people line');
  for (const f of ['--network', '--status', '--unresearched', '--researched-before', '--limit']) {
    assert.ok(peopleLine.includes(f), `the people help line should name ${f}`);
  }
});

const PERSON_REFUSALS = [
  ['an unknown --timezone', ['--timezone', 'Mars/Olympus'], /Mars\/Olympus/],
  ['a numeric-offset --timezone', ['--timezone', '+03:00'], /\+03:00/],
  ['a negative numeric-offset --timezone', ['--timezone', '-0500'], /-0500/],
  ['an empty --location', ['--location', ''], /--location/],
  ['an empty --timezone', ['--timezone', ''], /--timezone/],
  ['an empty --role', ['--role', ''], /--role/],
  ['an empty --company', ['--company', ''], /--company/],
  ['an empty --job-hunting', ['--job-hunting', ''], /--job-hunting/],
  ['an empty --researched-at', ['--researched-at', ''], /--researched-at/],
  ['a trailing --location with no value', ['--location'], /--location/],
  ['a trailing --timezone with no value', ['--timezone'], /--timezone/],
  ['a trailing --role with no value', ['--role'], /--role/],
  ['a trailing --company with no value', ['--company'], /--company/],
  ['a trailing --job-hunting with no value', ['--job-hunting'], /--job-hunting/],
  ['a trailing --researched-at with no value', ['--researched-at'], /--researched-at/],
  ['a --job-hunting that is not true or false', ['--job-hunting', 'yes'], /yes/],
  ['an unparseable --researched-at', ['--researched-at', 'last tuesday'], /last tuesday/],
  ['a calendar-invalid --researched-at', ['--researched-at', '2026-02-30'], /2026-02-30/],
];
for (const [what, extra, token] of PERSON_REFUSALS) {
  test(`soc person: ${what} is a usage refusal (exit 2) naming the token, and never reaches the database`, () => {
    const r = socDummy(...BASE, ...extra);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

const PEOPLE_REFUSALS = [
  ['--unresearched together with --researched-before', ['--unresearched', '--researched-before', '2026-12-01'], /--unresearched/],
  ['an unparseable --researched-before', ['--researched-before', 'soon'], /soon/],
  ['a trailing --researched-before with no value', ['--researched-before'], /--researched-before/],
  ['--limit 0', ['--limit', '0'], /--limit/],
  ['--limit 501', ['--limit', '501'], /--limit/],
  ['a non-numeric --limit', ['--limit', 'ten'], /ten/],
  ['a trailing --limit with no value', ['--limit'], /--limit/],
  ['an unparseable --published-since', ['--published-since', 'lately'], /lately/],
  ['a trailing --published-since with no value', ['--published-since'], /--published-since/],
  ['a trailing --network with no value', ['--network'], /--network/],
  ['an empty --status', ['--status', ''], /--status/],
];
for (const [what, extra, token] of PEOPLE_REFUSALS) {
  test(`soc people: ${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy('people', ...extra);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('good research flags and good people flags get past validation (they only fail at the dummy database, exit 1)', () => {
  const a = socDummy(...BASE, '--location', 'Berlin', '--timezone', 'Europe/Berlin', '--role', 'CTO', '--company', 'Acme',
    '--job-hunting', 'false', '--researched-at', '2026-12-01T09:30:00Z');
  assert.equal(a.status, 1, `validation must pass and the database refuse:\n${a.stderr}`);
  const b = socDummy('people', '--network', 'x', '--status', 'watching', '--researched-before', '2026-12-01', '--limit', '500');
  assert.equal(b.status, 1, b.stderr.toString());
  const c = socDummy('people', '--unresearched', '--limit', '1');
  assert.equal(c.status, 1, c.stderr.toString());
  const d = socDummy('people', '--published-since', '2026-12-01T00:00:00Z', '--network', 'x');
  assert.equal(d.status, 1, d.stderr.toString());
});

test('soc help documents --published-since and the last_published_at key of soc people', () => {
  const r = socDummy();
  const line = r.stdout.toString().split('\n').find(l => /^\s*people\b/.test(l));
  assert.ok(line, 'help has a people line');
  assert.match(line, /--published-since <ISO 8601>/);
  assert.match(line, /last_published_at/);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_person_research_test_${process.pid}`;
const RESTORE_DB = `scout_soc_person_research_restore_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let restoreUrl = null;
let adminClient = null;
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-research-export-'));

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

const dsnFor = db => {
  const u = new URL(adminUrl);
  u.pathname = `/${db}`;
  return u.toString();
};

function run(script, args, url = dbUrl, extraEnv = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: url, SCOUT_DATA_DIR: exportDir, ...extraEnv },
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
const soc = args => run(socPath, args);

const sql = async (text, params = [], url = dbUrl) => {
  const c = new pg.Client({ connectionString: url });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};
const person = async (id, url = dbUrl) => (await sql('select * from people where id = $1', [id], url))[0];

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  for (const db of [SCRATCH_DB, RESTORE_DB]) {
    await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.query(`create database ${db}`);
  }
  dbUrl = dsnFor(SCRATCH_DB);
  restoreUrl = dsnFor(RESTORE_DB);
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
});

after(async () => {
  fs.rmSync(exportDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    for (const db of [SCRATCH_DB, RESTORE_DB]) await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const mk = (id, ...extra) => soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin', ...extra]);

const RESEARCH = ['location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at'];
const research = async (id, url = dbUrl) => {
  const p = await person(id, url);
  return Object.fromEntries(RESEARCH.map(k => [k, p[k] instanceof Date ? p[k].toISOString() : p[k]]));
};
const ids = async args => {
  const r = await soc(['people', ...args]);
  assert.equal(r.code, 0, r.output);
  return JSON.parse(r.stdout).map(x => x.id);
};

test('migrate adds the six research columns as NULL-able with no default, and applying the schema twice is harmless', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['migrate'])).code, 0);
  const cols = await sql(`select column_name, data_type, is_nullable, column_default from information_schema.columns
                           where table_name = 'people' and column_name = any($1) order by column_name`, [RESEARCH]);
  assert.deepEqual(cols.map(c => [c.column_name, c.data_type]), [
    ['company', 'text'], ['job_hunting', 'boolean'], ['location', 'text'],
    ['researched_at', 'timestamp with time zone'], ['role', 'text'], ['timezone', 'text']]);
  for (const c of cols) { assert.equal(c.is_nullable, 'YES', c.column_name); assert.equal(c.column_default, null, c.column_name); }
  await sql(`insert into people (id, name, network) values ('raw', 'Raw', 'x')`);
  assert.deepEqual(await research('raw'), { location: null, timezone: null, role: null, company: null, job_hunting: null, researched_at: null });
});

test('a bare soc person leaves every research column NULL and does not stamp researched_at', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('bare-new')).code, 0);
  assert.deepEqual(await research('bare-new'), { location: null, timezone: null, role: null, company: null, job_hunting: null, researched_at: null });
});

test('a new person with research flags stores them, is created watching and gets researched_at = now()', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const t0 = Date.now();
  const r = await mk('new1', '--location', 'Berlin, DE', '--timezone', 'Europe/Berlin', '--role', 'CTO', '--company', 'Acme', '--job-hunting', 'true');
  assert.equal(r.code, 0, r.output);
  const p = await person('new1');
  assert.equal(p.location, 'Berlin, DE');
  assert.equal(p.timezone, 'Europe/Berlin');
  assert.equal(p.role, 'CTO');
  assert.equal(p.company, 'Acme');
  assert.equal(p.job_hunting, true);
  assert.equal(p.status, 'watching');
  assert.ok(p.researched_at && Math.abs(p.researched_at.getTime() - t0) < 60_000, `researched_at should be about now, got ${p.researched_at}`);
});

test('an existing person: --company alone keeps location/timezone, and moves researched_at to now()', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('re1', '--location', 'Oslo', '--timezone', 'Europe/Oslo', '--researched-at', '2026-01-01T00:00:00Z')).code, 0);
  assert.equal((await person('re1')).researched_at.toISOString(), '2026-01-01T00:00:00.000Z');
  assert.equal((await mk('re1', '--company', 'Globex')).code, 0);
  const p = await person('re1');
  assert.equal(p.location, 'Oslo');
  assert.equal(p.timezone, 'Europe/Oslo');
  assert.equal(p.company, 'Globex');
  assert.ok(p.researched_at.getTime() > Date.parse('2026-06-01'), 'a value flag without --researched-at stamps now()');
});

test('an existing person keeps its status when research flags are given, and a bare call still resets it', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('st1', '--status', 'replied')).code, 0);
  for (const extra of [['--location', 'Rome'], ['--timezone', 'Europe/Rome'], ['--role', 'PM'], ['--company', 'X'],
                       ['--job-hunting', 'false'], ['--researched-at', '2026-12-01']]) {
    assert.equal((await mk('st1', ...extra)).code, 0);
    assert.equal((await person('st1')).status, 'replied', `${extra[0]} must leave the status alone`);
  }
  assert.equal((await mk('st1', '--location', 'Rome', '--status', 'contacted')).code, 0);
  assert.equal((await person('st1')).status, 'contacted', 'an explicit --status still wins');
  assert.equal((await mk('st1')).code, 0);
  assert.equal((await person('st1')).status, 'watching', 'a bare call is unchanged: the status resets');
});

test('--researched-at alone stamps that column and touches no value column', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('ra1', '--location', 'Lima', '--job-hunting', 'true')).code, 0);
  assert.equal((await mk('ra1', '--researched-at', '2026-03-04T05:06:07Z')).code, 0);
  assert.deepEqual(await research('ra1'), { location: 'Lima', timezone: null, role: null, company: null, job_hunting: true, researched_at: '2026-03-04T05:06:07.000Z' });
  assert.equal((await mk('ra2', '--researched-at', '2026-03-04')).code, 0, 'a new person: "looked, found nothing"');
  assert.deepEqual(await research('ra2'), { location: null, timezone: null, role: null, company: null, job_hunting: null, researched_at: '2026-03-04T00:00:00.000Z' });
});

test('--job-hunting false is stored as false (not NULL) and is not overwritten by a call that omits it', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('jh1', '--job-hunting', 'false')).code, 0);
  assert.equal((await person('jh1')).job_hunting, false);
  assert.equal((await mk('jh1', '--role', 'Dev')).code, 0);
  assert.equal((await person('jh1')).job_hunting, false);
  assert.equal((await mk('jh1', '--job-hunting', 'true')).code, 0);
  assert.equal((await person('jh1')).job_hunting, true);
});

test('a refused research call writes nothing: the person is as it was', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('rf1', '--location', 'Kyiv')).code, 0);
  const before = await person('rf1');
  assert.equal((await mk('rf1', '--company', 'Acme', '--timezone', '+03:00')).code, 2);
  assert.deepEqual(await person('rf1'), before);
  assert.equal((await mk('rf-new', '--company', 'Acme', '--job-hunting', 'maybe')).code, 2);
  assert.equal(await person('rf-new'), undefined, 'a refused call creates no person');
});

test('soc people lists never-researched first, then oldest researched_at, id as the tiebreak, with the documented keys', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`delete from contact_points`);
  await sql(`delete from people`);
  for (const [id, net, ts] of [['p-new', 'x', '2026-12-01'], ['p-old', 'linkedin', '2026-01-01'], ['p-b', 'linkedin', null], ['p-a', 'x', null], ['p-mid', 'linkedin', '2026-06-01']]) {
    const r = await soc(['person', '--id', id, '--name', id, '--network', net, ...(ts ? ['--researched-at', ts] : [])]);
    assert.equal(r.code, 0, r.output);
  }
  await sql(`update people set status = 'replied' where id = 'p-old'`);
  assert.deepEqual(await ids([]), ['p-a', 'p-b', 'p-old', 'p-mid', 'p-new']);
  const row = JSON.parse((await soc(['people'])).stdout)[2];
  assert.deepEqual(Object.keys(row), ['id', 'name', 'network', 'channels', 'status', 'segment', 'location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at', 'last_published_at', 'addon']);
  assert.equal(row.last_published_at, null, 'no posts: null');
  assert.equal(row.researched_at, '2026-01-01T00:00:00.000Z');
});

test('soc people --unresearched, --researched-before (exclusive, drops NULL), --network, --status and --limit', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.deepEqual(await ids(['--unresearched']), ['p-a', 'p-b']);
  assert.deepEqual(await ids(['--researched-before', '2026-06-01']), ['p-old'], 'exclusive bound, and never-researched rows are not included');
  assert.deepEqual(await ids(['--researched-before', '2026-06-01T00:00:01Z']), ['p-old', 'p-mid']);
  assert.deepEqual(await ids(['--network', 'x']), ['p-a', 'p-new']);
  assert.deepEqual(await ids(['--status', 'replied']), ['p-old']);
  assert.deepEqual(await ids(['--network', 'linkedin', '--unresearched']), ['p-b']);
  assert.deepEqual(await ids(['--limit', '2']), ['p-a', 'p-b']);
  assert.deepEqual(await ids(['--network', 'reddit']), [], 'no match is an empty array, exit 0');
});

test('soc people last_published_at is the max over every kind, null without a dated post, one row per person; --published-since is inclusive and ANDs with the other filters', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const addPerson = async (id, ts) => {
    const r = await soc(['person', '--id', id, '--name', id, '--network', 'reddit', ...(ts ? ['--researched-at', ts] : [])]);
    assert.equal(r.code, 0, r.output);
  };
  const addPost = async (person, url, kind, publishedAt) => {
    const r = await soc(['post', '--person', person, '--url', url, '--kind', kind, ...(publishedAt ? ['--published-at', publishedAt] : [])]);
    assert.equal(r.code, 0, r.output);
  };
  // All on the reddit network (no other test leaves people there), so --network reddit isolates them.
  await addPerson('lp-f', null);          // never researched; one post on 12-03
  await addPerson('lp-b', '2026-01-01');  // one post exactly at the 12-01 bound
  await addPerson('lp-c', '2026-02-01');  // only an undated post
  await addPerson('lp-d', '2026-03-01');  // one recent repost, and no other
  await addPerson('lp-e', '2026-04-01');  // an old post only
  await addPerson('lp-a', '2026-05-01');  // post (old) + comment (newest) + undated repost
  await addPerson('lp-g', '2026-06-01');  // no posts at all
  await addPost('lp-a', 'https://x.test/a1', 'post', '2026-11-01T00:00:00Z');
  await addPost('lp-a', 'https://x.test/a2', 'comment', '2026-12-10T08:00:00Z');
  await addPost('lp-a', 'https://x.test/a3', 'repost', null);
  await addPost('lp-b', 'https://x.test/b1', 'post', '2026-12-01T00:00:00Z');
  await addPost('lp-c', 'https://x.test/c1', 'post', null);
  await addPost('lp-d', 'https://x.test/d1', 'repost', '2026-12-05T00:00:00Z');
  await addPost('lp-e', 'https://x.test/e1', 'post', '2026-10-01T00:00:00Z');
  await addPost('lp-f', 'https://x.test/f1', 'post', '2026-12-03T00:00:00Z');

  const r = await soc(['people', '--network', 'reddit']);
  assert.equal(r.code, 0, r.output);
  const all = JSON.parse(r.stdout);
  assert.deepEqual(all.map(x => x.id), ['lp-f', 'lp-b', 'lp-c', 'lp-d', 'lp-e', 'lp-a', 'lp-g'], 'one row per person, order unchanged');
  assert.deepEqual(Object.fromEntries(all.map(x => [x.id, x.last_published_at])), {
    'lp-a': '2026-12-10T08:00:00.000Z', // a newer comment counts
    'lp-b': '2026-12-01T00:00:00.000Z',
    'lp-c': null, // only an undated post
    'lp-d': '2026-12-05T00:00:00.000Z',
    'lp-e': '2026-10-01T00:00:00.000Z',
    'lp-f': '2026-12-03T00:00:00.000Z',
    'lp-g': null, // no posts
  });
  for (const x of all) {
    assert.equal(Object.keys(x).at(-1), 'addon', 'the LAST key');
    assert.equal(Object.keys(x).at(-2), 'last_published_at', 'last_published_at stays just before it');
  }

  const since = (...extra) => ids(['--network', 'reddit', ...extra]);
  assert.deepEqual(await since('--published-since', '2026-12-01T00:00:00Z'), ['lp-f', 'lp-b', 'lp-d', 'lp-a'], 'inclusive at the bound; undated-only and no-post people never match');
  assert.deepEqual(await since('--published-since', '2026-12-01T00:00:01Z'), ['lp-f', 'lp-d', 'lp-a']);
  assert.deepEqual(await ids(['--published-since', '2026-12-01', '--network', 'linkedin']), [], 'AND with --network');
  assert.deepEqual(await since('--published-since', '2026-12-01', '--unresearched'), ['lp-f'], 'AND with --unresearched');
  assert.deepEqual(await since('--published-since', '2026-12-01', '--researched-before', '2026-04-01'), ['lp-b', 'lp-d'], 'AND with --researched-before');
  assert.deepEqual(await since('--published-since', '2026-12-04', '--limit', '1'), ['lp-d'], 'limit applies after the filter');
  assert.deepEqual(await since('--limit', '1'), ['lp-f']);
  await sql(`delete from posts where person like 'lp-%'`);
  await sql(`delete from contact_points where person like 'lp-%'`);
  await sql(`delete from people where id like 'lp-%'`);
});

test('export carries the six columns, and import into a fresh database restores them identically (researched_at is the dump\'s, not now())', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('rt1', '--location', 'Zürich "Alps"\nCH', '--timezone', 'Europe/Zurich', '--role', 'Dr.', '--company', 'Ö AG',
    '--job-hunting', 'false', '--researched-at', '2025-02-03T04:05:06.789Z')).code, 0);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const dumped = fs.readFileSync(path.join(exportDir, 'people.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
  for (const row of dumped) for (const k of RESEARCH) assert.ok(k in row, `${row.id}: export carries ${k}`);
  const cols = 'id, location, timezone, role, company, job_hunting, researched_at';
  const source = await sql(`select ${cols} from people order by id`);
  assert.ok(source.some(r => r.researched_at && r.job_hunting === false), 'fixture: a researched person');
  assert.ok(source.some(r => r.researched_at === null && r.location === null), 'fixture: an unresearched person');

  assert.equal((await run(socPath, ['migrate'], restoreUrl)).code, 0);
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await sql(`select ${cols} from people order by id`, [], restoreUrl), source);

  const again = await run(importPath, [], restoreUrl);
  assert.equal(again.code, 0, again.output);
  assert.deepEqual(await sql(`select ${cols} from people order by id`, [], restoreUrl), source, 'on conflict do nothing: a re-run changes nothing');
});

const importRows = async (rows, url = restoreUrl) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-research-old-'));
  try {
    fs.writeFileSync(path.join(dir, 'people.jsonl'), rows.map(r => JSON.stringify(r)).join('\n') + '\n');
    return await run(importPath, ['--dir', dir], url);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
};

test('an operator people record or an old dump without the keys imports with NULLs, never now()', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await importRows([
    { id: 'op-nokeys', name: 'Operator', network: 'linkedin' },
    { id: 'op-nulls', name: 'Nulls', network: 'x', location: null, job_hunting: null, researched_at: null },
    { id: 'op-some', name: 'Some', network: 'x', company: 'Acme', job_hunting: false },
  ]);
  assert.equal(r.code, 0, `the import must not roll back:\n${r.output}`);
  const nulls = { location: null, timezone: null, role: null, company: null, job_hunting: null, researched_at: null };
  assert.deepEqual(await research('op-nokeys', restoreUrl), nulls);
  assert.deepEqual(await research('op-nulls', restoreUrl), nulls);
  assert.deepEqual(await research('op-some', restoreUrl), { ...nulls, company: 'Acme', job_hunting: false });
});

test('a wrong JSON type in a research key is rejected by Postgres and rolls the whole import back', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await importRows([
    { id: 'good-before', name: 'Good', network: 'x' },
    { id: 'bad-type', name: 'Bad', network: 'x', job_hunting: 'maybe' },
  ]);
  assert.equal(r.code, 1, r.output);
  assert.equal(await person('good-before', restoreUrl), undefined, 'nothing from the failed import is kept');
  assert.equal(await person('bad-type', restoreUrl), undefined);
});

test('soc people prints channels right after network, still ends with addon: network UNION every contact point channel, one row per person', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`delete from contact_points`);
  await sql(`delete from people`);
  for (const [id, net] of [['ch-multi', 'linkedin'], ['ch-solo', 'x'], ['ch-bounced', 'linkedin']]) {
    const r = await soc(['person', '--id', id, '--name', id, '--network', net]);
    assert.equal(r.code, 0, r.output);
  }
  await sql(`insert into contact_points (person, channel, address, status) values
               ('ch-multi', 'email', 'm1@example.org', 'active'),
               ('ch-multi', 'email', 'm2@example.org', 'active'),
               ('ch-bounced', 'email', 'b@example.org', 'bounced')`);
  const rows = JSON.parse((await soc(['people'])).stdout);
  assert.equal(rows.length, 3, 'several contact points never multiply rows');
  const by = Object.fromEntries(rows.map(r => [r.id, r]));
  assert.deepEqual(by['ch-multi'].channels, ['email', 'linkedin']);
  assert.equal(by['ch-multi'].network, 'linkedin', 'network still prints people.network');
  assert.deepEqual(by['ch-solo'].channels, ['x'], 'no contact point beyond the network one: [network]');
  assert.deepEqual(by['ch-bounced'].channels, ['email', 'linkedin'], 'a bounced contact point is still listed');
  for (const r of rows) {
    assert.equal(Object.keys(r)[3], 'channels', 'channels directly after network');
    assert.equal(Object.keys(r).at(-1), 'addon');
    assert.equal(Object.keys(r).at(-2), 'last_published_at');
  }
  await sql(`delete from contact_points`);
  await sql(`delete from people`);
});
