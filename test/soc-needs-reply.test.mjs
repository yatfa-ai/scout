// Pins `soc needs-reply [--campaign <id|name>] [--network <n>] [--limit <n>]` (bin/soc.mjs#commands['needs-reply']):
// the read-only "needs a human next" worklist, copied from the Django admin's definition
// (web-django/social/admin.py `_awaiting_reply_people`, `_last_direction`, `_has_open_draft`,
// `_contacted_in`) and mirroring web-django/tests/test_admin_campaigns.py's cases.
//
//   (a) the latest message inbound and no open draft: listed.
//   (b) a waiting or approved draft addressed to the person hides them.
//   (c) a draft-status draft does not hide them.
//   (d) a later outbound message removes them.
//   (e) a person with no messages is absent; so is a message whose person is not in `people`.
//   (f) --campaign: contacted via a sent draft and via an out interaction both appear, a person
//       whose only campaign message is inbound does not; unknown campaign exit 3; --limit 0 / 501 exit 2.
//   (g) --network.
//   (h) the row keys end in the pinned list; oldest waiting first; --limit trims after the order.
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

const SCRATCH_DB = `scout_soc_needs_reply_test_${process.pid}`;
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
  await sql('delete from contact_points');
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — needs-reply checks skipped';

const KEYS = ['id', 'name', 'network', 'channels', 'status', 'last_in_ts', 'last_in_id', 'campaign_id', 'text'];


const person = (id, network = 'linkedin') => sql(
  `insert into people (id, name, network, first_seen, status) values ($1, $2, $3, current_date, 'watching')`,
  [id, `Name of ${id}`, network]);

let seq = 0;
const message = (personId, direction, ts, { campaign = null, text = null, network = 'linkedin' } = {}) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, campaign_id, text)
   values ($1, $2, $3, $4, 'dm', $5, $6, $7)`,
  [`m-${++seq}`, ts, network, direction, personId, campaign, text ?? `${direction} ${ts}`]);

const draftTo = async (personId, status, campaign = null) => (await sql(
  `insert into drafts (network, kind, status, body, target_person, campaign_id)
   values ('linkedin', 'dm', $1, 'body', $2, $3) returning id`, [status, personId, campaign]))[0].id;

const contactPoint = (personId, status, address, channel = 'email') => sql(
  `insert into contact_points (person, channel, address, status) values ($1, $2, $3, $4)`,
  [personId, channel, address, status]);

const mkCampaign = async name => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, 'needs-reply', 'active') returning id`, [name]))[0].id;

const list = async (...args) => JSON.parse((await socOk(['needs-reply', ...args])).stdout);
const ids = rows => rows.map(r => r.id);

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

test('needs-reply lists a person whose latest message is inbound and who has no open draft, with the pinned keys (a, h)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Keys');
  await person('ann');
  await message('ann', 'out', '2026-12-01T09:00:00Z', { campaign: c });
  await message('ann', 'in', '2026-12-02T09:00:00Z', { campaign: c, text: 'sounds good, tell me more' });
  const rows = await list();
  assert.deepEqual(rows, [{
    id: 'ann', name: 'Name of ann', network: 'linkedin', channels: ['linkedin'], status: 'watching',
    last_in_ts: '2026-12-02T09:00:00Z', last_in_id: rows[0].last_in_id, campaign_id: String(c),
    text: 'sounds good, tell me more',
  }]);
  assert.deepEqual(Object.keys(rows[0]), KEYS);
  assert.match(rows[0].last_in_id, /^m-\d+$/);
});

test('needs-reply: the inbound row carries a null campaign_id when the message names none', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await message('ann', 'in', '2026-12-02T09:00:00Z');
  const rows = await list();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].campaign_id, null);
});

test('needs-reply: a waiting or an approved draft addressed to the person hides them; a draft-status draft does not (b, c)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const id of ['waits', 'approved', 'drafty', 'sentonly']) {
    await person(id);
    await message(id, 'in', '2026-12-02T09:00:00Z');
  }
  await draftTo('waits', 'waiting');
  await draftTo('approved', 'approved');
  await draftTo('drafty', 'draft');
  await draftTo('sentonly', 'sent');
  assert.deepEqual(ids(await list()).sort(), ['drafty', 'sentonly'],
    'waiting and approved are open; draft and sent are not');
});

