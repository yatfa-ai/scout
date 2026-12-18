// Pins the recipient and the «Earlier with this person / also open» line of the web approval
// screen. GET /api/state's waiting leg (web/server.mjs) now carries WHO each open draft is for
// (`person_name`, `person_network`, `person_channels`), the campaign's own name (`campaign_name`) and the person's
// earlier messages (`earlier`), worded by the database exactly as the Django queue's card words
// them (web-django/social/views.py: EARLIER_MESSAGE, _earlier_segment, _prior_contact), and
// web/index.html's waiting() renders the recipient in the meta row («for Ann (linkedin)», or
// «for Ann (email, linkedin)» when the person is reached on more than one channel — the served
// `person_channels`, people.network union contact_points.channel; plain text — the Node screen has
// no person page to link to) and one `.contact` line under the note.
// This was queue.html's one remaining declared parity deviation; the two approval screens now
// agree word for word.
//
// THE ORACLE is the Django card's own wording (web-django/tests/test_queue_prior_contact.py):
// «1 sent (Alpha), 1 reply» — «sent» never inflects, «reply»/«replies» by count, the campaign
// suffix dropped for the campaign-less group; groups ordered by their latest stamp ASC, then
// direction, then campaign name — a DISPLAY order, never a clock: `ts` is free text, so the order
// is the database's own collation's text sort, and where that collation puts an approximate
// leading-«~» stamp is family-dependent (after every plain stamp under a C family, digit-ordered
// under glibc locales, before them under ICU root) — both approval screens read the SAME database,
// so they agree word for word under ANY collation, and the «~» pins below pick their expected
// string from a measured probe of this database's placement, never one family. The also-open
// half is computed client-side over `S.waiting` itself (the whole open queue, this page's own
// drafts INCLUDED, the card's own draft taken back out), worded per `_open_draft_segments`:
// «1 draft in Beta», «2 drafts in Alpha», «1 draft with no campaign», campaign-less group last.
// The line renders only when a half has something to say: a never-contacted person whose only
// open draft is this card gets no line at all. Informational only — nothing here refuses or
// warns, and the POST routes are pinned elsewhere (test/web-approval-gate.test.mjs).
//
// NAMED MUTANTS, each observable through a named assert below:
//   * separator ", " -> "; "              -> the exact-string pin on the served `earlier` fails
//                                            (Dana's and Ann's lines carry a multi-group join);
//   * the `in` noun case dropped (reply -> sent)
//                                         -> the exact-string pin fails («1 reply» and
//                                            «2 replies (Beta)» read as «sent»);
//   * `order by max(ts)` dropped          -> Dana's interleaved line reorders (the exact-string
//                                            pin fails); Frank's equal-ts groups reorder when the
//                                            direction key is dropped («1 reply» leaves the front);
//   * the own-draft subtraction dropped   -> alsoOpen's null pin fails: Bob — whose only open
//                                            draft is the card itself — reads «1 draft in Beta»
//                                            instead of nothing, and the line appears on his card.
//
// ⚠️ The fixture seeds none of the line's own words — *Earlier*, *also open*, *sent*, *reply*,
// *draft*, *for * — into a person's name, a campaign's name, a body or a note (the scout-124
// rule), so an absence claim cannot pass against the fixture's own text. Bob and the no-person
// draft are the rows the null pins exist for.
//
// Needs a real Postgres (DSN order: TEST_DATABASE_URL, then the usual local ones); with none these
// tests skip honestly, like test/web-state-holds.test.mjs, whose harness this mirrors. The client
// helpers are pinned DB-free, lifted out of web/index.html with that suite's `new Function`
// loader (its loadStamp/loadHeldNotice pattern).
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const serverPath = path.join(repoRoot, 'web', 'server.mjs');
const indexHtml = fs.readFileSync(path.join(repoRoot, 'web', 'index.html'), 'utf8');

