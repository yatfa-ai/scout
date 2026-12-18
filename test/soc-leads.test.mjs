// Pins `soc leads [--stage <s>] [--stage-before <ISO 8601>] [--untouched] [--network <n>] [--limit <n>]`
// (bin/soc.mjs#commands.leads): the read-only lead readout joining leads.stage / stage_at to the
// person's sent and unsent drafts and contact points.
//
//   - the stage list the command accepts equals the database's `leads_stage_check`
//   - keys in pinned order, order stage_at asc / id asc, one row per lead whatever the drafts count
//   - --stage, --stage-before (exclusive), --untouched, --limit and their exit-2 refusals
//   - sent_at >= stage_at is inclusive; a draft sent before the stage does not count
//   - suppressed (bounced / opted_out) leads are listed with suppressed:true and dropped by --untouched
//   - the command writes nothing
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_leads_test_${process.pid}`;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — leads checks skipped';

async function reset() {
  await sql('delete from contact_points');
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from leads');
  await sql('delete from people');
}

const KEYS = ['id', 'person', 'name', 'network', 'channels', 'stage', 'stage_at', 'days_in_stage',
  'deferred_until', 'days_until_due', 'open_drafts', 'sent_since_stage', 'hand_sent_since_stage', 'last_sent_at', 'suppressed'];

// A lead whose stage_at is set explicitly (the trigger only rewrites it on UPDATE).
async function lead(personId, stage, stageAt) {
  await sql(`insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`,
    [personId, `Name of ${personId}`]);
  return (await sql(`insert into leads (person, stage, stage_at) values ($1, $2, $3) returning id`,
    [personId, stage, stageAt]))[0].id;
}

const draft = (personId, status, sentAt = null, kind = 'dm') => sql(
  `insert into drafts (network, kind, status, body, target_person, sent_at)
   values ('linkedin', $1, $2, 'body', $3, $4)`, [kind, status, personId, sentAt]);

const contact = (personId, status, address = `${personId}@example.com`) => sql(
  `insert into contact_points (person, channel, address, status) values ($1, 'email', $2, $3)`,
  [personId, address, status]);

const list = async (...args) => JSON.parse((await socOk(['leads', ...args])).stdout);
const people = rows => rows.map(r => r.person);

async function refused(args, code = 2) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

test('leads: the stages the command accepts equal leads_stage_check in the database', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const def = (await sql(`select pg_get_constraintdef(oid) as d from pg_constraint where conname = 'leads_stage_check'`))[0].d;
  const inDb = [...def.matchAll(/'([a-z]+)'/g)].map(m => m[1]).sort();
  assert.equal(inDb.length, 8);
  // every database stage is accepted by the command...
  await reset();
  for (const s of inDb) {
    const r = await soc(['leads', '--stage', s]);
    assert.equal(r.code, 0, `--stage ${s} must be accepted:\n${r.output}`);
  }
  // ...and the refusal lists exactly the database's stages, no more and no fewer.
  const bad = await soc(['leads', '--stage', 'nonsense']);
  assert.equal(bad.code, 2);
  const listed = bad.stderr.split('expected ')[1].trim().split(', ').sort();
  assert.deepEqual(listed, inDb);
});

test('leads: with no filter lists every lead with the pinned keys, oldest stage first, ids as strings', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const a = await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  await lead('bob', 'candidate', '2026-10-01T10:00:00Z');
  await draft('ann', 'sent', '2026-11-05T10:00:00Z');
  await draft('ann', 'waiting');
  const rows = await list();
  assert.deepEqual(people(rows), ['bob', 'ann']);
  for (const r of rows) assert.deepEqual(Object.keys(r), KEYS);
  const ann = rows[1];
  assert.equal(ann.id, String(a));
  assert.equal(typeof ann.id, 'string');
  assert.equal(ann.name, 'Name of ann');
  assert.equal(ann.network, 'linkedin');
  assert.equal(ann.stage, 'connected');
  assert.equal(new Date(ann.stage_at).toISOString(), '2026-11-01T10:00:00.000Z');
  assert.equal(ann.open_drafts, 1);
  assert.equal(ann.sent_since_stage, 1);
  assert.equal(new Date(ann.last_sent_at).toISOString(), '2026-11-05T10:00:00.000Z');
  assert.equal(ann.suppressed, false);
  assert.equal(rows[0].last_sent_at, null);
  assert.equal(rows[0].open_drafts, 0);
  assert.equal(rows[0].sent_since_stage, 0);
});

test('leads: days_in_stage is whole days on the database clock', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('old', 'invited', new Date(Date.now() - (3 * 86400 + 3600) * 1000).toISOString());
  await lead('new', 'invited', new Date(Date.now() - 3600 * 1000).toISOString());
  const rows = await list();
  assert.deepEqual(rows.map(r => [r.person, r.days_in_stage]), [['old', 3], ['new', 0]]);
});

test('leads: several drafts per person never multiply the lead row (aggregated per lead)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  await lead('bob', 'connected', '2026-11-02T10:00:00Z');
  await contact('ann', 'bounced', 'a1@example.com');
  await contact('ann', 'opted_out', 'a2@example.com');
  for (const s of ['draft', 'waiting', 'approved']) await draft('ann', s);
  await draft('ann', 'sent', '2026-11-03T10:00:00Z');
  await draft('ann', 'sent', '2026-11-04T10:00:00Z', 'connect');
  await draft('ann', 'skipped');
  const rows = await list();
  assert.equal(rows.length, 2);
  assert.deepEqual(rows.map(r => [r.person, r.open_drafts, r.sent_since_stage]), [['ann', 3, 2], ['bob', 0, 0]]);
});

test('leads: a draft with a NULL target_person matches nobody', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  await draft(null, 'waiting');
  await draft(null, 'sent', '2026-11-05T10:00:00Z');
  const [row] = await list();
  assert.equal(row.open_drafts, 0);
  assert.equal(row.sent_since_stage, 0);
  assert.equal(row.last_sent_at, null);
  assert.deepEqual(people(await list('--untouched')), ['ann']);
});

test('leads --stage filters to one stage; an unknown stage and a trailing flag are exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  await lead('bob', 'talking', '2026-11-02T10:00:00Z');
  await lead('cy', 'connected', '2026-11-03T10:00:00Z');
  assert.deepEqual(people(await list('--stage', 'connected')), ['ann', 'cy']);
  assert.deepEqual(people(await list('--stage', 'dead')), []);
  await refused(['leads', '--stage', 'accepted']);
  await refused(['leads', '--stage']);
});

test('leads --stage-before is an exclusive bound; a bad or missing value is exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('before', 'connected', '2026-11-01T09:59:59Z');
  await lead('equal', 'connected', '2026-11-01T10:00:00Z');
  await lead('after', 'connected', '2026-11-01T10:00:01Z');
  assert.deepEqual(people(await list('--stage-before', '2026-11-01T10:00:00Z')), ['before']);
  assert.deepEqual(people(await list('--stage-before', '2026-11-01T10:00:01Z')), ['before', 'equal']);
  await refused(['leads', '--stage-before', 'yesterday']);
  await refused(['leads', '--stage-before']);
});

test('leads --untouched drops a lead with an open draft, each of draft / waiting / approved', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('clean', 'connected', '2026-11-01T10:00:00Z');
  for (const s of ['draft', 'waiting', 'approved']) {
    await lead(`open-${s}`, 'connected', '2026-11-01T10:00:00Z');
    await draft(`open-${s}`, s);
  }
  await lead('skipped', 'connected', '2026-11-01T10:00:00Z');
  await draft('skipped', 'skipped');
  assert.deepEqual(people(await list('--untouched')).sort(), ['clean', 'skipped']);
  assert.equal((await list()).length, 5);
});

test('leads --untouched: a draft sent after stage_at is a touch, one sent before it is not (inclusive boundary)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('sent-after', 'connected', '2026-11-10T10:00:00Z');
  await draft('sent-after', 'sent', '2026-11-11T10:00:00Z');
  // A connect request sent BEFORE acceptance is not a touch of the connected stage.
  await lead('sent-before', 'connected', '2026-11-10T10:00:00Z');
  await draft('sent-before', 'sent', '2026-11-01T10:00:00Z', 'connect');
  // sent_at equal to stage_at counts (>=).
  await lead('sent-equal', 'connected', '2026-11-10T10:00:00Z');
  await draft('sent-equal', 'sent', '2026-11-10T10:00:00Z');
  assert.deepEqual(people(await list('--untouched')), ['sent-before']);
  const all = Object.fromEntries((await list()).map(r => [r.person, r]));
  assert.equal(all['sent-before'].sent_since_stage, 0);
  assert.equal(new Date(all['sent-before'].last_sent_at).toISOString(), '2026-11-01T10:00:00.000Z',
    'last_sent_at looks at any time, not just since the stage');
  assert.equal(all['sent-equal'].sent_since_stage, 1);
  assert.equal(all['sent-after'].sent_since_stage, 1);
});

const handSent = (personId, ts, draftId = null) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, text, draft_id)
   values ($1, $2, 'linkedin', 'out', 'dm', $3, 'hello', $4)`,
  [`hs-${process.pid}-${personId}-${ts}`, ts, personId, draftId]);

