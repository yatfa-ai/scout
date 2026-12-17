// Pins `soc waiting-on-them [--campaign <id|name>] [--network <n>] [--quiet-days <n>] [--limit <n>]`
// (bin/soc.mjs#commands['waiting-on-them']): the read-only list of people WE wrote to who went quiet,
// aged by the DATABASE-clocked `drafts.sent_at` and never by the free-text `interactions.ts`.
//
//   (a) the latest message outbound and no open draft: listed.
//   (b) a waiting or approved draft hides the person, a draft-status one does not.
//   (c) a later inbound message removes the person.
//   (d) a bounced or opted_out contact point hides the person, an active one does not.
//   (e) --quiet-days: sent 2 days ago excluded at 7, sent 10 days ago included; a person with no
//       sent draft (null age) is excluded with the flag and listed last without it.
//   (f) --campaign via a sent draft and via an out interaction, unknown campaign exit 3, --network,
//       a bad --limit / --quiet-days exit 2 (before any query).
//   (g) row keys pinned in order, days_quiet an int, longest quiet first, --limit trims after it.
//   (h) it writes nothing.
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

const SCRATCH_DB = `scout_soc_waiting_on_them_test_${process.pid}`;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — waiting-on-them checks skipped';

const KEYS = ['id', 'name', 'network', 'channels', 'status', 'last_out_ts', 'last_out_id', 'campaign_id', 'last_sent_at', 'days_quiet'];

const person = (id, network = 'linkedin') => sql(
  `insert into people (id, name, network, first_seen, status) values ($1, $2, $3, current_date, 'watching')`,
  [id, `Name of ${id}`, network]);

let seq = 0;
const message = (personId, direction, ts, { campaign = null, text = null, network = 'linkedin' } = {}) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, campaign_id, text)
   values ($1, $2, $3, $4, 'dm', $5, $6, $7)`,
  [`m-${++seq}`, ts, network, direction, personId, campaign, text ?? `${direction} ${ts}`]);

// A draft addressed to the person; a `sent` one carries `sentDaysAgo` on the DATABASE clock.
const draftTo = async (personId, status, campaign = null, sentDaysAgo = null) => (await sql(
  `insert into drafts (network, kind, status, body, target_person, campaign_id, sent_at)
   values ('linkedin', 'dm', $1, 'body', $2, $3,
           case when $4::int is null then null else now() - $4::int * interval '1 day' end)
   returning id`, [status, personId, campaign, sentDaysAgo]))[0].id;

const contactPoint = (personId, status, address) => sql(
  `insert into contact_points (person, channel, address, status) values ($1, 'email', $2, $3)`,
  [personId, address, status]);

const mkCampaign = async name => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, 'waiting-on-them', 'active') returning id`, [name]))[0].id;

// A person we wrote to: an out interaction and a sent draft `daysAgo` days old.
async function wroteTo(id, daysAgo, { ts = '2026-12-01T09:00:00Z', campaign = null, network = 'linkedin' } = {}) {
  await person(id, network);
  await message(id, 'out', ts, { campaign, network });
  if (daysAgo !== null) await draftTo(id, 'sent', campaign, daysAgo);
}

const list = async (...args) => JSON.parse((await socOk(['waiting-on-them', ...args])).stdout);
const ids = rows => rows.map(r => r.id);

async function refused(args, code) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

test('waiting-on-them lists a person whose latest message is outbound and who has no open draft, with the pinned keys (a, g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Keys');
  await wroteTo('ann', 10, { campaign: c });
  const rows = await list();
  assert.equal(rows.length, 1);
  assert.deepEqual(Object.keys(rows[0]), KEYS);
  const [db] = await sql(`select max(sent_at) as s from drafts where target_person = 'ann'`);
  assert.deepEqual(rows[0], {
    id: 'ann', name: 'Name of ann', network: 'linkedin', channels: ['linkedin'], status: 'watching',
    last_out_ts: '2026-12-01T09:00:00Z', last_out_id: rows[0].last_out_id, campaign_id: String(c),
    last_sent_at: db.s.toISOString(), days_quiet: 10,
  });
  assert.match(rows[0].last_out_id, /^m-\d+$/);
  assert.ok(Number.isInteger(rows[0].days_quiet), 'days_quiet is an int');
});

