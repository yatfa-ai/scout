// Pins `soc dossier <person-id> [--posts <n>]` (bin/soc.mjs): the read-only, one-object readout of
// everything stored about a person -- the people row, their posts (count, newest-first recent list)
// and our interactions, with the touches we left under each recent post (interactions.post_url equal
// to posts.url, exact string equality).
//
// Two groups, the convention of test/soc-post.test.mjs:
//   1. no database. Help, usage refusals and absence from `soc contract` are pinned with a dummy
//      DATABASE_URL, so every refusal must fire before any query.
//   2. a real Postgres (a scratch database created from schema.sql and dropped again). DSN search
//      order: TEST_DATABASE_URL, then the usual local ones; with none live these skip honestly.
//
// Mutation checks (recorded on the ticket): dropping the post_url join fails the touches test;
// max(published_at) replaced by the first row's value fails the last_published_at assertions; dropping
// `nulls last` fails the undated-last test.
//
// Drafts leg (scout-300): `drafts` (the key before the trailing `lead`, scout-308) is every unsent draft (draft/waiting/approved) addressed to the
// person. Mutants run and recorded on the ticket: dropping the status filter (sent/skipped leak in), dropping
// the target_person predicate (another person's draft leaks), restricting status to ('waiting','approved')
// (the status-draft row disappears) -- each fails the drafts tests below.
//
// Contacts leg (scout-376): `contacts` sits between `drafts` and the trailing `lead`; it is the person's
// contact_points rows (channel then id), every status shown, `[]` when none.
//
// Lead leg (scout-308): `lead` is the LAST key -- the person's leads row with days_in_stage on the database
// clock, or null. Stage dates are set by INSERT, because the leads trigger resets stage_at on any UPDATE.
//
// Run: npm test   (or: node --test test/soc-dossier.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const socPath = path.join(testDir, '..', 'bin', 'soc.mjs');

// --- no database -------------------------------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) => spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

test('help carries a dossier line naming --posts, and dossier is not in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('dossier '));
  assert.ok(line, 'help should carry a dossier line');
  assert.ok(line.includes('<person-id>') && line.includes('--posts'));
  const contract = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.ok(!('dossier' in contract.commands), 'dossier is not part of the add-on contract');
});