test('leads --untouched: a hand-sent out interaction (no draft) since stage_at is a touch; one before it, or an approximate ~ stamp, is not', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('hand-after', 'connected', '2026-11-10T10:00:00Z');
  await handSent('hand-after', '2026-11-11 08:00');
  await lead('hand-equal', 'connected', '2026-11-10T10:00:00Z');
  await handSent('hand-equal', '2026-11-10T10:00:59Z');   // same minute as stage_at: inclusive
  await lead('hand-before', 'connected', '2026-11-10T10:00:00Z');
  await handSent('hand-before', '2026-11-09 23:59');
  await lead('hand-approx', 'connected', '2026-11-10T10:00:00Z');
  await handSent('hand-approx', '~2026-11-12');
  assert.deepEqual(people(await list('--untouched')).sort(), ['hand-approx', 'hand-before']);
  const all = Object.fromEntries((await list()).map(r => [r.person, r]));
  assert.equal(all['hand-after'].hand_sent_since_stage, 1);
  assert.equal(all['hand-equal'].hand_sent_since_stage, 1);
  assert.equal(all['hand-before'].hand_sent_since_stage, 0);
  assert.equal(all['hand-approx'].hand_sent_since_stage, 0);
  assert.equal(all['hand-after'].sent_since_stage, 0, 'a hand-sent message never touches the draft-based key');
});