test('needs-reply: a later outbound message removes the person, an earlier one does not (d)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('answered');
  await message('answered', 'in', '2026-12-02T09:00:00Z');
  await message('answered', 'out', '2026-12-03T09:00:00Z');
  await person('waiting');
  await message('waiting', 'out', '2026-12-01T09:00:00Z');
  await message('waiting', 'in', '2026-12-03T09:00:00Z');
  assert.deepEqual(ids(await list()), ['waiting']);
});

test('needs-reply: a person with no messages, and a message whose person is not in people, are absent (e)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('silent');
  await message('ghost', 'in', '2026-12-02T09:00:00Z');
  assert.deepEqual(await list(), []);
});

test('needs-reply: the latest message ties on ts are broken by id descending, as the admin does', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('tie');
  await sql(`insert into interactions (id, ts, network, direction, kind, person) values
    ('a-in', '2026-12-02T09:00:00Z', 'linkedin', 'in', 'dm', 'tie'),
    ('b-out', '2026-12-02T09:00:00Z', 'linkedin', 'out', 'dm', 'tie')`);
  assert.deepEqual(await list(), [], 'b-out has the greater id, so it is the latest and it is outbound');
});

test('needs-reply --campaign keeps people contacted in it by a sent draft or by an out interaction; an inbound-only person is not (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Spring');
  const other = await mkCampaign('Other');
  for (const id of ['via-draft', 'via-out', 'inbound-only', 'other-campaign']) await person(id);

  await draftTo('via-draft', 'sent', c);
  await message('via-draft', 'in', '2026-12-02T09:00:00Z');

  await message('via-out', 'out', '2026-12-01T09:00:00Z', { campaign: c });
  await message('via-out', 'in', '2026-12-02T10:00:00Z');

  await message('inbound-only', 'in', '2026-12-02T11:00:00Z', { campaign: c });

  await draftTo('other-campaign', 'sent', other);
  await message('other-campaign', 'out', '2026-12-01T09:00:00Z', { campaign: other });
  await message('other-campaign', 'in', '2026-12-02T12:00:00Z');

  assert.deepEqual(ids(await list('--campaign', String(c))), ['via-draft', 'via-out']);
  assert.deepEqual(ids(await list('--campaign', 'Spring')), ['via-draft', 'via-out'], 'a campaign name resolves too');
  assert.deepEqual(ids(await list()).sort(), ['inbound-only', 'other-campaign', 'via-draft', 'via-out'],
    'without --campaign everyone whose turn it is');
});

test('needs-reply --campaign counts a person once however many contacts match, and an open draft still hides them', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Once');
  await person('twice');
  await person('hidden');
  for (const id of ['twice', 'hidden']) {
    await draftTo(id, 'sent', c);
    await message(id, 'out', '2026-12-01T09:00:00Z', { campaign: c });
    await message(id, 'out', '2026-12-01T10:00:00Z', { campaign: c });
    await message(id, 'in', '2026-12-02T09:00:00Z');
  }
  await draftTo('hidden', 'waiting', c);
  assert.deepEqual(ids(await list('--campaign', String(c))), ['twice']);
});

test('needs-reply refusals: an unknown campaign is exit 3; a bad --limit or a valueless flag is exit 2 (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await refused(['needs-reply', '--campaign', 'No such campaign'], 3);
  await refused(['needs-reply', '--limit', '0'], 2);
  await refused(['needs-reply', '--limit', '501'], 2);
  await refused(['needs-reply', '--limit', 'ten'], 2);
  await refused(['needs-reply', '--limit'], 2);
  await refused(['needs-reply', '--campaign'], 2);
  await refused(['needs-reply', '--network'], 2);
});

test('needs-reply --network keeps one network of people (g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('li', 'linkedin');
  await person('xx', 'x');
  await message('li', 'in', '2026-12-02T09:00:00Z');
  await message('xx', 'in', '2026-12-02T09:00:00Z', { network: 'x' });
  assert.deepEqual(ids(await list('--network', 'x')), ['xx']);
  assert.deepEqual(ids(await list('--network', 'linkedin')), ['li']);
  assert.deepEqual(ids(await list('--network', 'reddit')), []);
});