const REFUSALS = [
  ['no person id', [], /person-id/],
  ['only --posts', ['--posts', '5'], /person-id/],
  ['a second positional', ['ann', 'bob'], /one person id/],
  ['a --posts of 0', ['ann', '--posts', '0'], /--posts/],
  ['a --posts above 100', ['ann', '--posts', '101'], /--posts/],
  ['a negative --posts', ['ann', '--posts', '-1'], /--posts/],
  ['a text --posts', ['ann', '--posts', 'ten'], /--posts/],
  ['a trailing --posts with no value', ['ann', '--posts'], /--posts/],
];
for (const [what, args, token] of REFUSALS) {
  test(`soc dossier with ${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy('dossier', ...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good dossier call gets past validation (it only fails at the dummy database, exit 1)', () => {
  assert.equal(socDummy('dossier', 'ann', '--posts', '100').status, 1);
  assert.equal(socDummy('dossier', '--posts', '1', 'ann').status, 1);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_dossier_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres',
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
    try { const c = await connectOnce(dsn); await c.end(); return dsn; } catch { /* next */ }
  }
  return null;
}
const dsnFor = db => { const u = new URL(adminUrl); u.pathname = `/${db}`; return u.toString(); };

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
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
  try { await c.connect(); return (await c.query(text, params)).rows; } finally { await c.end(); }
};
const dossier = async (...args) => {
  const r = await soc(['dossier', ...args]);
  assert.equal(r.code, 0, r.output);
  return JSON.parse(r.stdout);
};
const addPost = (person, url, kind, published) =>
  soc(['post', '--person', person, '--url', url, '--kind', kind, ...(published ? ['--published-at', published] : [])]).then(r => assert.equal(r.code, 0, r.output));
const addInteraction = (id, person, direction, ts, postUrl, kind = 'comment', draftId = null) =>
  sql(`insert into interactions (id, ts, network, direction, kind, person, post_url, draft_id) values ($1,$2,'linkedin',$3,$4,$5,$6,$7)`,
    [id, ts, direction, kind, person, postUrl, draftId]);

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  dbUrl = dsnFor(SCRATCH_DB);
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
  for (const id of ['empty', 'ann', 'bob']) {
    const r = await soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin']);
    assert.equal(r.code, 0, r.output);
  }
});
after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };

test('a person with no posts and no interactions: count 0, nulls, empty recent, zero counts', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const d = await dossier('empty');
  assert.equal(d.person.id, 'empty');
  assert.equal(d.person.name, 'EMPTY');
  for (const k of ['profile', 'headline', 'followers', 'segment', 'relevance', 'location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at', 'addon']) {
    assert.equal(d.person[k], null, `${k} stays null`);
  }
  assert.deepEqual(d.person.attributes, {});
  assert.deepEqual(d.posts, { count: 0, last_published_at: null, last_collected_at: null, recent: [] });
  assert.deepEqual(d.interactions, { out_count: 0, in_count: 0, last_out_ts: null });
});

test('the person object carries every people column the dossier names', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['person', '--id', 'full', '--name', 'Full', '--network', 'x', '--attr', 'tier=a', '--location', 'Berlin', '--timezone', 'Europe/Berlin', '--role', 'CTO', '--company', 'Acme', '--job-hunting', 'false', '--researched-at', '2026-12-01T09:30:00Z']);
  assert.equal(r.code, 0, r.output);
  await sql(`update people set profile='https://p.example/full', headline='H', followers='1.2k', segment='founder', relevance='high' where id='full'`);
  const p = (await dossier('full')).person;
  assert.deepEqual(Object.keys(p), ['id', 'name', 'network', 'profile', 'headline', 'followers', 'segment', 'relevance', 'first_seen', 'status', 'attributes', 'location', 'timezone', 'role', 'company', 'job_hunting', 'researched_at', 'addon']);
  assert.equal(p.headline, 'H');
  assert.equal(p.followers, '1.2k');
  assert.equal(p.job_hunting, false);
  assert.deepEqual(p.attributes, { tier: 'a' });
  assert.equal(p.researched_at, '2026-12-01T09:30:00.000Z');
  assert.match(p.first_seen, /^\d{4}-\d{2}-\d{2}$/);
});

test('person.addon is the last key: the attributing add-on name, null when unattributed', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['addon', '--name', 'dossier-enricher'])).code, 0);
  assert.equal((await soc(['person', '--id', 'attrib', '--name', 'Attrib', '--network', 'x', '--addon', 'dossier-enricher'])).code, 0);
  assert.equal((await soc(['person', '--id', 'bare', '--name', 'Bare', '--network', 'x'])).code, 0);
  const a = (await dossier('attrib')).person;
  assert.equal(a.addon, 'dossier-enricher');
  assert.equal(Object.keys(a).at(-1), 'addon', 'addon is the LAST key of person');
  const b = (await dossier('bare')).person;
  assert.equal(b.addon, null);
  assert.equal(Object.keys(b).at(-1), 'addon');
});

test('undated posts sort last and are excluded from last_published_at; last_published_at is the max over every kind', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await addPost('ann', 'https://x.example/u1', 'post', null);
  await addPost('ann', 'https://x.example/old', 'post', '2026-11-01T00:00:00Z');
  await addPost('ann', 'https://x.example/newest-comment', 'comment', '2026-12-05T00:00:00Z');
  await addPost('ann', 'https://x.example/mid-repost', 'repost', '2026-11-20T00:00:00Z');
  await addPost('ann', 'https://x.example/u2', 'post', null);
  await addPost('bob', 'https://x.example/bob-1', 'post', '2026-12-09T00:00:00Z');   // another person's: never counted
  const d = await dossier('ann');
  assert.equal(d.posts.count, 5);
  assert.equal(d.posts.last_published_at, '2026-12-05T00:00:00.000Z', 'the comment counts, bob\'s newer post does not');
  assert.ok(d.posts.last_collected_at);
  assert.deepEqual(d.posts.recent.map(p => p.url), [
    'https://x.example/newest-comment', 'https://x.example/mid-repost', 'https://x.example/old',
    'https://x.example/u2', 'https://x.example/u1',   // undated last, id descending
  ]);
  assert.deepEqual(Object.keys(d.posts.recent[0]), ['id', 'url', 'kind', 'text', 'published_at', 'reactions', 'comments', 'parent_url', 'collected_at', 'addon', 'touches']);
  assert.equal(d.posts.recent[3].published_at, null);
});

test('a post shows the touches whose post_url equals its url; a url differing by a trailing slash shows none', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await addPost('bob', 'https://x.example/b/commented', 'comment', '2026-12-02T00:00:00Z');
  await addPost('bob', 'https://x.example/b/slash/', 'post', '2026-12-01T00:00:00Z');
  const [draft] = await sql(`insert into drafts (network, kind, status, body) values ('linkedin','comment','sent','hi') returning id`);
  await addInteraction('t-out', 'bob', 'out', '2026-12-03 10:00', 'https://x.example/b/commented', 'comment', draft.id);
  await addInteraction('t-in', 'bob', 'in', '~2026-12-03', 'https://x.example/b/commented', 'reply');
  await addInteraction('t-early', 'bob', 'out', '2026-12-02 08:00', 'https://x.example/b/commented', 'comment');
  await addInteraction('t-slash', 'bob', 'out', '2026-12-03 11:00', 'https://x.example/b/slash', 'comment');   // no trailing slash: not equal
  await addInteraction('t-other', 'ann', 'out', '2026-12-03 12:00', 'https://x.example/elsewhere', 'comment');
  const d = await dossier('bob');
  const commented = d.posts.recent.find(p => p.url === 'https://x.example/b/commented');
  assert.deepEqual(commented.touches, [
    { id: 't-early', ts: '2026-12-02 08:00', direction: 'out', kind: 'comment', draft_id: null },
    { id: 't-out', ts: '2026-12-03 10:00', direction: 'out', kind: 'comment', draft_id: String(draft.id) },
    { id: 't-in', ts: '~2026-12-03', direction: 'in', kind: 'reply', draft_id: null },
  ], 'both directions, ordered by ts text then id ("~" sorts after digits in the C collation)');
  assert.deepEqual(d.posts.recent.find(p => p.url === 'https://x.example/b/slash/').touches, [], 'exact equality only');
});

test('interactions counts both directions of the person and last_out_ts is the max out ts by text', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const d = await dossier('bob');
  assert.deepEqual(d.interactions, { out_count: 3, in_count: 1, last_out_ts: '2026-12-03 11:00' });
});

test('--posts limits recent (default 10) without changing the count', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const one = await dossier('ann', '--posts', '1');
  assert.equal(one.posts.recent.length, 1);
  assert.equal(one.posts.recent[0].url, 'https://x.example/newest-comment');
  assert.equal(one.posts.count, 5);
  for (let i = 0; i < 12; i++) await addPost('empty', `https://x.example/e/${i}`, 'post', `2026-10-${String(i + 1).padStart(2, '0')}T00:00:00Z`);
  const dflt = await dossier('empty');
  assert.equal(dflt.posts.count, 12);
  assert.equal(dflt.posts.recent.length, 10, 'default is 10');
  assert.equal(dflt.posts.recent[0].url, 'https://x.example/e/11');
  assert.equal((await dossier('empty', '--posts', '100')).posts.recent.length, 12);
});

