// Pins `soc funnel [--stage <s>] [--blocker <b>] [--limit <n>]` (bin/soc.mjs#commands.funnel): the
// read-only funnel, one row per lead with its stage and its single blocker, plus counts per blocker.
//
//   - one lead per blocker value, including the precedence collisions (unresearched beats a waiting
//     draft, a null timezone beats an approved draft, an inbound latest message, a send before stage_at)
//   - counts equal the unfiltered row set and ignore every flag; zero groups are omitted
//   - unaddressed_open_drafts, out_without_draft (all time, information only) and hand_sent_since_stage
//     (a draft-less out interaction with a real stamp >= stage_at feeds waiting_on_them)
//   - --stage / --blocker / --limit and their exit-2 refusals
//   - waiting_for_recipient_hours: approved drafts all held by their campaign's hour band read in the
//     recipient's people.timezone (far-offset zones, a band built from the zone's current hour)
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

const SCRATCH_DB = `scout_soc_funnel_test_${process.pid}`;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — funnel checks skipped';

async function reset() {
  await sql('delete from contact_points');
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from leads');
  await sql('delete from people');
}

const KEYS = ['id', 'person', 'name', 'network', 'channels', 'stage', 'stage_at', 'days_in_stage', 'blocker',
  'timezone', 'researched_at', 'drafts_draft', 'drafts_waiting', 'drafts_approved', 'last_sent_at', 'out_without_draft', 'hand_sent_since_stage',
  'recipient_local_hour', 'drafts_approved_held'];

const OLD = '2026-10-01T10:00:00Z';
const STAGE_AT = '2026-11-01T10:00:00Z';

// A lead. By default a fully researched person with a timezone, so only the case under test blocks.
async function lead(personId, stage, { stageAt = STAGE_AT, researched = true, timezone = 'Europe/Berlin' } = {}) {
  await sql(`insert into people (id, name, network, first_seen, status, researched_at, timezone)
             values ($1, $2, 'linkedin', current_date, 'watching', $3, $4)`,
    [personId, `Name of ${personId}`, researched ? '2026-10-15T00:00:00Z' : null, timezone]);
  return (await sql(`insert into leads (person, stage, stage_at) values ($1, $2, $3) returning id`,
    [personId, stage, stageAt]))[0].id;
}

const draft = (personId, status, sentAt = null) => sql(
  `insert into drafts (network, kind, status, body, target_person, sent_at)
   values ('linkedin', 'dm', $1, 'body', $2, $3) returning id`, [status, personId, sentAt]);

const contact = (personId, status) => sql(
  `insert into contact_points (person, channel, address, status) values ($1, 'email', $2, $3)`,
  [personId, `${personId}@example.com`, status]);