test('leads: a bounced or opted_out contact point is listed as suppressed and dropped by --untouched; an active one is not', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('bounced', 'connected', '2026-11-01T10:00:00Z');
  await contact('bounced', 'bounced');
  await lead('optout', 'connected', '2026-11-02T10:00:00Z');
  await contact('optout', 'opted_out');
  await lead('active', 'connected', '2026-11-03T10:00:00Z');
  await contact('active', 'active');
  const all = Object.fromEntries((await list()).map(r => [r.person, r.suppressed]));
  assert.deepEqual(all, { bounced: true, optout: true, active: false });
  assert.deepEqual(people(await list('--untouched')), ['active']);
});

test('leads --stage connected --untouched is "accepted and not written to"', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('waiting-on-us', 'connected', '2026-11-01T10:00:00Z');
  await lead('written-to', 'connected', '2026-11-02T10:00:00Z');
  await draft('written-to', 'sent', '2026-11-03T10:00:00Z');
  await lead('talking', 'talking', '2026-11-01T10:00:00Z');
  assert.deepEqual(people(await list('--stage', 'connected', '--untouched')), ['waiting-on-us']);
});

test('leads --limit trims after the order; a bad value is exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('c', 'connected', '2026-11-03T10:00:00Z');
  await lead('a', 'connected', '2026-11-01T10:00:00Z');
  await lead('b', 'connected', '2026-11-02T10:00:00Z');
  assert.deepEqual(people(await list('--limit', '2')), ['a', 'b']);
  assert.equal((await list()).length, 3);
  for (const bad of ['0', '501', 'x', '-1']) await refused(['leads', '--limit', bad]);
  await refused(['leads', '--limit']);
});