test('an unknown person is exit 3 with "no such person" on stderr and an empty stdout', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['dossier', 'nobody']);
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /no such person.*nobody/);
});

const DRAFT_KEYS = ['id', 'network', 'kind', 'status', 'campaign_id', 'target_url', 'target_note', 'body', 'question', 'created_at', 'approved_at', 'fail_reason', 'failed_at'];
const addDraft = async (person, status, body, extra = {}) => (await sql(
  `insert into drafts (network, kind, status, target_person, body, created_at, target_url, target_note, question, campaign_id, approved_at, fail_reason, failed_at)
   values ('linkedin','comment',$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) returning id`,
  [status, person, body, extra.created_at ?? new Date().toISOString(), extra.target_url ?? null, extra.target_note ?? null,
   extra.question ?? null, extra.campaign_id ?? null, extra.approved_at ?? null, extra.fail_reason ?? null, extra.failed_at ?? null]))[0].id;

test('a person with no drafts gets drafts [] (and lead null), person/posts/interactions keep their positions', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('nodrafts','No Drafts','linkedin')`);
  const d = await dossier('nodrafts');
  assert.deepEqual(d.drafts, []);
  assert.deepEqual(Object.keys(d), ['person', 'posts', 'interactions', 'drafts', 'contacts', 'lead']);
  assert.equal(Object.keys(d).at(-1), 'lead');
  assert.equal(d.lead, null);
});

const CONTACT_KEYS = ['id', 'channel', 'address', 'label', 'status', 'status_reason', 'created_at', 'addon'];

test('contacts: one person on linkedin and email gets both rows ordered by channel, exactly the keys, id a number, bounced status and addon shown verbatim', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('twochan','Two Chan','linkedin')`);
  await sql(`insert into addons (name) values ('contacts-importer') on conflict do nothing`);
  const [em] = await sql(
    `insert into contact_points (person, channel, address, label, status, status_reason, addon)
     values ('twochan','email','two@example.org','work','bounced','mailbox full','contacts-importer') returning id`);
  const [li] = await sql(
    `insert into contact_points (person, channel, address) values ('twochan','linkedin','https://linkedin.com/in/twochan') returning id`);
  const d = await dossier('twochan');
  assert.deepEqual(d.contacts.map(c => c.channel), ['email', 'linkedin']);
  for (const c of d.contacts) {
    assert.deepEqual(Object.keys(c), CONTACT_KEYS);
    assert.equal(typeof c.id, 'number');
  }
  const [e, l] = d.contacts;
  assert.equal(e.id, Number(em.id));
  assert.equal(e.address, 'two@example.org');
  assert.equal(e.label, 'work');
  assert.equal(e.status, 'bounced');
  assert.equal(e.status_reason, 'mailbox full');
  assert.equal(e.addon, 'contacts-importer');
  assert.match(e.created_at, /^\d{4}-\d\d-\d\dT/);
  assert.equal(l.id, Number(li.id));
  assert.equal(l.status, 'active');
  assert.equal(l.label, null);
  assert.equal(l.status_reason, null);
  assert.equal(l.addon, null);
  assert.deepEqual(Object.keys(d), ['person', 'posts', 'interactions', 'drafts', 'contacts', 'lead']);
  assert.equal(Object.keys(d).at(-1), 'lead');
});