let seq = 0;
const interaction = (personId, direction, ts, draftId = null) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, text, draft_id)
   values ($1, $2, 'linkedin', $3, 'dm', $4, 'hello', $5)`,
  [`fx-${process.pid}-${++seq}`, ts, direction, personId, draftId]);

const read = async (...args) => JSON.parse((await socOk(['funnel', ...args])).stdout);
const blockers = rows => Object.fromEntries(rows.map(r => [r.person, r.blocker]));

async function refused(args, code = 2) {
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
}

// One lead for every blocker value (and the collisions the precedence table settles).
async function seedAll() {
  await reset();
  await lead('dead1', 'dead', { researched: false });                       // dead beats everything below
  await lead('client1', 'client', { researched: false });
  await lead('defer1', 'deferred', { researched: false });
  await lead('supp1', 'connected');
  await contact('supp1', 'bounced');
  await draft('supp1', 'waiting');                                          // suppressed beats the draft
  await lead('inv1', 'invited', { researched: false });                    // invited beats not_researched
  await lead('unres1', 'connected', { researched: false });
  await draft('unres1', 'waiting');                                         // not_researched beats waiting
  await lead('notz1', 'connected', { timezone: null });
  await draft('notz1', 'approved');                                         // no_timezone beats approved
  await lead('unf1', 'talking');
  await draft('unf1', 'draft');
  await draft('unf1', 'waiting');                                           // draft_unfinished beats waiting
  await lead('wait1', 'commented');
  await draft('wait1', 'waiting');
  await draft('wait1', 'approved');                                         // waiting beats approved
  await lead('appr1', 'candidate');
  await draft('appr1', 'approved');
  await lead('reply1', 'connected');
  await interaction('reply1', 'out', '2026-11-02 10:00');
  await interaction('reply1', 'in', '2026-11-03 10:00');                    // latest is inbound
  await draft('reply1', 'sent', '2026-11-04T10:00:00Z');                    // needs_reply beats a send since stage
  await lead('sent1', 'connected');
  await draft('sent1', 'sent', STAGE_AT);                                   // sent_at = stage_at counts (inclusive)
  await lead('old1', 'connected');
  await draft('old1', 'sent', '2026-10-30T10:00:00Z');                      // sent before stage_at does not count
  await lead('none1', 'talking');                                           // nothing at all: no_text
}

const EXPECTED = {
  dead1: 'dead_end', client1: 'none', defer1: 'deferred', supp1: 'suppressed', inv1: 'waiting_on_them',
  unres1: 'not_researched', notz1: 'no_timezone', unf1: 'draft_unfinished', wait1: 'waiting_for_approval',
  appr1: 'approved_not_sent', reply1: 'needs_reply', sent1: 'waiting_on_them', old1: 'no_text', none1: 'no_text',
};

test('funnel: one lead per blocker value gets exactly that blocker, precedence collisions included', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await seedAll();
  const r = await read('--limit', '500');
  assert.deepEqual(Object.keys(r), ['counts', 'unaddressed_open_drafts', 'people']);
  assert.deepEqual(blockers(r.people), EXPECTED);
  for (const row of r.people) assert.deepEqual(Object.keys(row), KEYS);
});

test('funnel: counts equal the unfiltered row set, ignore the flags, are ordered and omit zero groups', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await seedAll();
  const all = await read('--limit', '500');
  const tally = new Map();
  for (const p of all.people) tally.set(`${p.stage}/${p.blocker}`, (tally.get(`${p.stage}/${p.blocker}`) ?? 0) + 1);
  assert.deepEqual(Object.fromEntries(all.counts.map(c => [`${c.stage}/${c.blocker}`, c.people])), Object.fromEntries(tally));
  assert.equal(all.counts.reduce((n, c) => n + c.people, 0), all.people.length);
  for (const c of all.counts) assert.deepEqual(Object.keys(c), ['stage', 'blocker', 'people']);
  assert.ok(all.counts.every(c => c.people > 0), 'zero groups are omitted');
  // stage order (candidate before dead), then blocker order within a stage: the precedence table's order,
  // waiting_on_them being one value placed where the table first yields it (step 3, before not_researched).
  const order = ['candidate', 'commented', 'invited', 'connected', 'talking', 'client', 'dead', 'deferred'];
  const idx = all.counts.map(c => order.indexOf(c.stage));
  assert.deepEqual(idx, [...idx].sort((a, b) => a - b));
  const connected = all.counts.filter(c => c.stage === 'connected').map(c => c.blocker);
  assert.deepEqual(connected, ['suppressed', 'waiting_on_them', 'not_researched', 'no_timezone', 'needs_reply', 'no_text']);
  // flags change the people, never the counts
  const filtered = await read('--stage', 'connected', '--blocker', 'no_text', '--limit', '1');
  assert.deepEqual(filtered.counts, all.counts);
  assert.deepEqual(filtered.people.map(p => p.person), ['old1']);
});

test('funnel: people are ordered stage_at asc, id asc, and --limit trims only the people', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('b', 'candidate', { stageAt: STAGE_AT });
  await lead('a', 'candidate', { stageAt: STAGE_AT });
  await lead('c', 'candidate', { stageAt: OLD });
  const r = await read('--limit', '2');
  assert.deepEqual(r.people.map(p => p.person), ['c', 'b']); // b has the lower lead id than a
  assert.deepEqual(r.counts, [{ stage: 'candidate', blocker: 'no_text', people: 3 }]);
});

test('funnel: --stage and --blocker filter the people and AND together', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await seedAll();
  assert.deepEqual((await read('--stage', 'connected')).people.map(p => p.person).sort(),
    ['notz1', 'old1', 'reply1', 'sent1', 'supp1', 'unres1']);
  assert.deepEqual((await read('--blocker', 'waiting_on_them')).people.map(p => p.person).sort(), ['inv1', 'sent1']);
  assert.deepEqual((await read('--stage', 'invited', '--blocker', 'waiting_on_them')).people.map(p => p.person), ['inv1']);
  assert.deepEqual((await read('--stage', 'invited', '--blocker', 'no_text')).people, []);
});

test('funnel: row facts — timezone, researched_at, drafts by status, last_sent_at, days_in_stage, channels', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const id = await lead('ann', 'connected', { stageAt: new Date(Date.now() - (3 * 86400 + 3600) * 1000).toISOString() });
  await draft('ann', 'draft');
  await draft('ann', 'waiting');
  await draft('ann', 'waiting');
  await draft('ann', 'sent', '2026-10-20T10:00:00Z');
  await contact('ann', 'active');
  const [row] = (await read()).people;
  assert.equal(row.id, String(id));
  assert.equal(typeof row.id, 'string');
  assert.equal(row.name, 'Name of ann');
  assert.equal(row.network, 'linkedin');
  assert.deepEqual(row.channels, ['email', 'linkedin']);
  assert.equal(row.days_in_stage, 3);
  assert.equal(row.timezone, 'Europe/Berlin');
  assert.equal(new Date(row.researched_at).toISOString(), '2026-10-15T00:00:00.000Z');
  assert.deepEqual([row.drafts_draft, row.drafts_waiting, row.drafts_approved], [1, 2, 0]);
  assert.equal(new Date(row.last_sent_at).toISOString(), '2026-10-20T10:00:00.000Z');
  assert.equal(row.blocker, 'draft_unfinished');
});

test('funnel: unaddressed_open_drafts counts waiting/approved drafts with no target_person and never blocks a lead', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected');
  await draft(null, 'waiting');
  await draft(null, 'approved');
  await draft(null, 'draft');
  await draft(null, 'sent', '2026-10-20T10:00:00Z');
  await draft('ann', 'waiting');
  const r = await read();
  assert.equal(r.unaddressed_open_drafts, 2);
  assert.deepEqual(r.people.map(p => [p.person, p.blocker]), [['ann', 'waiting_for_approval']]);
  assert.deepEqual(r.counts, [{ stage: 'connected', blocker: 'waiting_for_approval', people: 1 }]);
});

test('funnel: out_without_draft counts all-time out interactions with no draft_id; a draft-linked one is not counted', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('hand', 'connected');
  await lead('drafted', 'connected');
  await interaction('hand', 'out', '2026-10-02 10:00');   // before stage_at: still counted all-time
  await interaction('hand', 'out', '2026-11-03 10:00');
  await interaction('hand', 'in', '2026-11-01 10:00');
  const [d] = await draft('drafted', 'sent', '2026-10-20T10:00:00Z');
  await interaction('drafted', 'out', '2026-11-02 10:00', d.id);
  const by = Object.fromEntries((await read()).people.map(p => [p.person, p]));
  assert.equal(by.hand.out_without_draft, 2);
  assert.equal(by.hand.hand_sent_since_stage, 1, 'only the stamp at or after stage_at counts since the stage');
  assert.equal(by.drafted.out_without_draft, 0);
  assert.equal(by.drafted.hand_sent_since_stage, 0);
  assert.equal(by.drafted.blocker, 'no_text', 'an out interaction that carries a draft_id is the draft path, not a hand-sent one');
});

test('funnel: a hand-sent out interaction (no draft) at or after stage_at makes a connected lead waiting_on_them', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('after', 'connected');
  await lead('equal', 'connected');
  await interaction('after', 'out', '2026-11-02 09:30');
  await interaction('equal', 'out', '2026-11-01 10:00');   // minute equal to stage_at: inclusive
  const r = await read();
  assert.deepEqual(blockers(r.people), { after: 'waiting_on_them', equal: 'waiting_on_them' });
  assert.deepEqual(r.counts, [{ stage: 'connected', blocker: 'waiting_on_them', people: 2 }]);
});

test('funnel: a hand-sent out interaction before stage_at stays no_text', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('before', 'connected');
  await interaction('before', 'out', '2026-11-01 09:59');
  const [row] = (await read()).people;
  assert.equal(row.blocker, 'no_text');
  assert.equal(row.hand_sent_since_stage, 0);
  assert.equal(row.out_without_draft, 1);
});

test('funnel: an approximate ~ stamp is never counted as a hand-sent message', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('approx', 'connected');
  await interaction('approx', 'out', '~2026-11-03');
  await interaction('approx', 'out', '~2026-11');
  const [row] = (await read()).people;
  assert.equal(row.blocker, 'no_text');
  assert.equal(row.hand_sent_since_stage, 0);
  assert.equal(row.out_without_draft, 2);
});

test('funnel: a T-separated ISO stamp counts as a hand-sent message', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('iso', 'connected');
  await interaction('iso', 'out', '2026-11-03T10:00:00Z');
  const [row] = (await read()).people;
  assert.equal(row.blocker, 'waiting_on_them');
  assert.equal(row.hand_sent_since_stage, 1);
});

test('funnel: a hand-sent message does not beat a latest-inbound interaction (needs_reply) or suppression', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('reply', 'connected');
  await interaction('reply', 'out', '2026-11-02 10:00');
  await interaction('reply', 'in', '2026-11-03 10:00');
  await lead('supp', 'connected');
  await contact('supp', 'opted_out');
  await interaction('supp', 'out', '2026-11-02 10:00');
  const r = await read();
  assert.deepEqual(blockers(r.people), { reply: 'needs_reply', supp: 'suppressed' });
  assert.equal(r.people.find(p => p.person === 'reply').hand_sent_since_stage, 1);
});

test('funnel: the latest interaction is compared as text with collate "C" (an approximate ~ stamp sorts last)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected');
  await interaction('ann', 'in', '2026-11-02 10:00');
  await interaction('ann', 'out', '~2026-11-03');
  assert.equal((await read()).people[0].blocker, 'no_text');
});

test('funnel: refusals are exit 2 on one stderr line, and nothing is written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await seedAll();
  const snapshot = async () => JSON.stringify([
    await sql('select * from leads order by id'), await sql('select * from drafts order by id'),
    await sql('select * from people order by id'), await sql('select * from interactions order by id'),
    await sql('select * from contact_points order by id')]);
  const before = await snapshot();
  for (const a of [['--limit', '0'], ['--limit', '501'], ['--limit', 'x'], ['--limit'], ['--stage', 'nonsense'], ['--stage'],
    ['--blocker', 'nonsense'], ['--blocker']]) await refused(['funnel', ...a]);
  await read();
  await read('--stage', 'connected', '--blocker', 'needs_reply', '--limit', '500');
  assert.equal(await snapshot(), before, 'funnel must not write');
});

test('funnel: --stage accepts every database stage and the refusal lists them', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const s of ['candidate', 'commented', 'invited', 'connected', 'talking', 'client', 'dead', 'deferred']) await read('--stage', s);
  const bad = await soc(['funnel', '--stage', 'nonsense']);
  assert.match(bad.stderr, /expected candidate, commented, invited, connected, talking, client, dead, deferred/);
  const badB = await soc(['funnel', '--blocker', 'nonsense']);
  assert.match(badB.stderr, /expected dead_end, none, deferred, suppressed, waiting_on_them, not_researched, no_timezone, draft_unfinished, waiting_for_approval, waiting_for_recipient_hours, approved_not_sent, needs_reply, no_text/);
});

// --- waiting_for_recipient_hours -----------------------------------------------------------------
// The recipient's hours are the draft's CAMPAIGN band [send_from_hour, send_until_hour) read in
// people.timezone. The band is built from the zone's CURRENT hour read from the database, so it is
// open or shut now whatever the wall clock is. Zones are whole-hour offsets far from UTC.
const FAR_EAST = 'Etc/GMT-14';
const FAR_WEST = 'Etc/GMT+12';

// Never build a band within the last seconds of an hour: the hour could roll between the fixture
// and the read.
async function settleAwayFromHourBoundary() {
  const [{ s }] = await sql('select extract(second from now())::int + 60 * extract(minute from now())::int as s');
  if (s >= 3590) await new Promise(r => setTimeout(r, (3600 - s + 2) * 1000));
}
const localHour = async zone => (await sql('select extract(hour from now() at time zone $1)::int as h', [zone]))[0].h;

// A campaign whose band is open ([h, h+1)) or shut ([h+1,24) if h < 12 else [0,h)) at hour h.
async function bandCampaign(name, h, open) {
  const [from, until] = open ? [h, h + 1] : (h < 12 ? [h + 1, 24] : [0, h]);
  return (await sql('insert into campaigns (name, send_from_hour, send_until_hour) values ($1, $2, $3) returning id',
    [name, from, until]))[0].id;
}
const draftIn = (personId, status, campaignId) => sql(
  `insert into drafts (network, kind, status, body, target_person, campaign_id)
   values ('linkedin', 'dm', $1, 'body', $2, $3) returning id`, [status, personId, campaignId]);
const rowOf = async personId => (await read()).people.find(p => p.person === personId);

test('funnel: an approved draft held by its campaign hours in the recipient zone is waiting_for_recipient_hours', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const h = await localHour(FAR_EAST);
  const shut = await bandCampaign('shut', h, false);
  await lead('night', 'connected', { timezone: FAR_EAST });
  await draftIn('night', 'approved', shut);
  const r = await read();
  const row = r.people.find(p => p.person === 'night');
  assert.equal(row.blocker, 'waiting_for_recipient_hours');
  assert.equal(row.recipient_local_hour, h);
  assert.equal(row.drafts_approved, 1);
  assert.equal(row.drafts_approved_held, 1);
  assert.deepEqual(r.counts, [{ stage: 'connected', blocker: 'waiting_for_recipient_hours', people: 1 }]);
  assert.deepEqual((await read('--blocker', 'waiting_for_recipient_hours')).people.map(p => p.person), ['night']);
});

test('funnel: an approved draft whose campaign band is open in the recipient zone stays approved_not_sent', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const h = await localHour(FAR_WEST);
  const open = await bandCampaign('open', h, true);
  await lead('day', 'connected', { timezone: FAR_WEST });
  await draftIn('day', 'approved', open);
  const row = await rowOf('day');
  assert.equal(row.blocker, 'approved_not_sent');
  assert.equal(row.drafts_approved_held, 0);
  assert.equal(row.recipient_local_hour, h);
});

test('funnel: one open approved draft keeps the person approved_not_sent even when another is held', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const h = await localHour(FAR_EAST);
  const shut = await bandCampaign('shut', h, false);
  const open = await bandCampaign('open', h, true);
  await lead('mixed', 'connected', { timezone: FAR_EAST });
  await draftIn('mixed', 'approved', shut);
  await draftIn('mixed', 'approved', open);
  const row = await rowOf('mixed');
  assert.equal(row.blocker, 'approved_not_sent');
  assert.equal(row.drafts_approved, 2);
  assert.equal(row.drafts_approved_held, 1);
});

test('funnel: an approved draft with no campaign, or a campaign without both hours, is never held', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const noHours = (await sql("insert into campaigns (name, send_from_hour) values ('half', 3) returning id"))[0].id;
  await lead('nocamp', 'connected', { timezone: FAR_EAST });
  await draft('nocamp', 'approved');
  await lead('half', 'connected', { timezone: FAR_EAST });
  await draftIn('half', 'approved', noHours);
  const by = Object.fromEntries((await read()).people.map(p => [p.person, p]));
  assert.equal(by.nocamp.blocker, 'approved_not_sent');
  assert.equal(by.nocamp.drafts_approved_held, 0);
  assert.equal(by.half.blocker, 'approved_not_sent');
  assert.equal(by.half.drafts_approved_held, 0);
});

test('funnel: an unknown timezone name does not fail the read, gives a null hour and approved_not_sent', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const any = await bandCampaign('any', 5, false);
  await lead('bogus', 'connected', { timezone: 'Not/AZone' });
  await draftIn('bogus', 'approved', any);
  await lead('fine', 'connected', { timezone: FAR_EAST });
  await draftIn('fine', 'approved', any);
  const by = Object.fromEntries((await read()).people.map(p => [p.person, p]));
  assert.equal(by.bogus.blocker, 'approved_not_sent');
  assert.equal(by.bogus.recipient_local_hour, null);
  assert.equal(by.bogus.drafts_approved_held, 0);
  assert.equal(typeof by.fine.recipient_local_hour, 'number');
});

test('funnel: a null timezone is still no_timezone, ahead of waiting_for_recipient_hours', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const shut = await bandCampaign('shut', await localHour(FAR_EAST), false);
  await lead('notz', 'connected', { timezone: null });
  await draftIn('notz', 'approved', shut);
  const row = await rowOf('notz');
  assert.equal(row.blocker, 'no_timezone');
  assert.equal(row.recipient_local_hour, null);
  assert.equal(row.drafts_approved_held, 0);
});

test('funnel: a waiting draft still beats waiting_for_recipient_hours, and the read writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await settleAwayFromHourBoundary();
  const shut = await bandCampaign('shut', await localHour(FAR_EAST), false);
  await lead('w', 'connected', { timezone: FAR_EAST });
  await draftIn('w', 'approved', shut);
  await draftIn('w', 'waiting', shut);
  await lead('night', 'connected', { timezone: FAR_EAST });
  await draftIn('night', 'approved', shut);
  const tables = ['people', 'leads', 'drafts', 'campaigns', 'interactions', 'contact_points', 'ledger'];
  const counts = async () => JSON.stringify(await Promise.all(tables.map(async n => (await sql(`select count(*)::int as n from ${n}`))[0].n)));
  const before = await counts();
  const by = Object.fromEntries((await read()).people.map(p => [p.person, p.blocker]));
  assert.deepEqual(by, { w: 'waiting_for_approval', night: 'waiting_for_recipient_hours' });
  assert.equal(await counts(), before, 'funnel must not write');
});