test('leads: equal stage_at orders by id ascending', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('first', 'connected', '2026-11-01T10:00:00Z');
  await lead('second', 'connected', '2026-11-01T10:00:00Z');
  assert.deepEqual(people(await list()), ['first', 'second']);
});

test('leads writes nothing: row counts and updated_at are unchanged', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  await draft('ann', 'waiting');
  await contact('ann', 'bounced');
  const snapshot = async () => JSON.stringify([
    await sql('select id, stage, stage_at, updated_at from leads order by id'),
    await sql('select id, status, sent_at from drafts order by id'),
    await sql('select id, status from contact_points order by id'),
    await sql('select count(*)::int as n from ledger'),
    await sql('select count(*)::int as n from interactions'),
  ]);
  const before = await snapshot();
  await list();
  await list('--untouched', '--stage', 'connected');
  assert.equal(await snapshot(), before);
});

test('leads: deferred_until is plain text and days_until_due is on the database clock (ahead, overdue, no date, not deferred)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const mk = async (id, stage, offset) => {
    await sql(`insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`, [id, `Name of ${id}`]);
    await sql(`insert into leads (person, stage, stage_at, deferred_until)
               values ($1, $2, ('2026-11-0' || $3::text || 'T10:00:00Z')::timestamptz, case when $4::int is null then null else current_date + $4::int end)`,
      [id, stage, String(['ahead', 'overdue', 'nodate', 'plain'].indexOf(id) + 1), offset]);
  };
  await mk('ahead', 'deferred', 5);
  await mk('overdue', 'deferred', -3);
  await mk('nodate', 'deferred', null);
  await mk('plain', 'talking', null);
  const rows = Object.fromEntries((await list()).map(r => [r.person, r]));
  const expected = (await sql(`select to_char(current_date + 5, 'YYYY-MM-DD') as d`))[0].d;
  assert.equal(typeof rows.ahead.deferred_until, 'string', 'plain text, never a Date');
  assert.equal(rows.ahead.deferred_until, expected);
  assert.equal(rows.ahead.days_until_due, 5);
  assert.equal(rows.overdue.days_until_due, -3);
  assert.equal(typeof rows.overdue.deferred_until, 'string');
  for (const p of ['nodate', 'plain']) {
    assert.strictEqual(rows[p].deferred_until, null, p);
    assert.strictEqual(rows[p].days_until_due, null, p);
  }
  const only = await list('--stage', 'deferred');
  assert.deepEqual(people(only), ['ahead', 'overdue', 'nodate'], 'filters and order unchanged');
});

test('leads: channels is people.network plus every contact point channel (sorted, distinct, any status); several contact points never multiply the row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('both', 'connected', '2026-11-01T10:00:00Z');
  await contact('both', 'active', 'both@example.com');
  await sql(`insert into contact_points (person, channel, address, status) values ('both', 'email', 'second@example.com', 'active')`);
  await lead('bare', 'connected', '2026-11-02T10:00:00Z');
  await lead('bnc', 'connected', '2026-11-03T10:00:00Z');
  await contact('bnc', 'bounced', 'bnc@example.com');
  const by = Object.fromEntries((await list()).map(r => [r.person, r]));
  assert.equal(Object.keys(by).length, 3, 'one row per lead');
  assert.deepEqual(by.both.channels, ['email', 'linkedin']);
  assert.equal(by.both.network, 'linkedin');
  assert.deepEqual(by.bare.channels, ['linkedin'], 'no contact point: just people.network');
  assert.deepEqual(by.bnc.channels, ['email', 'linkedin'], 'a bounced contact point is still a channel');
  assert.equal(by.bnc.suppressed, true);
});