const SCRATCH_DB = `scout_web_contact_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;
let child = null;
let baseUrl = null;
let danaEarlier = null;  // Dana's expected line — where THIS database sorts the «~» stamp, measured in before()

const camp = {};   // campaign name -> id
const openIds = {};  // fixture key -> draft id

// --- harness (test/web-state-holds.test.mjs's, minus the POST round-trip) ----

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

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

function soc(args) {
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

function boot(port) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [serverPath], {
      env: { ...process.env, PORT: String(port), DATABASE_URL: dbUrl },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let out = '';
    let settled = false;
    const fail = err => {
      if (settled) return;
      settled = true;
      c.kill();
      reject(err);
    };
    const timer = setTimeout(() => fail(new Error(`web/server.mjs printed no boot line within 10s:\n${out}`)), 10_000);
    c.stdout.on('data', d => {
      out += d;
      if (settled) return;
      if (out.includes(`http://127.0.0.1:${port}`)) {
        settled = true;
        clearTimeout(timer);
        resolve(c);
      }
    });
    c.stderr.on('data', d => { out += d; });
    c.on('exit', (code, signal) =>
      fail(new Error(`web/server.mjs exited before the boot line (code=${code}, signal=${signal}):\n${out}`)));
  });
}

const getState = async () => {
  const res = await fetch(`${baseUrl}/api/state`, { signal: AbortSignal.timeout(5_000) });
  assert.equal(res.status, 200);
  return res.json();
};

// --- fixture ----------------------------------------------------------------

// key -> (people.id, name, network). None of the names carries a word the card's line uses.
const PEOPLE = {
  ann: ['li:ann', 'Ann', 'linkedin'],
  bob: ['li:bob', 'Bob', 'linkedin'],
  carol: ['li:carol', 'Carol', 'x'],
  dana: ['li:dana', 'Dana', 'reddit'],
  eve: ['li:eve', 'Eve', 'linkedin'],
  frank: ['li:frank', 'Frank', 'linkedin'],
  gus: ['li:gus', 'Gus', 'linkedin'],
};

async function addCampaign(name) {
  const rows = await sql(
    `insert into campaigns (name) values ($1) returning id`, [name]);
  camp[name] = rows[0].id;
}

// One open draft (`waiting` or `approved`) — the population `WAITING_SQL` serves.
async function addOpen(key, person, campaign, status, kind, network = 'linkedin') {
  const rows = await sql(
    `insert into drafts (network, kind, status, body, target_note, target_person, campaign_id)
     values ($7, $1, $2, $3, $4, $5, $6) returning id`,
    [kind, status, `text ${key}`, `note ${key}`, person ? PEOPLE[person][0] : null, campaign ? camp[campaign] : null, network]);
  openIds[key] = String(rows[0].id);
}

// A past message's draft: `sent`, so it never renders a card but names the campaign an
// `interactions` row is grouped under (the message's DRAFT — the Django card's rule).
async function addSentDraft(person, campaign) {
  const rows = await sql(
    `insert into drafts (network, kind, status, body, target_person, campaign_id)
     values ('linkedin', 'dm', 'sent', 'a past message', $1, $2) returning id`,
    [PEOPLE[person][0], campaign ? camp[campaign] : null]);
  return String(rows[0].id);
}

