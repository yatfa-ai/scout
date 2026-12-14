// Pins `soc messages <person-id> [--campaign <id|name>] [--limit <n>]` (bin/soc.mjs#commands.messages):
// the read-only readout of one person's `interactions` rows, both directions, oldest first.
//
//   (a) both directions of one person in chronological order, none of another person's rows.
//   (b) a reply shows its in_reply_to and the parent's campaign in campaign_id; an unlinked reply
//       shows in_reply_to null.
//   (c) --campaign by id and by name keeps only that campaign's messages; an unknown campaign exits 3.
//   (d) --limit 2 over four messages returns the newest two, oldest first; --limit 0 and 501 exit 2.
//   (e) an unknown person exits 3 with empty stdout; a known person with no messages prints [].
//   (f) the row key list equals the pinned list exactly.
//   (g) an approximate "~" ts sorts last under the "C" collation.
//   (h) the command writes nothing, and `soc contract` output is byte-identical.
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

const SCRATCH_DB = `scout_soc_messages_test_${process.pid}`;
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

// Every example starts from an empty ledger so the hand-out can be compared as a WHOLE SET rather
// than by membership: "these rows and no others" is what catches a row that should have been
// withheld. interactions references drafts(id) with no ON DELETE, so it goes first.
async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from addons');
  // After drafts, because `drafts.target_person` references people(id). Nothing in this suite
  // writes questions or leads, the two other tables that reference people.
  await sql('delete from people');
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — messages checks skipped';

const KEYS = ['id', 'ts', 'direction', 'network', 'kind', 'campaign_id', 'in_reply_to', 'draft_id', 'post_url', 'addon', 'text', 'note'];

const person = id => sql(
  `insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`,
  [id, `Name of ${id}`]);

const mkCampaign = async name => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, 'messages', 'active') returning id`, [name]))[0].id;

// `id` is explicit so a test can name the row it links to; ts text is stored as given.
const message = (id, personId, direction, ts, { campaign = null, replyTo = null, draft = null, text = null } = {}) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, campaign_id, in_reply_to, draft_id, text)
   values ($1, $2, 'linkedin', $3, 'dm', $4, $5, $6, $7, $8)`,
  [id, ts, direction, personId, campaign, replyTo, draft, text ?? `${direction} ${ts}`]);

const messages = async (...args) => JSON.parse((await socOk(['messages', ...args])).stdout);
const ids = rows => rows.map(r => r.id);

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
  return r;
}

test('messages returns both directions of one person in chronological order and none of another person\'s (a)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await person('bob');
  await message('m3', 'ann', 'in', '2026-12-03T09:00:00Z');
  await message('m1', 'ann', 'out', '2026-12-01T09:00:00Z');
  await message('b1', 'bob', 'out', '2026-12-02T09:00:00Z');
  await message('m2', 'ann', 'in', '2026-12-02T09:00:00Z');
  const rows = await messages('ann');
  assert.deepEqual(ids(rows), ['m1', 'm2', 'm3']);
  assert.deepEqual(rows.map(r => r.direction), ['out', 'in', 'in']);
});

test('messages: a reply shows in_reply_to and the parent\'s campaign; an unlinked reply shows in_reply_to null (b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Threads');
  await person('ann');
  await message('out1', 'ann', 'out', '2026-12-01T09:00:00Z', { campaign: c });
  await message('in1', 'ann', 'in', '2026-12-02T09:00:00Z', { campaign: c, replyTo: 'out1' });
  await message('in2', 'ann', 'in', '2026-12-03T09:00:00Z');
  const [out1, in1, in2] = await messages('ann');
  assert.equal(out1.in_reply_to, null);
  assert.equal(in1.in_reply_to, 'out1');
  assert.equal(in1.campaign_id, String(c));
  assert.equal(in2.in_reply_to, null);
  assert.equal(in2.campaign_id, null);
});

test('messages: draft_id prints as a string, nulls stay null (b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const d = (await sql(
    `insert into drafts (network, kind, status, body, target_person) values ('linkedin', 'dm', 'sent', 'b', 'ann') returning id`))[0].id;
  await message('out1', 'ann', 'out', '2026-12-01T09:00:00Z', { draft: d });
  await message('in1', 'ann', 'in', '2026-12-02T09:00:00Z');
  const [o, i] = await messages('ann');
  assert.equal(o.draft_id, String(d));
  assert.equal(typeof o.draft_id, 'string');
  assert.equal(i.draft_id, null);
  assert.equal(i.note, null);
  assert.equal(i.addon, null);
});