test('contacts: two contact points on one channel are ordered by id, and another person\'s contact points never leak in', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('samechan','Same Chan','linkedin'), ('neighbour','Neighbour','linkedin')`);
  const [a] = await sql(`insert into contact_points (person, channel, address) values ('samechan','email','zzz@example.org') returning id`);
  const [b] = await sql(`insert into contact_points (person, channel, address) values ('samechan','email','aaa@example.org') returning id`);
  await sql(`insert into contact_points (person, channel, address) values ('neighbour','email','other@example.org')`);
  const d = await dossier('samechan');
  assert.deepEqual(d.contacts.map(c => c.id), [Number(a.id), Number(b.id)]);
});

test('contacts: a person with no contact points gets [] (the key is present, not null or omitted)', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('nocontacts','No Contacts','linkedin')`);
  const d = await dossier('nocontacts');
  assert.deepEqual(d.contacts, []);
  assert.ok(Object.keys(d).includes('contacts'));
});

test('contacts: a person filed by \`soc person\` shows their network contact point', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const filed = await soc(['person', '--id', 'filedcp', '--name', 'Filed Cp', '--network', 'linkedin', '--profile', 'https://linkedin.com/in/filedcp']);
  assert.equal(filed.code, 0, filed.output);
  const d = await dossier('filedcp');
  assert.equal(d.contacts.length, 1);
  assert.equal(d.contacts[0].channel, 'linkedin');
  assert.equal(d.contacts[0].address, 'https://linkedin.com/in/filedcp');
  assert.equal(d.contacts[0].status, 'active');
});

