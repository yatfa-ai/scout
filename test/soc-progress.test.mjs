// Pins `soc progress [--campaign <id|name>]` (bin/soc.mjs#commands.progress): the read-only per-campaign
// lifetime figures, copied from the Django admin (web-django/social/admin.py `CampaignsAdmin.get_queryset`,
// `_contacted_in`, `_replied_in`, `_awaiting_reply_people`) and mirroring web-django/tests/test_admin_campaigns.py.
//
//   (a) the pinned key list, and counts by status (2 waiting, 1 approved, 3 sent, 1 skipped; a draft-status row counts in `drafts` only).
//   (b) an imported past contact (out interaction, no draft) is contacted but not sent.
//   (c) a reply naming another campaign does not count in `replied`; a reply naming none counts in every campaign its sender was contacted in.
//   (d) needs_reply drops a person with an open draft; a draft-status row does not hide them; sum equals `soc needs-reply --campaign`.
//   (e) sent_24h is on the DB clock; last_sent_at is the newest sent_at.
//   (f) an empty campaign prints zeros and a null last_sent_at; rows are in id order; --campaign keeps one (by id or name).
//   (g) unknown campaign exit 3; junk or valueless flags exit 2.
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

const SCRATCH_DB = `scout_soc_progress_test_${process.pid}`;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — progress checks skipped';



const person = (id, network = 'linkedin') => sql(
  `insert into people (id, name, network, first_seen, status) values ($1, $2, $3, current_date, 'watching')`,
  [id, `Name of ${id}`, network]);

let seq = 0;
const message = (personId, direction, ts, { campaign = null } = {}) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, campaign_id, text)
   values ($1, $2, 'linkedin', $3, 'dm', $4, $5, $6)`,
  [`m-${++seq}`, ts, direction, personId, campaign, `${direction} ${ts}`]);

const draftTo = async (personId, status, campaign = null, sentAgo = null) => (await sql(
  `insert into drafts (network, kind, status, body, target_person, campaign_id, sent_at)
   values ('linkedin', 'dm', $1, 'body', $2, $3, case when $4::text is null then null else now() - $4::interval end) returning id`,
  [status, personId, campaign, sentAgo]))[0].id;

const mkCampaign = async name => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, 'progress', 'active') returning id`, [name]))[0].id;

const progress = async (...args) => JSON.parse((await socOk(['progress', ...args])).stdout);
const row = async (c) => (await progress('--campaign', String(c)))[0];

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

const KEYS = ['id', 'name', 'status', 'drafts', 'waiting', 'approved', 'sent', 'skipped', 'sent_24h', 'last_sent_at', 'contacted', 'replied', 'needs_reply'];

test('progress counts a campaign\'s drafts by status and prints the pinned keys (a)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Counts');
  for (let i = 0; i < 2; i++) await draftTo(null, 'waiting', c);
  await draftTo(null, 'approved', c);
  await draftTo(null, 'sent', c, '30 hours');
  await draftTo(null, 'sent', c, '2 hours');
  await draftTo(null, 'sent', c, '1 hour');
  await draftTo(null, 'skipped', c);
  await draftTo(null, 'draft', c);
  const r = await row(c);
  assert.deepEqual(Object.keys(r), KEYS);
  const { last_sent_at, ...rest } = r;
  assert.deepEqual(rest, {
    id: String(c), name: 'Counts', status: 'active', drafts: 8, waiting: 2, approved: 1, sent: 3, skipped: 1,
    sent_24h: 2, contacted: 0, replied: 0, needs_reply: 0,
  });
  assert.match(last_sent_at, /^\d{4}-\d\d-\d\dT/);
  const [{ expected }] = await sql(`select max(sent_at) as expected from drafts where campaign_id = $1`, [c]);
  assert.equal(new Date(last_sent_at).getTime(), expected.getTime(), 'last_sent_at is the newest sent_at');
});

test('progress: an imported past contact (out interaction, no draft) counts in contacted but not in sent (b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Imported');
  await person('old');
  await message('old', 'out', '2026-11-01T09:00:00Z', { campaign: c });
  await person('sentone');
  await draftTo('sentone', 'sent', c, '1 hour');
  await message('sentone', 'out', '2026-12-01T09:00:00Z', { campaign: c });
  const r = await row(c);
  assert.equal(r.sent, 1);
  assert.equal(r.contacted, 2, 'the imported contact and the sent one, the sent one once');
});

test('progress: a reply naming another campaign is not a reply here; a reply naming none counts in every campaign its sender was contacted in (c)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const a = await mkCampaign('A');
  const b = await mkCampaign('B');
  await person('other');   // contacted in A, replies naming B
  await message('other', 'out', '2026-12-01T09:00:00Z', { campaign: a });
  await message('other', 'in', '2026-12-02T09:00:00Z', { campaign: b });
  await person('legacy');  // contacted in A and B, reply names none
  await message('legacy', 'out', '2026-12-01T09:00:00Z', { campaign: a });
  await message('legacy', 'out', '2026-12-01T10:00:00Z', { campaign: b });
  await message('legacy', 'in', '2026-12-02T09:00:00Z');
  await person('stranger'); // replied naming A but was never contacted in it
  await message('stranger', 'in', '2026-12-02T09:00:00Z', { campaign: a });
  const [ra, rb] = await progress();
  assert.deepEqual([ra.contacted, ra.replied], [2, 1], 'A: legacy only; other replied naming B');
  assert.deepEqual([rb.contacted, rb.replied], [1, 1], 'B: legacy contacted and replied (NULL arm)');
});

test('progress: needs_reply drops a person with an open draft, keeps a draft-status one, and sums to soc needs-reply --campaign (d)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Needs');
  for (const id of ['plain', 'open', 'drafty', 'answered']) {
    await person(id);
    await message(id, 'out', '2026-12-01T09:00:00Z', { campaign: c });
    await message(id, 'in', '2026-12-02T09:00:00Z', { campaign: c });
  }
  await message('answered', 'out', '2026-12-03T09:00:00Z', { campaign: c });
  await draftTo('open', 'waiting', c);
  await draftTo('drafty', 'draft', c);
  const r = await row(c);
  assert.equal(r.contacted, 4);
  assert.equal(r.replied, 4);
  assert.equal(r.needs_reply, 2, 'plain and drafty; open has a waiting draft, answered was written to last');
  const listed = JSON.parse((await socOk(['needs-reply', '--campaign', String(c)])).stdout);
  assert.equal(listed.length, r.needs_reply);
});

test('progress: an empty campaign prints zeros and a null last_sent_at; rows are in id order; --campaign takes an id or a name (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const first = await mkCampaign('Empty');
  const second = await mkCampaign('Second');
  const rows = await progress();
  assert.deepEqual(rows.map(r => r.id), [String(first), String(second)]);
  assert.deepEqual(rows[0], {
    id: String(first), name: 'Empty', status: 'active', drafts: 0, waiting: 0, approved: 0, sent: 0, skipped: 0,
    sent_24h: 0, last_sent_at: null, contacted: 0, replied: 0, needs_reply: 0,
  });
  assert.deepEqual((await progress('--campaign', 'Second')).map(r => r.name), ['Second']);
  assert.deepEqual((await progress('--campaign', String(first))).map(r => r.name), ['Empty']);
});

test('progress refusals: an unknown campaign is exit 3; a junk or valueless flag is exit 2 (g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await refused(['progress', '--campaign', 'No such campaign'], 3);
  await refused(['progress', '--campaign'], 2);
  await refused(['progress', '--bogus'], 2);
  await refused(['progress', '--limit', '5'], 2);
  await refused(['progress', 'stray'], 2);
});