test('waiting-on-them: campaign_id is null when the last out message names none', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('ann', 3);
  const rows = await list();
  assert.equal(rows[0].campaign_id, null);
});

test('waiting-on-them: a waiting or approved draft hides the person; a draft-status draft does not (b)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const id of ['waits', 'approved', 'drafty']) await wroteTo(id, 10);
  await draftTo('waits', 'waiting');
  await draftTo('approved', 'approved');
  await draftTo('drafty', 'draft');
  assert.deepEqual(ids(await list()), ['drafty'], 'waiting and approved are open; a draft-status row is not');
});

test('waiting-on-them: a later inbound message removes the person, an earlier one does not (c)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('replied', 10, { ts: '2026-12-01T09:00:00Z' });
  await message('replied', 'in', '2026-12-03T09:00:00Z');
  await wroteTo('quiet', 10, { ts: '2026-12-03T09:00:00Z' });
  await message('quiet', 'in', '2026-12-01T09:00:00Z');
  assert.deepEqual(ids(await list()), ['quiet']);
});

test('waiting-on-them: a person with no messages, and a message whose person is not in people, are absent', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('silent');
  await message('ghost', 'out', '2026-12-02T09:00:00Z');
  assert.deepEqual(await list(), []);
});

test('waiting-on-them: a bounced or opted_out contact point hides the person, an active one does not (d)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const id of ['bounced', 'optout', 'active', 'mixed']) await wroteTo(id, 10);
  await contactPoint('bounced', 'bounced', 'b@example.test');
  await contactPoint('optout', 'opted_out', 'o@example.test');
  await contactPoint('active', 'active', 'a@example.test');
  await contactPoint('mixed', 'active', 'm1@example.test');
  await contactPoint('mixed', 'opted_out', 'm2@example.test');
  assert.deepEqual(ids(await list()), ['active'], 'one bad contact point is enough to hide a person');
});

test('waiting-on-them --quiet-days keeps people quiet for at least n days on the sent_at clock; a null age is excluded with it and last without it (e)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('recent', 2);
  await wroteTo('old', 10);
  await wroteTo('imported', null); // an out message with no sent draft: unknown age
  assert.deepEqual(ids(await list('--quiet-days', '7')), ['old']);
  assert.deepEqual(ids(await list('--quiet-days', '1')), ['old', 'recent']);
  assert.deepEqual(ids(await list()), ['old', 'recent', 'imported'], 'without the flag the null-age person is last');
  const imported = (await list()).find(r => r.id === 'imported');
  assert.equal(imported.last_sent_at, null);
  assert.equal(imported.days_quiet, null);
});

test('waiting-on-them --quiet-days includes a person sent exactly n days ago, and ages from sent_at, never from ts (e)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  // The out message is stamped long ago, the draft was sent 2 days ago: the age is 2, not hundreds.
  await wroteTo('fresh', 2, { ts: '2020-01-01T00:00:00Z' });
  // The out message is stamped yesterday, the draft was sent 30 days ago.
  await wroteTo('stale', 30, { ts: '2026-12-13T00:00:00Z' });
  assert.deepEqual(ids(await list('--quiet-days', '7')), ['stale']);
  const rows = await list();
  assert.equal(rows.find(r => r.id === 'fresh').days_quiet, 2);
  assert.equal(rows.find(r => r.id === 'stale').days_quiet, 30);
  await sql(`update drafts set sent_at = now() - interval '7 days' where target_person = 'fresh'`);
  assert.deepEqual(ids(await list('--quiet-days', '7')), ['stale', 'fresh'], 'the bound is inclusive');
});

test('waiting-on-them: last_sent_at is the newest sent draft of any campaign; a non-sent draft does not age the person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c1 = await mkCampaign('One');
  const c2 = await mkCampaign('Two');
  await wroteTo('multi', 20, { campaign: c1 });
  await draftTo('multi', 'sent', c2, 5);
  await draftTo('multi', 'draft', null, 1); // not sent, not open
  const rows = await list();
  assert.equal(rows.length, 1);
  assert.equal(rows[0].days_quiet, 5, 'the newest sent draft of any campaign ages the person');
  await sql(`update drafts set sent_at = now() - interval '1 day' where target_person = 'multi' and status = 'draft'`);
  assert.equal((await list())[0].days_quiet, 5, 'a draft-status row never counts toward last_sent_at');
});