const addMessage = (id, ts, direction, person, draftId) => sql(
  `insert into interactions (id, ts, network, direction, kind, person, draft_id)
   values ($1, $2, $3, $4, 'dm', $5, $6)`,
  [id, ts, PEOPLE[person][2], direction, PEOPLE[person][0], draftId]);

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

  // Where THIS database's collation sorts the fixture's leading-«~» stamp. `ts` is free text, so
  // the group order is the database's own text sort — the same sort Django's `.order_by('last', …)`
  // delegates to, and both approval screens read the same database, so they agree word for word
  // under ANY collation. A real Postgres puts the stamp in one of THREE places by collation
  // family, so the pins pick Dana's expected line from a measured probe instead of one family:
  //   * C / C.UTF-8 (byte order): «~» (0x7E) sorts after every plain stamp — reply group LAST;
  //   * glibc locales (en_US.utf8): punctuation carries reduced weight, so «~2026-12-03» orders
  //     by its digits — reply group between the 12-02 and 12-05 groups;
  //   * ICU root (und-x-icu): punctuation sorts before digits — reply group FIRST.
  const stampOrder = (await sql(`select string_agg(s, ' | ' order by s) as ord from (values
    ('~2026-12-03'::text), ('2026-12-01 09:00'), ('2026-12-02 10:00'), ('2026-12-05 09:00')) v(s)`))[0].ord;
  danaEarlier = {
    ['~2026-12-03 | 2026-12-01 09:00 | 2026-12-02 10:00 | 2026-12-05 09:00']:
      '1 reply, 1 sent (Alpha), 2 replies (Beta), 1 sent (Beta)',
    ['2026-12-01 09:00 | 2026-12-02 10:00 | ~2026-12-03 | 2026-12-05 09:00']:
      '1 sent (Alpha), 2 replies (Beta), 1 reply, 1 sent (Beta)',
    ['2026-12-01 09:00 | 2026-12-02 10:00 | 2026-12-05 09:00 | ~2026-12-03']:
      '1 sent (Alpha), 2 replies (Beta), 1 sent (Beta), 1 reply',
  }[stampOrder];
  assert.ok(danaEarlier,
    `this database sorts the «~» stamp in a placement these pins do not know (measured order: ${stampOrder})`);

  for (const name of ['Alpha', 'Beta']) await addCampaign(name);

  for (const [id, name, network] of Object.values(PEOPLE))
    await sql(`insert into people (id, name, network) values ($1, $2, $3)`, [id, name, network]);

  // Past messages (the campaign a message is grouped under is its DRAFT's, the card's rule —
  // two LEFT joins so a reply with no draft and a pre-campaign message land in the
  // campaign-less group instead of dropping out):
  //   Ann:   1 sent in Alpha, 1 reply with no draft            -> «1 sent (Alpha), 1 reply»
  //   Dana:  1 sent (Alpha) @12-01, 2 replies (Beta) @12-02, 1 sent (Beta) @12-05 and 1 reply
  //          with no draft at a leading-«~» stamp              -> campaigns interleave; the «~»
  //          group lands wherever this database's collation sorts its stamp (the probe in
  //          before() measures that: last under a C family, digit-ordered under glibc, first
  //          under ICU root)
  //   Eve:   2 sent in Alpha (the noun never inflects)         -> «2 sent (Alpha)»
  //   Frank: three groups at ONE stamp — reply (no draft), then sent Alpha, then sent Beta
  //          -> the direction key orders «in» before «out», the campaign key Alpha before Beta
  const annSent = await addSentDraft('ann', 'Alpha');
  await addMessage('msg-ann-out', '2026-12-08 09:00', 'out', 'ann', annSent);
  await addMessage('msg-ann-in', '2026-12-09 10:00', 'in', 'ann', null);

  // Dana's groups are SEEDED OUT OF STAMP ORDER (the 12-05 group's rows first) so a dropped
  // `order by g.last_ts` cannot coincide with the scan order under any collation family — the
  // named mutant stays observable whatever this database sorts.
  const danaSentB2 = await addSentDraft('dana', 'Beta');
  await addMessage('msg-dana-b', '2026-12-05 09:00', 'out', 'dana', danaSentB2);
  const danaSentA = await addSentDraft('dana', 'Alpha');
  await addMessage('msg-dana-a', '2026-12-01 09:00', 'out', 'dana', danaSentA);
  const danaSentB = await addSentDraft('dana', 'Beta');
  await addMessage('msg-dana-in1', '2026-12-02 10:00', 'in', 'dana', danaSentB);
  await addMessage('msg-dana-in2', '2026-12-02 10:00', 'in', 'dana', danaSentB);
  await addMessage('msg-dana-in0', '~2026-12-03', 'in', 'dana', null);

  const eveSent1 = await addSentDraft('eve', 'Alpha');
  const eveSent2 = await addSentDraft('eve', 'Alpha');
  await addMessage('msg-eve-1', '2026-11-01 09:00', 'out', 'eve', eveSent1);
  await addMessage('msg-eve-2', '2026-11-02 09:00', 'out', 'eve', eveSent2);

  const frankSentA = await addSentDraft('frank', 'Alpha');
  await addMessage('msg-frank-a', '2026-12-03 08:00', 'out', 'frank', frankSentA);
  const frankSentB = await addSentDraft('frank', 'Beta');
  await addMessage('msg-frank-b', '2026-12-03 08:00', 'out', 'frank', frankSentB);
  await addMessage('msg-frank-in', '2026-12-03 08:00', 'in', 'frank', null);

  // Gus is filed on linkedin and ALSO reached by email (an active point) and on x (a bounced one,
  // which still counts): the email draft below is addressed to him.
  await sql(`insert into contact_points (person, channel, address, status) values
    ('li:gus', 'email', 'gus@example.test', 'active'),
    ('li:gus', 'x', '@gus', 'bounced')`);

  // The open queue — every row here renders a card on both screens.
  await addOpen('ann-beta', 'ann', 'Beta', 'waiting', 'dm');
  await addOpen('bob-beta', 'bob', 'Beta', 'waiting', 'dm');
  await addOpen('carol-alpha', 'carol', 'Alpha', 'waiting', 'comment');
  await addOpen('carol-none', 'carol', null, 'approved', 'dm');
  await addOpen('dana-beta', 'dana', 'Beta', 'waiting', 'dm');
  await addOpen('eve-alpha', 'eve', 'Alpha', 'waiting', 'comment');
  await addOpen('frank-beta', 'frank', 'Beta', 'waiting', 'dm');
  await addOpen('no-person', null, 'Alpha', 'waiting', 'comment');
  await addOpen('gus-email', 'gus', null, 'waiting', 'dm', 'email');

  let port = 40000 + Math.floor(Math.random() * 20000);
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      child = await boot(port);
      break;
    } catch (e) {
      child = null;
      if (attempt === 2 || !String(e.message).includes('EADDRINUSE')) throw e;
      port += 1;
    }
  }
  baseUrl = `http://127.0.0.1:${port}`;
});

