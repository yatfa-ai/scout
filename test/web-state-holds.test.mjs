// Pins the HELD STAMP of the web approval screen: GET /api/state's waiting leg (web/server.mjs)
// carries the campaign hold of every approved draft, and web/index.html's stamp() renders it.
//
// Before this, web/index.html stamped every approved draft «the agent will send it»
// unconditionally, while `commands.approved` in bin/soc.mjs withholds a draft whose campaign is
// paused or done, whose send window is closed, whose daily cap balance is spent or whose minimum
// gap has not passed. The Django queue already said so (web-django/tests/test_queue_pace.py); this
// suite is the same claim for the Node screen.
//
// THE ORACLE is `soc approved`, the hand-out itself: the approved drafts whose /api/state payload
// carries no hold must be EXACTLY the ids it prints, so the screen cannot drift from the rule it
// describes. Every hold is also asserted by name, from a fixture built so each one fails alone:
//   * paused / done campaigns             -> campaign_status
//   * a closed send window                -> send_window_closed (a fixed-offset Etc/GMT zone read
//                                            against the DATABASE clock, local hour 3..20)
//   * a spent cap, groups INTERLEAVED     -> pace_hold 'cap' (a lost `partition by` would let one
//                                            campaign's drafts spend another's balance)
//   * daily_cap 0                         -> pace_hold 'cap' (a measured zero), while a NULL cap
//                                            and a never-sent gap campaign are never held
//   * the minimum gap                     -> pace_hold 'gap' (>= is inclusive)
// plus active and campaign-less controls. The stamp itself is exercised by lifting stamp() out of
// index.html. The stamp is informational: approve and unapprove stay allowed on a held draft.
//
// Needs a real Postgres (DSN order: TEST_DATABASE_URL, then the usual local ones); with none these
// tests skip honestly, like test/web-approval-gate.test.mjs, whose harness this mirrors.
//
// Run: npm test   (or: node --test test/)
import test, { before, after, afterEach } from 'node:test';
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

const SCRATCH_DB = `scout_web_holds_test_${process.pid}`;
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

const seeded = [];      // { id, expect } for every approved draft; expect is the hold's name or null
const camp = {};        // campaign name -> id
let waitingId = null;   // a waiting draft of a paused campaign, for the informational-stamp example
const seededWaiting = []; // { id, expect, campaign } for waiting drafts beyond the two above
let baseline = [];

// --- harness ----------------------------------------------------------------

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