test('waiting-on-them --campaign keeps people contacted in it by a sent draft or by an out interaction (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('Spring');
  const other = await mkCampaign('Other');
  for (const id of ['via-draft', 'via-out', 'other-campaign']) await person(id);

  await draftTo('via-draft', 'sent', c, 4);
  await message('via-draft', 'out', '2026-12-01T09:00:00Z');

  await message('via-out', 'out', '2026-12-01T09:00:00Z', { campaign: c });

  await draftTo('other-campaign', 'sent', other, 4);
  await message('other-campaign', 'out', '2026-12-01T09:00:00Z', { campaign: other });

  assert.deepEqual(ids(await list('--campaign', String(c))).sort(), ['via-draft', 'via-out']);
  assert.deepEqual(ids(await list('--campaign', 'Spring')).sort(), ['via-draft', 'via-out'], 'a campaign name resolves too');
  assert.deepEqual(ids(await list()).sort(), ['other-campaign', 'via-draft', 'via-out']);
});

test('waiting-on-them --network keeps one network of people (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('li', 5, { network: 'linkedin' });
  await wroteTo('xx', 5, { network: 'x' });
  assert.deepEqual(ids(await list('--network', 'x')), ['xx']);
  assert.deepEqual(ids(await list('--network', 'linkedin')), ['li']);
  assert.deepEqual(ids(await list('--network', 'reddit')), []);
});

test('waiting-on-them --network answers through contact points as soc people --network does', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('both', 5, { network: 'linkedin' });
  await wroteTo('li', 5, { network: 'linkedin' });
  await wroteTo('bounced', 5, { network: 'x' });
  await contactPoint('both', 'active', 'both-1@example.org');
  await contactPoint('both', 'active', 'both-2@example.org'); // two matching contact points
  await contactPoint('bounced', 'bounced', 'bounced@example.org');

  const email = await list('--network', 'email');
  assert.equal(email.filter(r => r.id === 'both').length, 1, 'two matching contact points are one row');
  assert.equal(email.find(r => r.id === 'both').network, 'linkedin', 'the network key still prints people.network');
  assert.deepEqual(Object.keys(email.find(r => r.id === 'both')), KEYS);
  assert.ok(!ids(email).includes('bounced'), 'a bounced contact point matches the filter but still excludes the person');
  assert.ok(!ids(email).includes('li'), 'no email contact point, not filed on email');
  assert.deepEqual(ids(await list('--network', 'linkedin')).sort(), ['both', 'li'], 'people.network match kept; a person with no contact points still matches');
  assert.deepEqual(ids(await list('--network', 'x')), [], 'bounced person is excluded whatever the network');
  assert.deepEqual(ids(await list('--network', 'reddit')), []);
});

test('waiting-on-them --network through a contact point combines with --campaign, --quiet-days and --limit', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const c = await mkCampaign('NetCp');
  await wroteTo('old', 30, { campaign: c });
  await wroteTo('mid', 10, { campaign: c });
  await wroteTo('new', 1, { campaign: c });
  await wroteTo('elsewhere', 40);
  for (const id of ['old', 'mid', 'new', 'elsewhere']) await contactPoint(id, 'active', `${id}@example.org`);
  assert.deepEqual(ids(await list('--network', 'email')), ['elsewhere', 'old', 'mid', 'new']);
  assert.deepEqual(ids(await list('--network', 'email', '--campaign', String(c))), ['old', 'mid', 'new']);
  assert.deepEqual(ids(await list('--network', 'email', '--campaign', String(c), '--quiet-days', '5')), ['old', 'mid']);
  assert.deepEqual(ids(await list('--network', 'email', '--campaign', String(c), '--limit', '1')), ['old']);
});

