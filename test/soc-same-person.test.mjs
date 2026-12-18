// Pins `soc same-person [--include-same-network] [--limit <n>]` (bin/soc.mjs): the read-only finder
// for `soc merge-person`. Console only (not in the add-on contract); nothing is written.
//
// Two groups: no database (usage refusals before any query) and a real Postgres (a scratch database
// built from schema.sql; skipped honestly without one).
//
// Run: npm test   (or: node --test test/soc-same-person.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');

// --- no database: every refusal that precedes the first query ---------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

test('help documents same-person, and it is not in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('same-person '));
  assert.ok(line, 'help should carry a same-person line');
  for (const f of ['--include-same-network', '--limit']) assert.ok(line.includes(f), `same-person line names ${f}`);
  assert.match(line, /CANDIDATE/);
  assert.ok(line.includes('soc merge-person --from <id> --into <id>'));
  const c = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('same-person' in c.commands));
});

const REFUSALS = [
  ['--limit 0', ['same-person', '--limit', '0'], /--limit/],
  ['--limit 501', ['same-person', '--limit', '501'], /--limit/],
  ['--limit abc', ['same-person', '--limit', 'abc'], /--limit/],
  ['a trailing --limit with no value', ['same-person', '--limit'], /--limit/],
  ['an unknown flag', ['same-person', '--bogus'], /unknown flag --bogus/],
];
for (const [what, args, token] of REFUSALS) {
  test(`${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_same_person_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;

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

function run(args) {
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
const soc = args => run(args);
const json = r => JSON.parse(r.stdout);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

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
  if (!adminClient) return;
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.end();
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };

const mkPerson = (id, name, network, ...extra) => soc(['person', '--id', id, '--name', name, '--network', network, ...extra]);
const ids = g => g.people.map(p => p.id);
const TABLES = ['people', 'contact_points', 'drafts', 'interactions', 'questions', 'posts', 'leads', 'campaigns', 'ledger'];
const rowCounts = async () => Object.fromEntries(await Promise.all(TABLES.map(async t =>
  [t, (await sql(`select count(*)::int n from ${t}`))[0].n])));

test('same human on two networks forms one group; same-network pairs need the flag; a unique name never appears', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('sp-sam-li', 'Sam Lee', 'linkedin')).code, 0);
  assert.equal((await mkPerson('sp-sam-em', 'sam  lee', 'email')).code, 0);
  assert.equal((await mkPerson('sp-pat-1', 'Pat Roe', 'linkedin')).code, 0);
  assert.equal((await mkPerson('sp-pat-2', 'Pat Roe', 'linkedin')).code, 0);
  assert.equal((await mkPerson('sp-uniq', 'Unique Ulla', 'linkedin')).code, 0);

  const def = await soc(['same-person']);
  assert.equal(def.code, 0, def.output);
  const groups = json(def);
  assert.deepEqual(groups.map(g => g.name), ['sam lee']);
  assert.equal(groups[0].count, 2);
  assert.deepEqual(ids(groups[0]), ['sp-sam-em', 'sp-sam-li']);
  assert.deepEqual(groups[0].people.map(p => p.network), ['email', 'linkedin']);
  assert.deepEqual(Object.keys(groups[0].people[0]),
    ['id', 'name', 'network', 'channels', 'status', 'profile', 'company', 'role', 'lead_stage', 'interactions', 'drafts']);
  assert.deepEqual(groups[0].people[0].channels, ['email']);

  const all = json(await soc(['same-person', '--include-same-network']));
  assert.deepEqual(all.map(g => g.name), ['pat roe', 'sam lee'], 'count desc ties break on name');
  assert.deepEqual(ids(all.find(g => g.name === 'pat roe')), ['sp-pat-1', 'sp-pat-2']);
  assert.ok(!JSON.stringify(all).includes('sp-uniq'), 'a unique name never appears');
});

test('rows carry lead_stage, interaction and draft counts, and a two-lead collision is visible', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('sp-kim-li', 'Kim Vale', 'linkedin')).code, 0);
  assert.equal((await mkPerson('sp-kim-em', 'Kim Vale', 'email')).code, 0);
  await sql(`insert into leads (person, stage) values ('sp-kim-li', 'talking'), ('sp-kim-em', 'connected')`);
  await sql(`insert into interactions (id, ts, network, direction, kind, person, text) values
    ('sp-i1', '2026-12-01', 'linkedin', 'in', 'dm', 'sp-kim-li', 'hi'),
    ('sp-i2', '2026-12-02', 'linkedin', 'out', 'dm', 'sp-kim-li', 'yo')`);
  await sql(`insert into drafts (network, kind, status, target_person, body) values ('email', 'dm', 'waiting', 'sp-kim-em', 'hello')`);
  const g = json(await soc(['same-person'])).find(x => x.name === 'kim vale');
  assert.ok(g);
  const li = g.people.find(p => p.id === 'sp-kim-li');
  const em = g.people.find(p => p.id === 'sp-kim-em');
  assert.deepEqual([li.lead_stage, li.interactions, li.drafts], ['talking', 2, 0]);
  assert.deepEqual([em.lead_stage, em.interactions, em.drafts], ['connected', 0, 1]);
  assert.equal(g.people.filter(p => p.lead_stage !== null).length, 2, 'both rows hold a lead: merge-person would exit 3');
  // a person with no lead reads null
  assert.equal(json(await soc(['same-person', '--include-same-network'])).flatMap(x => x.people)
    .find(p => p.id === 'sp-pat-1')?.lead_stage ?? null, null);
});

test('--limit counts groups', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = json(await soc(['same-person', '--include-same-network', '--limit', '1']));
  assert.equal(r.length, 1);
});

test('same-person is read-only: every table keeps its row count', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await rowCounts();
  const snap = await sql('select * from people order by id');
  assert.equal((await soc(['same-person', '--include-same-network'])).code, 0);
  assert.deepEqual(await rowCounts(), before);
  assert.deepEqual(await sql('select * from people order by id'), snap);
});