test('leads --network: a person filed on linkedin with an email contact point is listed under both channels; a linkedin-only person is absent under email', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('mixed', 'connected', '2026-11-01T10:00:00Z');
  await contact('mixed', 'active', 'mixed@example.com');
  await lead('only', 'connected', '2026-11-02T10:00:00Z');
  assert.deepEqual(people(await list('--network', 'email')), ['mixed']);
  assert.deepEqual(people(await list('--network', 'linkedin')), ['mixed', 'only']);
  const [row] = await list('--network', 'email');
  assert.deepEqual(Object.keys(row), KEYS, 'row shape and key order unchanged');
  assert.equal(row.network, 'linkedin', 'network still prints people.network');
  assert.deepEqual(row.channels, ['email', 'linkedin'], 'channels still lists every channel');
});

test('leads --network: a bounced or opted_out contact point still matches, and suppressed says so', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('bnc', 'connected', '2026-11-01T10:00:00Z');
  await contact('bnc', 'bounced');
  await lead('opt', 'connected', '2026-11-02T10:00:00Z');
  await contact('opt', 'opted_out');
  const rows = await list('--network', 'email');
  assert.deepEqual(people(rows), ['bnc', 'opt']);
  assert.deepEqual(rows.map(r => r.suppressed), [true, true]);
});

test('leads --network: two contact points on the channel are still one row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('dup', 'connected', '2026-11-01T10:00:00Z');
  await contact('dup', 'active', 'one@example.com');
  await contact('dup', 'active', 'two@example.com');
  assert.deepEqual(people(await list('--network', 'email')), ['dup']);
});

test('leads --network: ANDs with --stage, --stage-before and --untouched, and --limit applies after it', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('c1', 'connected', '2026-11-01T10:00:00Z');
  await contact('c1', 'active');
  await lead('t1', 'talking', '2026-11-02T10:00:00Z');
  await contact('t1', 'active');
  await lead('c2', 'connected', '2026-11-03T10:00:00Z');
  await contact('c2', 'active');
  await draft('c2', 'waiting');
  await lead('c3', 'connected', '2026-11-04T10:00:00Z');
  await lead('c4', 'connected', '2026-11-05T10:00:00Z');
  await contact('c4', 'active');
  assert.deepEqual(people(await list('--network', 'email', '--stage', 'connected')), ['c1', 'c2', 'c4']);
  assert.deepEqual(people(await list('--network', 'email', '--stage-before', '2026-11-03T00:00:00Z')), ['c1', 't1']);
  assert.deepEqual(people(await list('--network', 'email', '--stage', 'connected', '--untouched')), ['c1', 'c4'], 'c2 has an open draft');
  assert.deepEqual(people(await list('--network', 'email', '--limit', '2')), ['c1', 't1'], 'limit trims after the filter and the order');
  assert.deepEqual(people(await list('--stage', 'connected', '--untouched')), ['c1', 'c3', 'c4'], 'without the flag nobody is dropped');
});

test('leads --network: an unused channel is [] and a trailing --network is exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected', '2026-11-01T10:00:00Z');
  assert.deepEqual(await list('--network', 'carrier-pigeon'), []);
  const r = await soc(['leads', '--network']);
  assert.equal(r.code, 2, r.output);
  assert.equal(r.stdout, '');
  assert.equal(r.stderr.trim().split('\n').length, 1);
});