test('waiting-on-them refusals: an unknown campaign is exit 3; a bad --limit or --quiet-days or a valueless flag is exit 2 (f)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await refused(['waiting-on-them', '--campaign', 'No such campaign'], 3);
  for (const v of ['0', '501', 'ten', '7abc']) await refused(['waiting-on-them', '--limit', v], 2);
  for (const v of ['0', '3651', '7abc', '-1', '1.5', '']) await refused(['waiting-on-them', '--quiet-days', v], 2);
  await refused(['waiting-on-them', '--limit'], 2);
  await refused(['waiting-on-them', '--quiet-days'], 2);
  await refused(['waiting-on-them', '--campaign'], 2);
  await refused(['waiting-on-them', '--network'], 2);
  // Both bounds are accepted.
  await wroteTo('edge', 4000);
  assert.deepEqual(ids(await list('--quiet-days', '3650')), ['edge']);
  assert.deepEqual(await list('--quiet-days', '1', '--limit', '500'), (await list('--quiet-days', '1')));
});

test('waiting-on-them is longest quiet first and --limit trims after that order (g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('newest', 3);
  await wroteTo('oldest', 30);
  await wroteTo('middle', 12);
  await wroteTo('undated', null);
  assert.deepEqual(ids(await list()), ['oldest', 'middle', 'newest', 'undated']);
  assert.deepEqual(ids(await list('--limit', '2')), ['oldest', 'middle']);
  assert.deepEqual(ids(await list('--limit', '4')), ['oldest', 'middle', 'newest', 'undated']);
});

test('waiting-on-them: ties on last_sent_at are broken by last_out_ts then last_out_id (g)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('p1', null, { ts: '2026-12-02T09:00:00Z' });
  await wroteTo('p2', null, { ts: '2026-12-01T09:00:00Z' });
  await wroteTo('p3', null, { ts: '2026-12-01T09:00:00Z' });
  assert.deepEqual(ids(await list()), ['p2', 'p3', 'p1']);
});

test('waiting-on-them writes nothing (h)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('ann', 10);
  await contactPoint('ann', 'active', 'ann@example.test');
  const snapshot = async () => JSON.stringify(await Promise.all(
    ['people', 'drafts', 'interactions', 'contact_points', 'campaigns', 'ledger'].map(
      tbl => sql(`select * from ${tbl} order by 1`))));
  const before = await snapshot();
  await list();
  await list('--quiet-days', '3', '--limit', '5');
  assert.equal(await snapshot(), before);
});

test('waiting-on-them is documented in soc help and is not an add-on contract command', async () => {
  const help = await soc(['help']);
  assert.match(help.stdout, /^ {2}waiting-on-them \[--campaign <id\|name>\] \[--network <n>\] \[--quiet-days <n>\] \[--limit <n>\]/m);
  const contract = JSON.parse((await soc(['contract'])).stdout);
  assert.equal(Object.hasOwn(contract.commands, 'waiting-on-them'), false);
});

test('waiting-on-them prints channels right after network: network UNION every contact point channel, one row per person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('multi', 5, { network: 'linkedin' });
  await wroteTo('solo', 5, { network: 'x' });
  await wroteTo('bounced', 5, { network: 'linkedin' });
  await contactPoint('multi', 'active', 'multi-1@example.org');
  await contactPoint('multi', 'active', 'multi-2@example.org'); // several contact points never multiply rows
  await contactPoint('bounced', 'bounced', 'bounced@example.org');

  const rows = await list();
  const by = Object.fromEntries(rows.map(r => [r.id, r]));
  assert.deepEqual(ids(rows).sort(), ['multi', 'solo'], 'a bounced contact point still excludes the person, exactly as before');
  assert.equal(rows.length, 2, 'one row per person');
  assert.deepEqual(by.multi.channels, ['email', 'linkedin'], 'linkedin person with an email contact point');
  assert.equal(by.multi.network, 'linkedin', 'network still prints people.network');
  assert.deepEqual(by.solo.channels, ['x'], 'no contact point: just the network');
  assert.deepEqual(Object.keys(by.multi).slice(0, 4), ['id', 'name', 'network', 'channels']);
});

test('waiting-on-them channels lists every contact point channel of an active person, sorted', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await wroteTo('ok', 5, { network: 'linkedin' });
  await contactPoint('ok', 'active', 'ok@example.org');
  await sql(`insert into contact_points (person, channel, address, status) values ('ok', 'x', 'ok-x', 'active')`);
  const rows = await list();
  assert.deepEqual(rows.map(r => r.channels), [['email', 'linkedin', 'x']]);
});