const post = async (urlPath, body) => {
  const res = await fetch(`${baseUrl}${urlPath}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(5_000),
  });
  return { status: res.status, json: JSON.parse(await res.text()) };
};

// --- fixture ----------------------------------------------------------------

async function addCampaign(name, cols = {}) {
  const keys = ['name', ...Object.keys(cols)];
  const rows = await sql(
    `insert into campaigns (${keys.join(', ')}) values (${keys.map((_, i) => `$${i + 1}`).join(', ')}) returning id`,
    [name, ...Object.values(cols)]);
  camp[name] = rows[0].id;
}

// One approved draft. `minute` fixes its place in the GLOBAL approval order, so groups interleave.
// Names and bodies deliberately carry neither «held» nor the stamp's words.
async function addApproved(campaign, minute, expect) {
  const rows = await sql(
    `insert into drafts (network, kind, status, body, target_note, campaign_id, approved_at)
     values ('linkedin', 'comment', 'approved', $1, $2, $3, now() - interval '3 hours' + ($4 || ' minutes')::interval)
     returning id`,
    [`text ${campaign} ${minute}`, `note ${campaign}`, campaign ? camp[campaign] : null, String(minute)]);
  seeded.push({ id: String(rows[0].id), expect, campaign });
  return String(rows[0].id);
}

const addSent = (campaign, ago) => sql(
  `insert into drafts (network, kind, status, body, campaign_id, approved_at, sent_at)
   values ('linkedin', 'comment', 'sent', 'earlier send', $1, now() - interval '5 hours', now() - $2::interval)`,
  [camp[campaign], ago]);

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

  // A fixed-offset zone whose LOCAL hour (read on the database clock) is 3..20, so a window built
  // around it is far from midnight and from its own edges. UTC when that holds, else UTC+12.
  const utcHour = Number((await sql(`select extract(hour from now() at time zone 'utc')::int as h`))[0].h);
  const zone = utcHour >= 3 && utcHour <= 20 ? 'Etc/GMT' : 'Etc/GMT-12';
  const local = (await sql(`select extract(hour from now() at time zone $1)::int as h, extract(isodow from now() at time zone $1)::int as d`, [zone]))[0];
  const h = Number(local.h);
  assert.ok(h >= 3 && h <= 20, `the chosen zone must put the local hour in 3..20, got ${h}`);
  const DAYS = ['mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun'];
  const notToday = DAYS.filter((_, i) => i + 1 !== Number(local.d));

  await addCampaign('flowing');                                   // active, no limits at all
  await addCampaign('paused', { status: 'paused' });
  await addCampaign('done', { status: 'done', daily_cap: 0 });    // a status hold wins over any figure
  await addCampaign('open-window', { send_tz: zone, send_from_hour: h - 2, send_until_hour: h + 2 });
  await addCampaign('closed-window', { send_tz: zone, send_from_hour: h + 2, send_until_hour: h + 3, daily_cap: 1 });
  await addCampaign('closed-day', { send_tz: zone, send_from_hour: 0, send_until_hour: 24, send_days: notToday });
  await addCampaign('capped', { daily_cap: 3 });                  // 1 sent today -> balance 2
  await addCampaign('zero-cap', { daily_cap: 0 });                // a measured zero holds everything
  await addCampaign('gap-inside', { min_gap_min: 30 });           // last send 10 min ago
  await addCampaign('gap-passed', { min_gap_min: 30 });           // last send 45 min ago
  await addCampaign('gap-exact', { min_gap_min: 30 });            // last send 30 min 1 s ago: >= is inclusive
  await addCampaign('gap-never', { min_gap_min: 30 });            // never sent: the gap is skipped

  await addSent('capped', '2 hours');
  await addSent('gap-inside', '10 minutes');
  await addSent('gap-passed', '45 minutes');
  await addSent('gap-exact', '30 minutes 1 second');

  // Interleaved in ONE global approval order: capped / gap-inside / flowing / campaign-less / ...
  await addApproved('capped', 1, null);          // rank 1
  await addApproved('gap-inside', 2, 'gap');
  await addApproved('flowing', 3, null);
  await addApproved('capped', 4, null);          // rank 2
  await addApproved(null, 5, null);              // campaign-less
  await addApproved('zero-cap', 6, 'cap');
  await addApproved('capped', 7, 'cap');         // rank 3 > balance 2
  await addApproved('paused', 8, 'paused');
  await addApproved('gap-inside', 9, 'gap');
  await addApproved('capped', 10, 'cap');        // rank 4
  await addApproved('done', 11, 'done');
  await addApproved('closed-window', 12, 'window');
  await addApproved('closed-window', 13, 'window');
  await addApproved('closed-day', 14, 'window');
  await addApproved('open-window', 15, null);
  await addApproved('gap-passed', 16, null);
  await addApproved('gap-exact', 17, null);
  await addApproved('gap-never', 18, null);
  await addApproved('flowing', 19, null);

  // Not approved: never ranked, never stamped.
  waitingId = String((await sql(
    `insert into drafts (network, kind, status, body, campaign_id) values ('linkedin', 'comment', 'waiting', 'waits', $1) returning id`,
    [camp.paused]))[0].id);
  await sql(`insert into drafts (network, kind, status, body, campaign_id) values ('linkedin', 'comment', 'waiting', 'also waits', $1)`, [camp.capped]);

  // Waiting drafts of the other campaign states, for the card warning (heldNotice).
  for (const [name, expect] of [['done', 'done'], ['closed-window', 'window'], ['flowing', null], ['closed-day', 'window']]) {
    const id = String((await sql(
      `insert into drafts (network, kind, status, body, campaign_id) values ('linkedin', 'comment', 'waiting', $1, $2) returning id`,
      [`waits ${name}`, camp[name]]))[0].id);
    seededWaiting.push({ id, expect, campaign: name });
  }

  baseline = await sql('select id, status, approved_at from drafts order by id');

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

afterEach(async () => {
  if (!dbUrl || baseline.length === 0) return;
  for (const row of baseline) {
    await sql(`update drafts set status = $2, approved_at = $3 where id = $1`, [row.id, row.status, row.approved_at]);
  }
});

after(async () => {
  child?.kill();
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — held-stamp checks skipped';

// What the payload says about one draft, in the vocabulary of the fixture.
const holdOf = d => {
  if (d.campaign_status && d.campaign_status !== 'active') return d.campaign_status;
  if (d.send_window_closed) return 'window';
  return d.pace_hold ?? null;
};

// stamp() lifted out of web/index.html with the two helpers it closes over.
function loadStamp() {
  const esc = indexHtml.match(/^const esc = .*$/m)?.[0];
  const when = indexHtml.match(/^const when = .*$/m)?.[0];
  const fn = indexHtml.match(/^function stamp\(d\) \{[\s\S]*?^\}$/m)?.[0];
  assert.ok(esc && when && fn, 'web/index.html must define esc, when and stamp(d)');
  return new Function(`${esc}\n${when}\n${fn}\nreturn stamp;`)();
}

function loadHeldNotice() {
  const esc = indexHtml.match(/^const esc = .*$/m)?.[0];
  const fn = indexHtml.match(/^function heldNotice\(d\) \{[\s\S]*?^\}$/m)?.[0];
  assert.ok(esc && fn, 'web/index.html must define esc and heldNotice(d)');
  return new Function(`${esc}\n${fn}\nreturn heldNotice;`)();
}

// --- the payload ------------------------------------------------------------

test('every approved draft carries its hold in /api/state, named exactly as the fixture seeded it',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { waiting } = await getState();
    const byId = new Map(waiting.map(d => [String(d.id), d]));
    for (const { id, expect, campaign } of seeded) {
      const d = byId.get(id);
      assert.ok(d, `approved draft ${id} (${campaign}) must be in the waiting leg`);
      assert.equal(holdOf(d), expect, `draft ${id} of ${campaign}: ${JSON.stringify(d)}`);
    }
    assert.equal(waiting.length, seeded.length + 2 + seededWaiting.length, 'the waiting drafts ride the same leg');
    assert.deepEqual(waiting.map(d => Number(d.id)), [...waiting.map(d => Number(d.id))].sort((a, b) => a - b),
      'the leg keeps its `order by d.id`');
  });

test('the drafts the screen does not hold are EXACTLY what `soc approved` hands out', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const { waiting } = await getState();
  const free = waiting.filter(d => d.status === 'approved' && holdOf(d) === null).map(d => String(d.id)).sort();
  const r = await soc(['approved']);
  assert.equal(r.code, 0, r.output);
  const handedOut = JSON.parse(r.stdout).map(x => String(x.id)).sort();
  assert.deepEqual(free, handedOut);
  assert.deepEqual(handedOut, seeded.filter(s => s.expect === null).map(s => s.id).sort(),
    'and that is exactly the seeded flowing set');
});

test('the figures behind each held state are the database\'s own', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const { waiting } = await getState();
  const rows = campaign => waiting.filter(d => d.campaign_id !== null && String(d.campaign_id) === String(camp[campaign]) && d.status === 'approved');

  for (const d of rows('capped')) {
    assert.equal(d.pace_cap, 3);
    assert.equal(d.pace_sent_24h, 1);
    assert.equal(d.campaign_status, 'active');
    assert.equal(d.send_window_closed, false);
  }
  assert.deepEqual(rows('capped').map(d => d.pace_hold), [null, null, 'cap', 'cap'],
    'the oldest two approvals take the balance, in approval order');

  for (const d of rows('zero-cap')) {
    assert.equal(d.pace_cap, 0, 'daily_cap 0 is a measured zero, never "no limit"');
    assert.equal(d.pace_hold, 'cap');
  }
  for (const d of rows('gap-inside')) {
    assert.equal(d.pace_hold, 'gap');
    assert.equal(d.pace_gap_min, 30);
    assert.equal(d.pace_mins_since_last, 10);
  }
  assert.equal(rows('gap-exact')[0].pace_mins_since_last, 30);
  assert.equal(rows('gap-exact')[0].pace_hold, null, 'a gap equal to the elapsed minutes is allowed');
  const never = rows('gap-never')[0];
  assert.equal(never.pace_mins_since_last, null, 'never sent is NULL, not 0');
  assert.equal(never.pace_hold, null);
  assert.equal(never.pace_sent_24h, 0);

  const flowing = rows('flowing')[0];
  assert.equal(flowing.pace_cap, null, 'a NULL cap is never coalesced to a number');
  assert.equal(flowing.pace_hold, null);

  for (const d of rows('closed-window')) {
    assert.equal(d.send_window_closed, true);
    assert.equal(d.pace_hold, null, 'a closed window is not ranked, so no cap or gap verdict');
  }
  assert.equal(rows('open-window')[0].send_window_closed, false);

  const free = waiting.find(d => d.campaign_id === null && d.status === 'approved');
  assert.equal(free.campaign_status, null);
  assert.equal(free.send_window_closed, false);
  assert.equal(free.pace_hold, null);
  assert.equal(free.pace_cap, null);
});

// --- the stamp --------------------------------------------------------------

test('the card stamps held for each hold and the flowing sentence only for drafts the hand-out gives out',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const stamp = loadStamp();
    const { waiting } = await getState();
    const seenSentences = new Set();
    for (const { id, expect } of seeded) {
      const d = waiting.find(x => String(x.id) === id);
      const s = stamp(d);
      assert.match(s, /^approved .* — /, 'every stamp opens with the approval time');
      if (expect === null) {
        assert.match(s, /— the agent will send it$/);
        assert.doesNotMatch(s, /held/, `a flowing draft must not read as held: ${s}`);
        continue;
      }
      assert.match(s, /— held: /);
      const sentence = {
        paused: /the agent will not send it while the campaign is paused$/,
        done: /the agent will not send it while the campaign is done$/,
        window: /the campaign's send window is closed; the agent will send it when the window opens$/,
        cap: /the campaign's daily cap leaves no room for it \(\d+ sent in the last 24 hours, cap now \d+\); the agent will send it when there is room$/,
        gap: /the campaign's minimum gap between sends has not passed \(last send 10 min ago, gap 30 min\); the agent will send it when it has$/,
      }[expect];
      assert.match(s, sentence, `${expect}: ${s}`);
      seenSentences.add(expect);
    }
    assert.deepEqual([...seenSentences].sort(), ['cap', 'done', 'gap', 'paused', 'window']);
  });

test('stamp() renders figures through esc()', () => {
  const stamp = loadStamp();
  const s = stamp({ approved_at: null, campaign_status: '<b>x</b>', send_window_closed: false });
  assert.match(s, /&lt;b&gt;x&lt;\/b&gt;/);
  assert.doesNotMatch(s, /<b>/);
});

// --- the stamp is informational ---------------------------------------------

test('approve and unapprove stay allowed on a draft of a paused campaign', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const a = await post('/api/approve', { id: waitingId });
  assert.deepEqual(a.json, { id: waitingId, status: 'approved' });
  const held = (await getState()).waiting.find(d => String(d.id) === waitingId);
  assert.equal(holdOf(held), 'paused');
  const u = await post('/api/unapprove', { id: waitingId });
  assert.deepEqual(u.json, { id: waitingId, status: 'waiting' });
});

// --- the waiting card's warning (heldNotice) ---------------------------------

test('heldNotice() warns on a paused or done campaign with the queue.html sentence', () => {
  const heldNotice = loadHeldNotice();
  for (const status of ['paused', 'done']) {
    assert.equal(heldNotice({ campaign_status: status, send_window_closed: false }),
      `<b>Campaign is ${status}:</b> the agent will not send this text while the campaign is not active. Approve will hold it, not send it.`);
  }
});

test('heldNotice() warns on a closed send window with the queue.html sentence', () => {
  const heldNotice = loadHeldNotice();
  assert.equal(heldNotice({ campaign_status: 'active', send_window_closed: true }),
    `<b>Send window closed:</b> the agent will not send this text while the campaign's send window is closed. Approve will hold it until the window opens.`);
});