test('drafts lists only draft/waiting/approved addressed to the person, ordered by created_at then id, with exactly the listed keys', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('dd','DD','linkedin'), ('other','Other','linkedin')`);
  const [camp] = await sql(`insert into campaigns (name) values ('dossier-camp') returning id`);
  const approvedId = await addDraft('dd', 'approved', 'third by time', { created_at: '2026-12-03T10:00:00Z', approved_at: '2026-12-04T10:00:00Z', campaign_id: camp.id, target_url: 'https://x.example/p', target_note: 'note', question: 'ok?' });
  const waitingId = await addDraft('dd', 'waiting', 'second by time', { created_at: '2026-12-02T10:00:00Z' });
  const draftId = await addDraft('dd', 'draft', 'first by time', { created_at: '2026-12-01T10:00:00Z' });
  const tieA = await addDraft('dd', 'waiting', 'tie a', { created_at: '2026-12-05T10:00:00Z' });
  const tieB = await addDraft('dd', 'draft', 'tie b', { created_at: '2026-12-05T10:00:00Z' });
  await addDraft('dd', 'sent', 'already sent', { created_at: '2026-12-01T09:00:00Z' });
  await addDraft('dd', 'skipped', 'already skipped', { created_at: '2026-12-01T08:00:00Z' });
  await addDraft('other', 'waiting', 'for someone else', { created_at: '2026-12-01T07:00:00Z' });
  await addDraft(null, 'waiting', 'addressed to nobody', { created_at: '2026-12-01T06:00:00Z' });
  const d = await dossier('dd');
  assert.deepEqual(d.drafts.map(x => x.body), ['first by time', 'second by time', 'third by time', 'tie a', 'tie b']);
  assert.deepEqual(d.drafts.map(x => x.status), ['draft', 'waiting', 'approved', 'waiting', 'draft']);
  assert.equal(BigInt(tieA) < BigInt(tieB), true);
  for (const row of d.drafts) assert.deepEqual(Object.keys(row), DRAFT_KEYS);
  const ids = d.drafts.map(x => x.id);
  assert.deepEqual(ids, [draftId, waitingId, approvedId, tieA, tieB].map(String));
  for (const id of ids) assert.equal(typeof id, 'string', 'bigserial ids come back as strings');
  const approved = d.drafts[2];
  assert.equal(approved.campaign_id, String(camp.id));
  assert.equal(typeof approved.campaign_id, 'string');
  assert.equal(approved.target_url, 'https://x.example/p');
  assert.equal(approved.target_note, 'note');
  assert.equal(approved.question, 'ok?');
  assert.equal(approved.approved_at, '2026-12-04T10:00:00.000Z');
  assert.equal(approved.created_at, '2026-12-03T10:00:00.000Z');
  const bare = d.drafts[0];
  for (const k of ['campaign_id', 'target_url', 'target_note', 'question', 'approved_at', 'fail_reason', 'failed_at']) assert.equal(bare[k], null, `${k} stays null`);
  const o = await dossier('other');
  assert.deepEqual(o.drafts.map(x => x.body), ['for someone else'], 'a person sees only their own draft');
});

test('a failed draft (status waiting, approved_at null, fail_reason/failed_at set) shows both failure columns', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('failed-p','Failed','linkedin')`);
  await addDraft('failed-p', 'waiting', 'retry me', { fail_reason: 'page gone', failed_at: '2026-12-06T12:00:00Z' });
  const [row] = (await dossier('failed-p')).drafts;
  assert.equal(row.status, 'waiting');
  assert.equal(row.approved_at, null);
  assert.equal(row.fail_reason, 'page gone');
  assert.equal(row.failed_at, '2026-12-06T12:00:00.000Z');
});

test('dossier writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const counts = async () => JSON.stringify(await sql(`select (select count(*) from people) p, (select count(*) from posts) po, (select count(*) from interactions) i, (select count(*) from drafts) d, (select count(*) from leads) l, (select md5(string_agg(l::text, '|' order by id)) from leads l) lh`));
  const before = await counts();
  await dossier('ann'); await dossier('bob');
  assert.equal(await counts(), before);
});

const LEAD_KEYS = ['id', 'stage', 'stage_at', 'days_in_stage', 'deferred_until', 'days_until_due', 'source_url', 'pain', 'next_step', 'created_at', 'updated_at'];
const leadCli = async (...args) => new Promise((resolve, reject) => {
  const c = spawn(process.execPath, [path.join(testDir, '..', 'bin', 'lead.mjs'), ...args], { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
  let output = '';
  c.stdout.on('data', d => { output += d; });
  c.stderr.on('data', d => { output += d; });
  c.on('exit', code => resolve({ code, output }));
  c.on('error', reject);
});

test('lead: a person without a lead row gets lead null (the key is present, not omitted and not {})', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('nolead','No Lead','linkedin')`);
  const d = await dossier('nolead');
  assert.ok('lead' in d);
  assert.strictEqual(d.lead, null);
});

test('lead: exactly the listed keys, id a string, nulls stay null, stage_at/created_at serialized like drafts dates', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('haslead','Has Lead','linkedin')`);
  const [row] = await sql(
    `insert into leads (person, stage, stage_at, source_url, pain, next_step, created_at, updated_at)
     values ('haslead','talking', now() - interval '3 days 5 hours', 'https://x.example/l', 'slow reviews', 'call', '2026-12-01T10:00:00Z', '2026-12-02T10:00:00Z') returning id`);
  const { lead } = await dossier('haslead');
  assert.deepEqual(Object.keys(lead), LEAD_KEYS);
  assert.equal(lead.id, String(row.id));
  assert.equal(typeof lead.id, 'string');
  assert.equal(lead.stage, 'talking');
  assert.equal(lead.source_url, 'https://x.example/l');
  assert.equal(lead.pain, 'slow reviews');
  assert.equal(lead.next_step, 'call');
  assert.equal(lead.created_at, '2026-12-01T10:00:00.000Z');
  assert.equal(lead.updated_at, '2026-12-02T10:00:00.000Z');
  assert.match(lead.stage_at, /^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z$/);
  const bare = await sql(`insert into people (id, name, network) values ('barelead','Bare','linkedin') returning id`);
  await sql(`insert into leads (person) values ($1)`, [bare[0].id]);
  const b = (await dossier('barelead')).lead;
  assert.deepEqual(Object.keys(b), LEAD_KEYS);
  assert.equal(b.stage, 'candidate');
  for (const k of ['source_url', 'pain', 'next_step']) assert.equal(b[k], null, `${k} stays null`);
});

