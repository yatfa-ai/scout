// Pins `soc merge-person --from <id> --into <id>` (bin/soc.mjs): two person rows for the same human
// put back into ONE. Console only (not in the add-on contract), nothing is sent.
//
// Two groups, the convention of test/soc-contact.test.mjs:
//
//   1. no database (dummy DATABASE_URL): every usage refusal fires before the first query.
//   2. a real Postgres (a scratch database built from schema.sql; skipped honestly without one):
//      all six tables move, the lead rules, the attributes merge, the network contact point, the
//      unknown-person refusals, and that a refused merge rolls back completely.
//
// Run: npm test   (or: node --test test/soc-merge-person.test.mjs)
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

test('help documents merge-person, and it is not in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('merge-person '));
  assert.ok(line, 'help should carry a merge-person line');
  for (const f of ['--from', '--into']) assert.ok(line.includes(f), `merge-person line names ${f}`);
  const c = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('merge-person' in c.commands));
});

const REFUSALS = [
  ['no --from', ['merge-person', '--into', 'b'], /--from/],
  ['no --into', ['merge-person', '--from', 'a'], /--into/],
  ['a trailing --from with no value', ['merge-person', '--into', 'b', '--from'], /--from/],
  ['--from equal to --into', ['merge-person', '--from', 'a', '--into', 'a'], /same person/],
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

const SCRATCH_DB = `scout_soc_merge_person_test_${process.pid}`;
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

const mkPerson = (id, ...extra) => soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin', ...extra]);

// One row in each of the six tables that point at `id`, with ids derived from it so tests do not collide.
async function seedHistory(id, { lead = false } = {}) {
  await sql(`insert into contact_points (person, channel, address) values ($1, 'email', $2)`, [id, `${id}@example.org`]);
  await sql(`insert into drafts (network, kind, status, target_person, body) values ('linkedin', 'dm', 'waiting', $1, 'hello')`, [id]);
  await sql(`insert into interactions (id, ts, network, direction, kind, person, text) values ($1, '2026-12-01', 'linkedin', 'in', 'dm', $2, 'hi')`, [`i-${id}`, id]);
  await sql(`insert into questions (id, date, network, asker, question) values ($1, '2026-12-01', 'linkedin', $2, 'why?')`, [`q-${id}`, id]);
  await sql(`insert into posts (person, url, kind, text) values ($1, $2, 'post', 'a post')`, [id, `https://example.org/p/${id}`]);
  if (lead) await sql(`insert into leads (person, stage, pain) values ($1, 'connected', 'slow')`, [id]);
}
const counts = async id => {
  const n = async (table, col) => (await sql(`select count(*)::int n from ${table} where ${col} = $1`, [id]))[0].n;
  return {
    contact_points: await n('contact_points', 'person'),
    drafts: await n('drafts', 'target_person'),
    interactions: await n('interactions', 'person'),
    questions: await n('questions', 'asker'),
    posts: await n('posts', 'person'),
    leads: await n('leads', 'person'),
  };
};
const exists = async id => (await sql('select 1 from people where id = $1', [id])).length === 1;
// A snapshot of every row the merge may touch, to prove a refused merge changed nothing.
const snapshot = async () => ({
  people: await sql('select * from people order by id'),
  contact_points: await sql('select * from contact_points order by id'),
  drafts: await sql('select * from drafts order by id'),
  interactions: await sql('select * from interactions order by id'),
  questions: await sql('select * from questions order by id'),
  posts: await sql('select * from posts order by id'),
  leads: await sql('select * from leads order by id'),
});

test('all six tables move to --into, the counts are reported, and the --from row is gone', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m1-from')).code, 0);
  assert.equal((await mkPerson('m1-into')).code, 0);
  await seedHistory('m1-from');
  await seedHistory('m1-into');
  const r = await soc(['merge-person', '--from', 'm1-from', '--into', 'm1-into']);
  assert.equal(r.code, 0, r.output);
  const o = json(r);
  assert.equal(o.from, 'm1-from');
  assert.equal(o.into, 'm1-into');
  // --from held its seeded email contact point plus the linkedin one `soc person` filed: two move.
  assert.deepEqual(o.moved, { contact_points: 2, drafts: 1, interactions: 1, questions: 1, posts: 1, leads: 0 });
  assert.equal(o.attributes_merged, 0);
  assert.equal(await exists('m1-from'), false, 'the --from people row is deleted');
  assert.deepEqual(await counts('m1-from'), { contact_points: 0, drafts: 0, interactions: 0, questions: 0, posts: 0, leads: 0 });
  // --into: its own linkedin + email contact points, plus --from's email (and --from's linkedin, address = its id).
  assert.deepEqual(await counts('m1-into'), { contact_points: 4, drafts: 2, interactions: 2, questions: 2, posts: 2, leads: 0 });
  const iv = (await sql(`select id from interactions where person = 'm1-into' order by id`)).map(x => x.id);
  assert.deepEqual(iv, ['i-m1-from', 'i-m1-into'], 'an interaction id already minted keeps its value');
});

test('a lead moves to --into when only --from has one, keeping its stage and stage_at', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m2-from')).code, 0);
  assert.equal((await mkPerson('m2-into')).code, 0);
  await sql(`insert into leads (person, stage, pain, stage_at) values ('m2-from', 'talking', 'slow', '2026-11-01T00:00:00Z')`);
  const before = (await sql(`select id, stage, stage_at from leads where person = 'm2-from'`))[0];
  const r = await soc(['merge-person', '--from', 'm2-from', '--into', 'm2-into']);
  assert.equal(r.code, 0, r.output);
  assert.equal(json(r).moved.leads, 1);
  const after = await sql(`select id, stage, stage_at, person from leads where id = $1`, [before.id]);
  assert.equal(after.length, 1);
  assert.equal(after[0].person, 'm2-into');
  assert.equal(after[0].stage, 'talking');
  assert.equal(after[0].stage_at.getTime(), before.stage_at.getTime(), 'moving the lead does not restart its stage clock');
});