test('heldNotice() gives the status sentence only when the campaign is paused AND the window is closed', () => {
  const heldNotice = loadHeldNotice();
  const s = heldNotice({ campaign_status: 'paused', send_window_closed: true });
  assert.match(s, /^<b>Campaign is paused:<\/b>/);
  assert.doesNotMatch(s, /Send window closed/);
});

test('heldNotice() is null for an active campaign with an open window and for no campaign', () => {
  const heldNotice = loadHeldNotice();
  assert.equal(heldNotice({ campaign_status: 'active', send_window_closed: false }), null);
  assert.equal(heldNotice({ campaign_status: null, send_window_closed: false }), null);
  assert.equal(heldNotice({}), null);
});

test('heldNotice() renders the campaign status through esc()', () => {
  const s = loadHeldNotice()({ campaign_status: '<i>x</i>', send_window_closed: false });
  assert.match(s, /&lt;i&gt;x&lt;\/i&gt;/);
  assert.doesNotMatch(s, /<i>/);
});

test('the help line carries the paused-or-done, closed-window and cap/gap exception', () => {
  const help = indexHtml.match(/<p class="help">"Approve" applies[^\n]*<\/p>/)?.[0];
  assert.ok(help, 'waiting() must render the Approve help line');
  assert.match(help, /unless the draft\\'s campaign is paused or done: then the text is held until the campaign is active again/);
  assert.match(help, /send window is closed: the text goes out when the window opens/);
  assert.match(help, /daily cap or minimum gap leaves no room for it/);
});

test('waiting drafts of paused, done and window-closed campaigns yield the notice; a flowing one yields none',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const heldNotice = loadHeldNotice();
    const { waiting } = await getState();
    const all = [{ id: waitingId, expect: 'paused', campaign: 'paused' }, ...seededWaiting];
    for (const { id, expect, campaign } of all) {
      const d = waiting.find(x => String(x.id) === id);
      assert.ok(d, `waiting draft ${id} (${campaign}) must be in the waiting leg`);
      const n = heldNotice(d);
      if (expect === null) { assert.equal(n, null, `${campaign}: ${JSON.stringify(d)}`); continue; }
      assert.ok(n, `${campaign} must warn`);
      assert.match(n, expect === 'window' ? /^<b>Send window closed:<\/b>/ : new RegExp(`^<b>Campaign is ${expect}:</b>`));
    }
  });