test('lead: deferred_until is plain text and days_until_due is on the database clock (ahead, overdue, no date, not deferred)', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('dfahead','A','linkedin'), ('dfover','O','linkedin'), ('dfnone','N','linkedin'), ('dfplain','P','linkedin')`);
  await sql(`insert into leads (person, stage, deferred_until) values
    ('dfahead','deferred', current_date + 5), ('dfover','deferred', current_date - 3), ('dfnone','deferred', null), ('dfplain','talking', null)`);
  const expected = (await sql(`select to_char(current_date + 5, 'YYYY-MM-DD') as d`))[0].d;
  const a = (await dossier('dfahead')).lead;
  assert.strictEqual(typeof a.deferred_until, 'string', 'plain text, never a Date');
  assert.strictEqual(a.deferred_until, expected);
  assert.strictEqual(a.days_until_due, 5);
  const o = (await dossier('dfover')).lead;
  assert.strictEqual(typeof o.deferred_until, 'string');
  assert.strictEqual(o.days_until_due, -3);
  for (const id of ['dfnone', 'dfplain']) {
    const l = (await dossier(id)).lead;
    assert.deepEqual(Object.keys(l), LEAD_KEYS);
    assert.strictEqual(l.deferred_until, null, id);
    assert.strictEqual(l.days_until_due, null, id);
  }
});

test('lead: days_in_stage is whole days on the database clock (3 days 5 hours -> 3; 23 hours -> 0)', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('days3','D3','linkedin'), ('days0','D0','linkedin')`);
  await sql(`insert into leads (person, stage, stage_at) values ('days3','commented', now() - interval '3 days 5 hours'), ('days0','commented', now() - interval '23 hours')`);
  assert.strictEqual((await dossier('days3')).lead.days_in_stage, 3);
  assert.strictEqual((await dossier('days0')).lead.days_in_stage, 0);
});

test('lead: a stage change moves stage_at, a same-stage save through the real writers does not', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('mover','Mover','linkedin')`);
  const added = await leadCli('add', '--person', 'mover', '--stage', 'commented');
  assert.equal(added.code, 0, added.output);
  const leadId = (await dossier('mover')).lead.id;
  // Backdate through a non-trigger route: disable the trigger just for the fixture write.
  await sql(`alter table leads disable trigger leads_stage_at`);
  try { await sql(`update leads set stage_at = now() - interval '10 days' where id = $1`, [leadId]); }
  finally { await sql(`alter table leads enable trigger leads_stage_at`); }
  const before = (await dossier('mover')).lead;
  assert.equal(before.days_in_stage, 10);

  const same = await leadCli('add', '--person', 'mover', '--stage', 'commented', '--pain', 'new words');
  assert.equal(same.code, 0, same.output);
  const afterSame = (await dossier('mover')).lead;
  assert.equal(afterSame.pain, 'new words', 'the upsert did save');
  assert.equal(afterSame.stage_at, before.stage_at, 'same-stage save leaves stage_at');
  assert.equal(afterSame.days_in_stage, 10);

  const moved = await leadCli('stage', leadId, '--stage', 'invited');
  assert.equal(moved.code, 0, moved.output);
  const afterMove = (await dossier('mover')).lead;
  assert.equal(afterMove.stage, 'invited');
  assert.notEqual(afterMove.stage_at, before.stage_at);
  assert.equal(afterMove.days_in_stage, 0);
});

test('lead: an unknown person stays exit 3 with nothing on stdout', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['dossier', 'nobody-at-all']);
  assert.equal(r.code, 3);
  assert.equal(r.stdout, '');
});