test('messages --campaign by id and by name keeps only that campaign\'s messages; unknown campaign exits 3 (c)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const a = await mkCampaign('Alpha');
  const b = await mkCampaign('Beta');
  await person('ann');
  await message('a1', 'ann', 'out', '2026-12-01T09:00:00Z', { campaign: a });
  await message('b1', 'ann', 'out', '2026-12-02T09:00:00Z', { campaign: b });
  await message('n1', 'ann', 'in', '2026-12-03T09:00:00Z');
  await message('a2', 'ann', 'in', '2026-12-04T09:00:00Z', { campaign: a });
  assert.deepEqual(ids(await messages('ann', '--campaign', String(a))), ['a1', 'a2']);
  assert.deepEqual(ids(await messages('ann', '--campaign', 'Beta')), ['b1']);
  assert.deepEqual(ids(await messages('--campaign', 'Alpha', 'ann')), ['a1', 'a2'], 'flag order does not matter');
  await refused(['messages', 'ann', '--campaign', 'Nope'], 3);
});

test('messages --limit keeps the newest n and prints them oldest first; out-of-range limits exit 2 (d)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  for (const [id, ts] of [['m1', '2026-12-01'], ['m2', '2026-12-02'], ['m3', '2026-12-03'], ['m4', '2026-12-04']]) {
    await message(id, 'ann', 'out', ts);
  }
  assert.deepEqual(ids(await messages('ann', '--limit', '2')), ['m3', 'm4']);
  assert.deepEqual(ids(await messages('ann', '--limit', '500')), ['m1', 'm2', 'm3', 'm4']);
  await refused(['messages', 'ann', '--limit', '0'], 2);
  await refused(['messages', 'ann', '--limit', '501'], 2);
  await refused(['messages', 'ann', '--limit', 'x'], 2);
  await refused(['messages', 'ann', '--limit'], 2);
});

test('messages: unknown person exits 3 with empty stdout; a person with no messages prints [] (e)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await message('orphan', 'ghost', 'in', '2026-12-01T09:00:00Z');
  const r = await refused(['messages', 'nobody'], 3);
  assert.match(r.stderr, /no such person "nobody"/);
  await refused(['messages', 'ghost'], 3);   // interactions.person has no FK: existence is checked against people
  const r2 = await socOk(['messages', 'ann']);
  assert.deepEqual(JSON.parse(r2.stdout), []);
});

test('messages: a missing or extra positional or an unknown flag exits 2 (e)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await refused(['messages'], 2);
  await refused(['messages', 'ann', 'bob'], 2);
  await refused(['messages', 'ann', '--bogus'], 2);
});

test('messages: each row has exactly the pinned keys in order (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await message('m1', 'ann', 'out', '2026-12-01T09:00:00Z');
  const rows = await messages('ann');
  assert.deepEqual(Object.keys(rows[0]), KEYS);
});

test('messages: an approximate ~ ts sorts last under the C collation, and a limit keeps it as the newest (g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await message('m1', 'ann', 'out', '2026-12-01T09:00:00Z');
  await message('m2', 'ann', 'in', '~2026-11-01');
  await message('m3', 'ann', 'in', '2026-12-05T09:00:00Z');
  assert.deepEqual(ids(await messages('ann')), ['m1', 'm3', 'm2']);
  assert.deepEqual(ids(await messages('ann', '--limit', '1')), ['m2']);
});

test('messages writes nothing and leaves the soc contract output byte-identical (h)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await message('m1', 'ann', 'out', '2026-12-01T09:00:00Z');
  const counts = async () => JSON.stringify(await sql(
    `select (select count(*) from interactions) i, (select count(*) from people) p,
            (select count(*) from drafts) d, (select count(*) from campaigns) c, (select count(*) from ledger) l`));
  const before = await counts();
  const contractBefore = (await socOk(['contract'])).stdout;
  await messages('ann');
  await messages('ann', '--limit', '1');
  assert.equal(await counts(), before);
  assert.equal((await socOk(['contract'])).stdout, contractBefore);
  assert.ok(!('messages' in JSON.parse(contractBefore).commands), 'messages is not an add-on contract command');
});
