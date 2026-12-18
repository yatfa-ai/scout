// Pins `soc address <draft-id> --person <person-id>` and `soc queue --unaddressed`
// (bin/soc.mjs#commands.address, #commands.queue): attaching an existing draft to a person.
//
//   - addressing a NULL-target draft raises that lead's funnel drafts_waiting and lowers
//     unaddressed_open_drafts
//   - an approved draft whose addressee changes returns to waiting with approved_at null
//   - the same person twice is exit 0 with `already: true` and writes nothing
//   - sent / skipped drafts are refused (exit 3), unknown draft / person are exit 3, rows untouched
//   - a missing id or --person is exit 2
//   - queue --unaddressed lists only NULL-target rows, ANDed with --status, row shape unchanged
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_address_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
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

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // env wins over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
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

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — address checks skipped';

async function reset() {
  await sql('delete from contact_points');
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from leads');
  await sql('delete from people');
}


const person = id => sql(
  `insert into people (id, name, network, first_seen, status, researched_at, timezone)
   values ($1, $2, 'linkedin', current_date, 'watching', '2026-10-15T00:00:00Z', 'Europe/Berlin')`, [id, `Name of ${id}`]);
const lead = async id => { await person(id); await sql(`insert into leads (person, stage, stage_at) values ($1, 'connected', '2026-11-01T10:00:00Z')`, [id]); };
const draft = async (status, target = null, approvedAt = null) => (await sql(
  `insert into drafts (network, kind, status, body, target_person, approved_at)
   values ('linkedin', 'dm', $1, 'body', $2, $3) returning id`, [status, target, approvedAt]))[0].id;
const row = async id => (await sql('select * from drafts where id = $1', [id]))[0];
const json = async args => JSON.parse((await socOk(args)).stdout);

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

test('address: a NULL-target waiting draft raises the lead\'s drafts_waiting and lowers unaddressed_open_drafts', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann');
  const id = await draft('waiting');
  const before = await json(['funnel']);
  assert.equal(before.unaddressed_open_drafts, 1);
  assert.equal(before.people[0].drafts_waiting, 0);
  assert.equal(before.people[0].blocker, 'no_text');
  const res = await json(['address', String(id), '--person', 'ann']);
  assert.deepEqual(res, { id: String(id), status: 'waiting', target_person: 'ann', previous: null });
  const after = await json(['funnel']);
  assert.equal(after.unaddressed_open_drafts, 0);
  assert.equal(after.people[0].drafts_waiting, 1);
  assert.equal(after.people[0].blocker, 'waiting_for_approval');
  assert.equal((await row(id)).target_person, 'ann');
});

test('address: an approved draft goes back to waiting with approved_at null when the addressee changes', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann'); await person('bob');
  const none = await draft('approved', null, '2026-11-02T10:00:00Z');
  const res = await json(['address', String(none), '--person', 'ann']);
  assert.equal(res.status, 'waiting');
  assert.equal(res.previous, null);
  let r = await row(none);
  assert.equal(r.status, 'waiting');
  assert.equal(r.approved_at, null);
  assert.equal(r.target_person, 'ann');
  // moving an approved draft from one person to another resets it too, and reports who it was
  const moved = await draft('approved', 'ann', '2026-11-02T10:00:00Z');
  const res2 = await json(['address', String(moved), '--person', 'bob']);
  assert.deepEqual(res2, { id: String(moved), status: 'waiting', target_person: 'bob', previous: 'ann' });
  r = await row(moved);
  assert.equal(r.status, 'waiting');
  assert.equal(r.approved_at, null);
});

test('address: a draft in status draft keeps its status', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const id = await draft('draft');
  const res = await json(['address', String(id), '--person', 'ann']);
  assert.equal(res.status, 'draft');
  assert.equal((await row(id)).status, 'draft');
});

test('address: the same person twice is exit 0 with already true and the approved row is not reset', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const id = await draft('approved', 'ann', '2026-11-02T10:00:00Z');
  const before = await row(id);
  const res = await json(['address', String(id), '--person', 'ann']);
  assert.deepEqual(res, { id: String(id), status: 'approved', target_person: 'ann', previous: 'ann', already: true });
  assert.deepEqual(await row(id), before);
});

test('address: a sent or skipped draft is refused (exit 3) and left untouched', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  for (const status of ['sent', 'skipped']) {
    const id = await draft(status);
    const before = await row(id);
    await refused(['address', String(id), '--person', 'ann'], 3);
    assert.deepEqual(await row(id), before);
  }
});

test('address: an unknown draft or an unknown person is exit 3 and the row is untouched', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const id = await draft('waiting');
  const before = await row(id);
  await refused(['address', String(id), '--person', 'nobody'], 3);
  assert.deepEqual(await row(id), before);
  await refused(['address', String(id + 1000), '--person', 'ann'], 3);
});

test('address: a missing draft id, a missing --person or a non-numeric id is exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const id = await draft('waiting');
  await refused(['address'], 2);
  await refused(['address', String(id)], 2);
  await refused(['address', String(id), '--person'], 2);
  await refused(['address', '--person', 'ann'], 2);
  await refused(['address', 'abc', '--person', 'ann'], 2);
  assert.equal((await row(id)).target_person, null);
});

test('queue --unaddressed lists only NULL-target rows, ANDed with --status, in the unchanged row shape', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const wNull = await draft('waiting');
  await draft('waiting', 'ann');
  const aNull = await draft('approved');
  await draft('approved', 'ann');
  const all = await json(['queue', '--status', 'all']);
  assert.equal(all.length, 4);
  const waiting = await json(['queue', '--unaddressed']);
  assert.deepEqual(waiting.map(r => r.id), [String(wNull)]);
  assert.deepEqual(Object.keys(waiting[0]), ['id', 'network', 'kind', 'status', 'target_url', 'body', 'created_at', 'skip_reason']);
  assert.deepEqual((await json(['queue', '--status', 'approved', '--unaddressed'])).map(r => r.id), [String(aNull)]);
  assert.deepEqual((await json(['queue', '--unaddressed', '--status', 'all'])).map(r => r.id), [String(wNull), String(aNull)]);
  await json(['address', String(wNull), '--person', 'ann']);
  assert.deepEqual(await json(['queue', '--unaddressed']), []);
});

test('help names address and queue --unaddressed', { timeout: 60_000 }, () => {
  const r = spawnSync(process.execPath, [socPath], { env: { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' }, timeout: 10_000 });
  const help = r.stdout.toString();
  assert.ok(help.split('\n').some(l => l.includes('address <draft-id> --person')), 'help should carry the address line');
  assert.ok(help.split('\n').some(l => l.includes('queue ') && l.includes('--unaddressed')), 'help should carry --unaddressed on the queue line');
});