test('needs-reply --network answers through contact points as soc people --network does', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('both', 'linkedin');
  await person('li', 'linkedin');
  await person('bounced', 'x');
  for (const id of ['both', 'li', 'bounced']) await message(id, 'in', '2026-12-02T09:00:00Z');
  await contactPoint('both', 'active', 'both-1@example.org');
  await contactPoint('both', 'active', 'both-2@example.org'); // two matching contact points
  await contactPoint('bounced', 'bounced', 'bounced@example.org');

  const email = await list('--network', 'email');
  assert.deepEqual(ids(email).sort(), ['both', 'bounced'], 'one row per person; a bounced contact point still matches');
  assert.equal(email.find(r => r.id === 'both').network, 'linkedin', 'the network key still prints people.network');
  assert.deepEqual(Object.keys(email[0]), KEYS);
  assert.deepEqual(ids(await list('--network', 'linkedin')).sort(), ['both', 'li'], 'people.network match kept; a person with no contact points still matches');
  assert.deepEqual(ids(await list('--network', 'x')), ['bounced']);
  assert.deepEqual(ids(await list('--network', 'reddit')), []);
});

test('needs-reply --network through a contact point combines with --campaign and --limit', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('NetCp');
  await person('a', 'linkedin');
  await person('b', 'linkedin');
  await person('c', 'linkedin');
  await message('a', 'in', '2026-12-01T09:00:00Z');
  await message('b', 'in', '2026-12-02T09:00:00Z');
  await message('c', 'in', '2026-12-03T09:00:00Z');
  for (const id of ['a', 'b', 'c']) await contactPoint(id, 'active', `${id}@example.org`);
  await sql(`insert into interactions (id, ts, network, direction, kind, person, campaign_id, text)
              values ('c-out', '2026-12-01 08:00', 'linkedin', 'out', 'dm', 'b', $1, 'hi')`, [c]);
  assert.deepEqual(ids(await list('--network', 'email', '--campaign', String(c))), ['b']);
  assert.deepEqual(ids(await list('--network', 'email', '--limit', '2')), ['a', 'b'], 'limit trims after the oldest-first order');
});

test('needs-reply is oldest waiting first and --limit trims after that order (h)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('newest');
  await person('oldest');
  await person('middle');
  await message('newest', 'in', '2026-12-05T09:00:00Z');
  await message('oldest', 'in', '2026-12-01T09:00:00Z');
  await message('middle', 'in', '2026-12-03T09:00:00Z');
  assert.deepEqual(ids(await list()), ['oldest', 'middle', 'newest']);
  assert.deepEqual(ids(await list('--limit', '2')), ['oldest', 'middle']);
});

test('needs-reply is documented in soc help and is not an add-on contract command', async () => {
  const help = await soc(['help']);
  assert.match(help.stdout, /^ {2}needs-reply \[--campaign <id\|name>\] \[--network <n>\] \[--limit <n>\]/m);
  const contract = JSON.parse((await soc(['contract'])).stdout);
  assert.equal(Object.hasOwn(contract.commands, 'needs-reply'), false);
});

test('needs-reply prints channels right after network: network UNION every contact point channel, one row per person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('multi', 'linkedin');
  await person('solo', 'x');
  await person('bounced', 'linkedin');
  for (const id of ['multi', 'solo', 'bounced']) await message(id, 'in', '2026-12-02T09:00:00Z');
  await contactPoint('multi', 'active', 'multi-1@example.org');
  await contactPoint('multi', 'active', 'multi-2@example.org'); // several contact points never multiply rows
  await contactPoint('bounced', 'bounced', 'bounced@example.org');

  const rows = await list();
  assert.equal(rows.length, 3, 'one row per person');
  const by = Object.fromEntries(rows.map(r => [r.id, r]));
  assert.deepEqual(by.multi.channels, ['email', 'linkedin'], 'linkedin person with an email contact point');
  assert.equal(by.multi.network, 'linkedin', 'network still prints people.network');
  assert.deepEqual(by.solo.channels, ['x'], 'no contact point: just the network');
  assert.deepEqual(by.bounced.channels, ['email', 'linkedin'], 'a bounced contact point is still listed');
  assert.deepEqual(Object.keys(by.multi).slice(0, 4), ['id', 'name', 'network', 'channels']);

  const viaEmail = await list('--network', 'email');
  assert.deepEqual(ids(viaEmail).sort(), ['bounced', 'multi']);
  assert.ok(viaEmail.every(r => r.channels.includes('email')), 'a row matched through a contact point says why in channels');
});