test('both people having a lead is exit 3 naming both leads and stages, and NOTHING moved', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m3-from')).code, 0);
  assert.equal((await mkPerson('m3-into')).code, 0);
  await seedHistory('m3-from', { lead: true });
  await seedHistory('m3-into', { lead: true });
  await sql(`update leads set stage = 'client' where person = 'm3-into'`);
  const leadIds = (await sql(`select person, id from leads where person like 'm3-%' order by person`));
  const before = await snapshot();
  const r = await soc(['merge-person', '--from', 'm3-from', '--into', 'm3-into']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  for (const l of leadIds) assert.ok(r.stderr.includes(`lead ${l.id}`), `names lead ${l.id}`);
  assert.match(r.stderr, /connected/);
  assert.match(r.stderr, /client/);
  assert.deepEqual(await snapshot(), before, 'a full rollback: not one row changed, the --from person is still there');
});

test('attributes merge with --into winning a collision, and attributes_merged counts the keys added', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m4-from', '--attr', 'topic=old', '--attr', 'city=Kyiv', '--attr', 'tz=eet')).code, 0);
  assert.equal((await mkPerson('m4-into', '--attr', 'topic=new', '--attr', 'first_name=Ann')).code, 0);
  await sql(`update people set status = 'engaged', relevance = 'high', headline = 'kept' where id = 'm4-into'`);
  await sql(`update people set status = 'dropped', relevance = 'low', headline = 'lost' where id = 'm4-from'`);
  const intoBefore = (await sql(`select * from people where id = 'm4-into'`))[0];
  const r = await soc(['merge-person', '--from', 'm4-from', '--into', 'm4-into']);
  assert.equal(r.code, 0, r.output);
  assert.equal(json(r).attributes_merged, 2);
  const into = (await sql(`select * from people where id = 'm4-into'`))[0];
  assert.deepEqual(into.attributes, { topic: 'new', first_name: 'Ann', city: 'Kyiv', tz: 'eet' });
  assert.deepEqual({ ...into, attributes: null }, { ...intoBefore, attributes: null }, 'every other column of --into is untouched');
});

test('--from with no network contact point files its network on --into; one it had is moved, never doubled', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // `soc person` always files the network contact point, so remove --from's to model a database the backfill has not reached.
  assert.equal((await mkPerson('m5-from', '--profile', ' https://linkedin.example/in/m5 ')).code, 0);
  assert.equal((await mkPerson('m5-into')).code, 0);
  await sql(`delete from contact_points where person = 'm5-from'`);
  let r = await soc(['merge-person', '--from', 'm5-from', '--into', 'm5-into']);
  assert.equal(r.code, 0, r.output);
  assert.equal(json(r).moved.contact_points, 0);
  const filed = await sql(`select channel, address from contact_points where person = 'm5-into' order by id`);
  assert.deepEqual(filed, [
    { channel: 'linkedin', address: 'm5-into' },
    { channel: 'linkedin', address: 'https://linkedin.example/in/m5' },
  ], 'the trimmed profile of --from is filed on --into');

  // A --from that already has its network contact point: it moves, and the insert is a no-op.
  assert.equal((await mkPerson('m5b-from', '--profile', 'https://linkedin.example/in/m5b')).code, 0);
  assert.equal((await mkPerson('m5b-into')).code, 0);
  r = await soc(['merge-person', '--from', 'm5b-from', '--into', 'm5b-into']);
  assert.equal(r.code, 0, r.output);
  assert.equal(json(r).moved.contact_points, 1);
  const addrs = (await sql(`select address from contact_points where lower(address) = 'https://linkedin.example/in/m5b'`));
  assert.equal(addrs.length, 1, 'no duplicate of the moved address');
  assert.equal((await counts('m5b-into')).contact_points, 2);
});

test('a missing --from / --into, or --from equal to --into, is exit 2 against a live database too', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m6')).code, 0);
  const before = await snapshot();
  for (const args of [['--into', 'm6'], ['--from', 'm6'], ['--from', 'm6', '--into', 'm6']]) {
    const r = await soc(['merge-person', ...args]);
    assert.equal(r.code, 2, r.output);
  }
  assert.deepEqual(await snapshot(), before);
});

test('an unknown --from or --into is exit 3 naming it, and nothing is written', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m7')).code, 0);
  await seedHistory('m7');
  const before = await snapshot();
  let r = await soc(['merge-person', '--from', 'ghost-from', '--into', 'm7']);
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /ghost-from/);
  r = await soc(['merge-person', '--from', 'm7', '--into', 'ghost-into']);
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /ghost-into/);
  assert.deepEqual(await snapshot(), before);
});

test('soc dossier --into shows the merged posts, and a re-run is exit 3 no such person <from>', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('m8-from')).code, 0);
  assert.equal((await mkPerson('m8-into')).code, 0);
  await seedHistory('m8-from');
  await seedHistory('m8-into');
  assert.equal((await soc(['merge-person', '--from', 'm8-from', '--into', 'm8-into'])).code, 0);
  const d = json(await soc(['dossier', 'm8-into']));
  assert.equal(d.posts.count, 2);
  assert.deepEqual(d.posts.recent.map(p => p.url).sort(), ['https://example.org/p/m8-from', 'https://example.org/p/m8-into']);
  assert.equal(d.interactions.in_count, 2);
  const again = await soc(['merge-person', '--from', 'm8-from', '--into', 'm8-into']);
  assert.equal(again.code, 3, again.output);
  assert.match(again.stderr, /no such person m8-from/);
});