after(async () => {
  child?.kill();
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — prior-contact checks skipped';

// What the fixture says each open draft's served fields must read, keyed like openIds.
const EXPECTED = () => ({
  [openIds['ann-beta']]: { person: 'ann', campaign: 'Beta', earlier: '1 sent (Alpha), 1 reply' },
  [openIds['bob-beta']]: { person: 'bob', campaign: 'Beta', earlier: null },
  [openIds['carol-alpha']]: { person: 'carol', campaign: 'Alpha', earlier: null },
  [openIds['carol-none']]: { person: 'carol', campaign: null, earlier: null },
  [openIds['dana-beta']]: { person: 'dana', campaign: 'Beta', earlier: danaEarlier },
  [openIds['eve-alpha']]: { person: 'eve', campaign: 'Alpha', earlier: '2 sent (Alpha)' },
  [openIds['frank-beta']]: { person: 'frank', campaign: 'Beta',
    earlier: '1 reply, 1 sent (Alpha), 1 sent (Beta)' },
  [openIds['no-person']]: { person: null, campaign: 'Alpha', earlier: null },
  [openIds['gus-email']]: { person: 'gus', campaign: null, earlier: null },
});

// --- the payload ------------------------------------------------------------

test('the waiting leg serves who each open draft is for, its campaign, and the person\'s earlier messages worded as the Django card words them',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const expected = EXPECTED();
    assert.equal(waiting.length, Object.keys(expected).length, 'the leg is exactly the seeded open queue');
    assert.deepEqual(waiting.map(d => Number(d.id)), [...waiting.map(d => Number(d.id))].sort((a, b) => a - b),
      'the leg keeps its `order by d.id`');
    const byId = new Map(waiting.map(d => [String(d.id), d]));
    for (const [id, exp] of Object.entries(expected)) {
      const d = byId.get(id);
      assert.ok(d, `open draft ${id} must be in the waiting leg`);
      if (exp.person) {
        assert.equal(d.person_name, PEOPLE[exp.person][1], `${id}: person_name ${JSON.stringify(d)}`);
        assert.equal(d.person_network, PEOPLE[exp.person][2], `${id}: person_network ${JSON.stringify(d)}`);
        assert.deepEqual(d.person_channels,
          exp.person === 'gus' ? ['email', 'linkedin', 'x'] : [PEOPLE[exp.person][2]],
          `${id}: person_channels ${JSON.stringify(d)}`);
      } else {
        assert.equal(d.person_name, null, `${id}: a draft naming nobody has no recipient`);
        assert.deepEqual(d.person_channels, [], `${id}: and no channels, so no «for» element is drawn`);
        assert.equal(d.person_network, null, `${id}: and no network to name`);
      }
      assert.equal(d.campaign_name, exp.campaign, `${id}: campaign_name ${JSON.stringify(d)}`);
      assert.equal(d.earlier, exp.earlier, `${id}: earlier ${JSON.stringify(d)}`);
    }
  });

test('earlier groups order by their latest stamp under the database\'s own collation — campaigns interleave and the «~» stamp lands where that collation sorts it',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const byId = new Map(waiting.map(d => [String(d.id), d]));
    // Dana's groups by latest stamp: Alpha-out 12-01, Beta-in 12-02, Beta-out 12-05, and the
    // campaign-less reply at «~2026-12-03» — a text sort puts it wherever THIS database's
    // collation sorts «~» against digits (the probe in before() measured that placement and
    // danaEarlier carries the matching line), and the served line must read exactly it.
    assert.equal(byId.get(openIds['dana-beta']).earlier, danaEarlier);
    // Frank's three groups share ONE stamp: the direction key reads «in» before «out», and the
    // campaign key reads Alpha before Beta among the two sent groups — collation-free keys.
    assert.equal(byId.get(openIds['frank-beta']).earlier,
      '1 reply, 1 sent (Alpha), 1 sent (Beta)');
  });

test('earlier is the honest null for a never-contacted person and for a draft naming nobody',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const byId = new Map(waiting.map(d => [String(d.id), d]));
    assert.equal(byId.get(openIds['bob-beta']).earlier, null, 'never contacted: string_agg over no groups');
    assert.equal(byId.get(openIds['no-person']).earlier, null, 'no person: nothing to read the history for');
    // Carol is named by two open drafts and never contacted: null too — the recipient says who,
    // the history says nothing.
    assert.equal(byId.get(openIds['carol-alpha']).earlier, null);
    assert.equal(byId.get(openIds['carol-none']).earlier, null);
  });

test('an approved draft carries the same person fields — the leg is the whole open queue',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const approved = waiting.find(d => String(d.id) === openIds['carol-none']);
    assert.equal(approved.status, 'approved');
    assert.equal(approved.person_name, 'Carol');
    assert.equal(approved.person_network, 'x');
    assert.equal(approved.campaign_name, null);
  });

test('person_channels serves people.network union every contact point (a bounced one too) while person_network stays the one filed channel',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const gus = waiting.find(d => String(d.id) === openIds['gus-email']);
    assert.equal(gus.network, 'email', 'the draft is tagged Email');
    assert.equal(gus.person_network, 'linkedin', 'person_network is unchanged: the one filed channel');
    assert.deepEqual(gus.person_channels, ['email', 'linkedin', 'x'],
      'sorted, distinct, the bounced x point included');
    const ann = waiting.find(d => String(d.id) === openIds['ann-beta']);
    assert.deepEqual(ann.person_channels, ['linkedin'], 'a person with only people.network: one element');
    assert.equal(waiting.filter(d => String(d.id) === openIds['gus-email']).length, 1,
      'the correlated subselect fans no row out');
  });

// --- the client helpers, DB-free --------------------------------------------

// esc, when, netLabel, KIND, stamp, heldNotice, unaddressedNotice, earlierLine, alsoOpen, needsYou and waiting lifted out of
// web/index.html with the suite's new Function loader. The returned `set` installs the S the
// helpers and waiting() read — the served vocabulary rides every S (the `channels` leg of
// GET /api/state, the four seed rows), and a caller passes `extra` to over-ride or drop it.
const CHANNELS = [
  { name: 'email', label: 'Email' },
  { name: 'linkedin', label: 'LinkedIn' },
  { name: 'reddit', label: 'Reddit' },
  { name: 'x', label: 'X' },
];

function loadContact() {
  const pieces = [
    indexHtml.match(/^const esc = .*$/m)?.[0],
    indexHtml.match(/^const when = .*$/m)?.[0],
    indexHtml.match(/^const netLabel = .*$/m)?.[0],
    indexHtml.match(/^const KIND = .*$/m)?.[0],
    indexHtml.match(/^function stamp\(d\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function heldNotice\(d\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function unaddressedNotice\(d\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function earlierLine\(d\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function alsoOpen\(d\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function needsYou\(rows, on\) \{[^\n]*\}$/m)?.[0],
    indexHtml.match(/^function waiting\(\) \{[\s\S]*?^\}$/m)?.[0],
  ];
  assert.ok(pieces.every(Boolean),
    'web/index.html must define esc, when, netLabel, KIND, stamp, heldNotice, unaddressedNotice, earlierLine, alsoOpen, needsYou and waiting');
  return new Function('CHANNELS', `${pieces.join('\n')}\nlet S = null, onlyMine = false;\nreturn { set: (rows, extra = {}) => { S = { channels: CHANNELS, ...extra, waiting: rows }; }, earlierLine, alsoOpen, waiting };`)(CHANNELS);
}

test('earlierLine() words the served half exactly as queue.html does and shows nothing for a null',
  () => {
    const { earlierLine } = loadContact();
    assert.equal(earlierLine({ earlier: '1 sent (Alpha), 1 reply' }),
      'Earlier with this person: 1 sent (Alpha), 1 reply');
    assert.equal(earlierLine({ earlier: null }), null);
    assert.equal(earlierLine({ earlier: '' }), null);
    assert.equal(earlierLine({}), null);
  });

test('earlierLine() escapes the served string', () => {
  const { earlierLine } = loadContact();
  const s = earlierLine({ earlier: '1 sent (<b>A</b>) & co' });
  assert.match(s, /&lt;b&gt;A&lt;\/b&gt;\) &amp; co/);
  assert.doesNotMatch(s, /<b>/);
});

test('alsoOpen() counts the OTHER open drafts to the person, so a person whose only open draft is the card itself says nothing',
  () => {
    const { set, alsoOpen } = loadContact();
    const bob = { id: 1, target_person: 'li:bob', campaign_name: 'Beta' };
    set([bob]);
    assert.equal(alsoOpen(bob), null,
      'the card\'s own draft is taken back out — the mutant that skips the subtraction reads «1 draft in Beta» here');
    assert.equal(alsoOpen({ target_person: null, campaign_name: 'Beta' }), null,
      'a draft that names nobody says nothing');
  });

test('alsoOpen() words each campaign group per _open_draft_segments, singular and plural',
  () => {
    const { set, alsoOpen } = loadContact();
    const own = { id: 1, target_person: 'li:carol', campaign_name: 'Beta' };
    set([
      own,
      { id: 2, target_person: 'li:carol', campaign_name: 'Alpha' },
      { id: 3, target_person: 'li:carol', campaign_name: 'Alpha' },
    ]);
    assert.equal(alsoOpen(own), '2 drafts in Alpha', 'plural, with the own Beta bucket at zero');

    const ownAlpha = { id: 2, target_person: 'li:carol', campaign_name: 'Alpha' };
    set([
      { id: 1, target_person: 'li:carol', campaign_name: 'Beta' },
      ownAlpha,
    ]);
    assert.equal(alsoOpen(ownAlpha), '1 draft in Beta', 'singular, with the own Alpha bucket at zero');

    const ownNone = { id: 1, target_person: 'li:carol', campaign_name: null };
    set([
      ownNone,
      { id: 2, target_person: 'li:carol', campaign_name: 'Alpha' },
      { id: 3, target_person: 'li:carol', campaign_name: 'Alpha' },
    ]);
    assert.equal(alsoOpen(ownNone), '2 drafts in Alpha', 'the own campaign-less bucket at zero');
  });

test('alsoOpen() orders by campaign name with the campaign-less group last', () => {
  const { set, alsoOpen } = loadContact();
  const own = { id: 1, target_person: 'li:carol', campaign_name: 'Alpha' };
  set([
    own,
    { id: 2, target_person: 'li:carol', campaign_name: null },
    { id: 3, target_person: 'li:carol', campaign_name: 'Beta' },
  ]);
  assert.equal(alsoOpen(own), '1 draft in Beta, 1 draft with no campaign');
  // A zero bucket is dropped, never rendered as «0 drafts».
  const ownBeta = { id: 1, target_person: 'li:carol', campaign_name: 'Beta' };
  set([ownBeta, { id: 2, target_person: 'li:carol', campaign_name: null }]);
  assert.equal(alsoOpen(ownBeta), '1 draft with no campaign');
});

// --- the rendered card -------------------------------------------------------

test('waiting() renders the recipient in the meta row and the contact line under the note, worded as queue.html words them', () => {
  const { set, waiting } = loadContact();
  const ann = {
    id: 1, status: 'waiting', network: 'linkedin', kind: 'dm', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'linkedin', campaign_name: 'Beta',
    target_note: 'a note', body: 'the text', earlier: '1 sent (Alpha), 1 reply',
  };
  set([ann]);
  const html = waiting();
  assert.match(html, /<span class="recipient">for Ann \(linkedin\)<\/span>/);
  assert.match(html, /<div class="contact">Earlier with this person: 1 sent \(Alpha\), 1 reply<\/div>/);
  assert.doesNotMatch(html, /also open/, 'a person whose only open draft is this card says nothing here');
  assert.doesNotMatch(html, /href="\/admin/, 'the Node screen has no person page: the recipient is plain text');
});

test('waiting() words the recipient from person_channels, falls back to person_network, and escapes both', () => {
  const { set, waiting } = loadContact();
  const base = { id: 1, status: 'waiting', network: 'email', kind: 'dm', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'linkedin', campaign_name: null,
    target_note: '', body: 'the text', earlier: null };
  set([{ ...base, person_channels: ['email', 'linkedin'] }]);
  assert.match(waiting(), /<span class="recipient">for Ann \(email, linkedin\)<\/span>/);
  set([{ ...base, person_channels: ['linkedin'] }]);
  assert.match(waiting(), /<span class="recipient">for Ann \(linkedin\)<\/span>/,
    'a single channel renders byte-identically to the old wording');
  set([{ ...base }]);
  assert.match(waiting(), /<span class="recipient">for Ann \(linkedin\)<\/span>/,
    'the key absent falls back to person_network');
  set([{ ...base, person_channels: [] }]);
  assert.match(waiting(), /<span class="recipient">for Ann \(linkedin\)<\/span>/,
    'an empty array falls back to person_network');
  set([{ ...base, person_channels: ['<b>x</b>', 'a&b'] }]);
  const html = waiting();
  assert.match(html, /for Ann \(&lt;b&gt;x&lt;\/b&gt;, a&amp;b\)/);
  assert.doesNotMatch(html, /<b>x<\/b>/);
  set([{ ...base, person_name: null, person_network: null, person_channels: [] }]);
  assert.doesNotMatch(waiting(), /class="recipient"/, 'a draft naming nobody draws no «for» element');
});

test('waiting() joins both halves with "; also open: " and falls back to the also-open-only wording', () => {
  const { set, waiting } = loadContact();
  const annBeta = {
    id: 1, status: 'waiting', network: 'linkedin', kind: 'dm', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'linkedin', campaign_name: 'Beta',
    target_note: '', body: 'the text', earlier: '1 sent (Alpha), 1 reply',
  };
  const annAlpha = {
    id: 2, status: 'waiting', network: 'linkedin', kind: 'comment', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'linkedin', campaign_name: 'Alpha',
    target_note: '', body: 'the other text', earlier: '1 sent (Alpha), 1 reply',
  };
  set([annBeta, annAlpha]);
  const html = waiting();
  assert.match(html, /<div class="contact">Earlier with this person: 1 sent \(Alpha\), 1 reply; also open: 1 draft in Alpha<\/div>/);
  assert.match(html, /<div class="contact">Earlier with this person: 1 sent \(Alpha\), 1 reply; also open: 1 draft in Beta<\/div>/);

  // A never-contacted person with a second open draft: the also-open half alone, campaign-less
  // group last — queue.html's fallback wording.
  const carolAlpha = {
    id: 3, status: 'waiting', network: 'x', kind: 'comment', target_person: 'li:carol',
    person_name: 'Carol', person_network: 'x', campaign_name: 'Alpha',
    target_note: '', body: 'the text', earlier: null,
  };
  const carolNone = {
    id: 4, status: 'approved', network: 'linkedin', kind: 'dm', target_person: 'li:carol',
    person_name: 'Carol', person_network: 'x', campaign_name: null,
    target_note: '', body: 'the text', earlier: null,
  };
  set([carolAlpha, carolNone]);
  const html2 = waiting();
  assert.match(html2, /<div class="contact">Also open to this person: 1 draft with no campaign<\/div>/);
  assert.match(html2, /<div class="contact">Also open to this person: 1 draft in Alpha<\/div>/);
  assert.match(html2, /<span class="recipient">for Carol \(x\)<\/span>/,
    'the approved card carries the recipient too');
});

test('waiting() renders no contact line and no recipient for a draft naming nobody, and escapes the halves', () => {
  const { set, waiting } = loadContact();
  const noPerson = {
    id: 1, status: 'waiting', network: 'linkedin', kind: 'comment', target_person: null,
    person_name: null, person_network: null, campaign_name: 'Alpha',
    target_note: '', body: 'the text', earlier: null,
  };
  const marked = {
    id: 2, status: 'waiting', network: 'linkedin', kind: 'dm', target_person: 'li:eve',
    person_name: 'Eve <b>Bold</b> & co', person_network: 'linkedin', campaign_name: '<b>G</b> & co',
    target_note: '', body: 'the text', earlier: '1 sent (<b>A</b>) & co',
  };
  const markedOther = {
    id: 3, status: 'waiting', network: 'linkedin', kind: 'comment', target_person: 'li:eve',
    person_name: 'Eve <b>Bold</b> & co', person_network: 'linkedin', campaign_name: '<b>G</b> & co',
    target_note: '', body: 'the other text', earlier: '1 sent (<b>A</b>) & co',
  };
  set([noPerson, marked, markedOther]);
  const html = waiting();
  const card1 = html.slice(html.indexOf('id="d1"'), html.indexOf('<div class="card', html.indexOf('id="d1"')));
  assert.doesNotMatch(card1, /class="recipient"|class="contact"/,
    'no recipient element and no line on the card that names nobody');
  assert.match(html, /for Eve &lt;b&gt;Bold&lt;\/b&gt; &amp; co \(linkedin\)/);
  assert.doesNotMatch(html, /<b>Bold<\/b>/);
  assert.match(html, /<div class="contact">Earlier with this person: 1 sent \(&lt;b&gt;A&lt;\/b&gt;\) &amp; co/,
    'the served half is escaped exactly once');
  assert.doesNotMatch(html, /<b>A<\/b>/);
  assert.match(html, /also open: 1 draft in &lt;b&gt;G&lt;\/b&gt; &amp; co/,
    'campaign names in the also-open half are escaped');
});

// --- the network tag, worded from the served vocabulary -----------------------

// The tag used to read the three-literal `const NET`, so an `email` or operator-added channel
// rendered "undefined" (scout-358). Now the words come from `S.channels` — the channels leg of
// GET /api/state — and the raw stored name is the fallback, never "undefined".
test('waiting() words an email draft\'s network tag Email from the served vocabulary, and never undefined', () => {
  const { set, waiting } = loadContact();
  set([{
    id: 1, status: 'waiting', network: 'email', kind: 'dm', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'email', campaign_name: null,
    target_note: '', body: 'the text', earlier: null,
  }]);
  const html = waiting();
  assert.match(html, /<span class="tag">Email<\/span>/,
    'the tag reads the label the served channel row carries');
  assert.doesNotMatch(html, /undefined/,
    'no literal const NET ever worded this channel, so no tag can fall back to undefined');
  assert.match(html, /<span class="recipient">for Ann \(email\)<\/span>/,
    'the recipient still spells the stored name raw — the People-tab wording, deliberately unchanged');
});

test('waiting() renders a channel the served vocabulary does not know as its raw name', () => {
  const { set, waiting } = loadContact();
  set([{
    id: 1, status: 'waiting', network: 'mastodon', kind: 'dm', target_person: 'li:ann',
    person_name: 'Ann', person_network: 'mastodon', campaign_name: null,
    target_note: '', body: 'the text', earlier: null,
  }]);
  const html = waiting();
  assert.match(html, /<span class="tag">mastodon<\/span>/,
    'the raw stored name is the fallback — a page loaded before the channel was added shows it');
  assert.doesNotMatch(html, /undefined/);
});

test('waiting() renders with no served vocabulary at all: the raw name, and no crash', () => {
  const { set, waiting } = loadContact();
  set([{ id: 1, status: 'waiting', network: 'email', kind: 'dm', target_person: null,
    person_name: null, person_network: null, campaign_name: null,
    target_note: '', body: 'the text', earlier: null }], { channels: undefined });
  const html = waiting();
  assert.match(html, /<span class="tag">email<\/span>/,
    'S.channels absent (this suite\'s own old shape) renders the raw name');
  assert.doesNotMatch(html, /undefined/);
});

test('waiting() escapes the served label on the tag', () => {
  const { set, waiting } = loadContact();
  set([{ id: 1, status: 'waiting', network: 'email', kind: 'dm', target_person: null,
    person_name: null, person_network: null, campaign_name: null,
    target_note: '', body: 'the text', earlier: null }], {
    channels: [{ name: 'email', label: '<b>E</b> & co' }],
  });
  const html = waiting();
  assert.match(html, /<span class="tag">&lt;b&gt;E&lt;\/b&gt; &amp; co<\/span>/,
    'the label is served text now, so it is escaped exactly once like every served string');
  assert.doesNotMatch(html, /<b>E<\/b>/);
});
