// Pins the leads leg of GET /api/state in web/server.mjs: every lead row carries `stage_at`
// and `days_in_stage`, the whole days since the lead reached its current stage, counted on
// the DATABASE clock (`now()` in the SQL), never the page's. The Leads tab renders both.
//
// It also pins `days_until_due` — `(l.deferred_until - current_date)::int`, whole days until a
// deferred lead's return date on the database clock (3 = in three days, 0 = today, -2 = two
// days overdue, NULL = no date) — and the "Due back" line the Leads tab words from it alone:
// `deferred_until` serves as `YYYY-MM-DD` text (lib/db.mjs parses DATE as plain text) and the
// browser computes no dates.
//
//   3 days 5 hours in stage -> 3        23 hours in stage -> 0   (floor, not round)
//
// The same boundary test/soc-leads.test.mjs and test/soc-dossier.test.mjs pin for their
// surfaces, and this suite carries two legs. The DB leg below pins the served fields; the
// render half pins the tag DB-free — esc, netLabel, STAGE and leads() lifted out of
// web/index.html with the `new Function` loader (the earlierLine/waiting pattern of
// test/web-state-contact.test.mjs) — because the tag used to read the three-literal
// `const NET` and an email or operator-added channel rendered "undefined" (scout-358): an
// email lead words its tag Email from the served vocabulary, a channel the vocabulary does
// not know renders its raw name, and no lead tag can render "undefined".
//
// The DB leg needs a real Postgres (scratch database, TEST_DATABASE_URL then the usual
// local DSNs) and skips honestly without one, like test/web-approval-gate.test.mjs; the
// render half runs without one. Not hosted in test/web-server.test.mjs, which is DB-free
// by design.
//
// The Leads pane's «reached on» select (scout-444, twin of the People select of scout-442, the
// Django Leads filter and `soc leads|due-back --network`) is pinned DB-free by the last block.
// NAMED MUTANTS, each failing one named example there:
//   * byChannel comparing `l.network` instead of `l.channels` -> 'a lead filed on linkedin that holds an email …'
//   * byChannel's empty-value arm dropped                        -> 'an empty selection keeps every lead …'
//   * an unserved value narrowing instead of reading as all      -> 'an unknown selection reads as all channels'
//   * the zero-match empty line dropped                          -> 'a selection with no leads …'
//   * the Leads select sharing peopleChannel                     -> 'the Leads selection is independent …'
//   * the option label left unescaped                            -> 'option labels are escaped'
//
// The «due back» select (scout-448, twin of the Django `DueBackFilter` and `soc due-back`) is pinned by the
// block after that. NAMED MUTANTS:
//   * `<= 0` read as `< 0` in the due bucket         -> 'every due-back option keeps exactly its bucket'
//   * the soon bound `<= 30` read as `< 30`          -> 'the bucket boundaries 0 / 1 / 30 / 31 …'
//   * the nodate arm dropping the stage test           -> 'every due-back option keeps exactly its bucket'
//   * the due select replacing the channel select      -> 'the due select ANDs with the channel select'
//   * an unknown value narrowing instead of reading as all -> 'an unknown due-back value reads as all leads'
//   * the due-specific empty sentence dropped          -> 'a due-back selection with no leads …'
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

const SCRATCH_DB = `scout_web_state_leads_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database
let child = null;       // the web server under test
let baseUrl = null;

const ids = {};         // 'old' / 'recent' / 'dueIn' / 'dueOver' / 'dueNull' -> lead id, filled by before()
let baseline = [];      // the seeded leads as before() left them, restored after each test

const DAY_5H = '3 days 5 hours';
const H23 = '23 hours';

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

// Run soc against the scratch database.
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

// Wait for the boot line «scout: http://127.0.0.1:<port>»; fail if the process dies
// first (EADDRINUSE, for instance) — the caller then retries once on another port.
// Copied from test/web-server.test.mjs, which pins the same server's transport.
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
    const timer = setTimeout(
      () => fail(new Error(`web/server.mjs printed no boot line within 10s:\n${out}`)),
      10_000,
    );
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

async function seedLead(personId, ago) {
  await sql(`insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`,
    [personId, `Name of ${personId}`]);
  return String((await sql(
    `insert into leads (person, stage, stage_at) values ($1, 'invited', now() - $2::interval) returning id`,
    [personId, ago]))[0].id);
}

const allLeads = () => sql('select id, stage, stage_at from leads order by id');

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

  ids.old = await seedLead('p-old', DAY_5H);
  ids.recent = await seedLead('p-recent', H23);
  // Deferred leads: the trigger/check allow deferred_until only on stage 'deferred'.
  const seedDeferred = async (pid, until) => {
    await sql(`insert into people (id, name, network, first_seen, status) values ($1, $2, 'linkedin', current_date, 'watching')`,
      [pid, `Name of ${pid}`]);
    return String((await sql(
      `insert into leads (person, stage, deferred_until) values ($1, 'deferred', ${until}) returning id`, [pid]))[0].id);
  };
  ids.dueIn = await seedDeferred('p-due-in', 'current_date + 3');
  ids.dueOver = await seedDeferred('p-due-over', 'current_date - 2');
  ids.dueNull = await seedDeferred('p-due-null', 'null');
  // Multi-channel leads (the "Reached on" line): a person on linkedin with an active email point,
  // a bounced x point and a second email point; and one with only the backfilled linkedin point.
  ids.multi = await seedLead('p-multi', H23);
  await sql(`insert into contact_points (person, channel, address, status) values
    ('p-multi', 'email', 'a@example.test', 'active'),
    ('p-multi', 'x', '@multi', 'bounced'),
    ('p-multi', 'email', 'b@example.test', 'active')`);
  ids.single = await seedLead('p-single', H23);
  await sql(`insert into contact_points (person, channel, address) values ('p-single', 'linkedin', 'https://linkedin.example/in/single')`);
  baseline = await allLeads();

  let port = 40000 + Math.floor(Math.random() * 20000);
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      child = await boot(port);
      break;
    } catch (e) {
      child = null;
      if (attempt === 2 || !String(e.message).includes('EADDRINUSE')) throw e;
      port += 1; // one retry on EADDRINUSE
    }
  }
  baseUrl = `http://127.0.0.1:${port}`;
});

// GET /api/state is a pure select, but restore the baseline anyway so order never matters.
afterEach(async () => {
  if (!dbUrl) return;
  for (const row of baseline) {
    await sql('update leads set stage_at = $2 where id = $1', [row.id, row.stage_at]);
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — web state leads checks skipped';

test('GET /api/state leads carry stage_at and days_in_stage as whole days on the database clock: 3 days 5 hours -> 3; 23 hours -> 0',
  { timeout: 30_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const res = await fetch(`${baseUrl}/api/state`, { signal: AbortSignal.timeout(5_000) });
  assert.equal(res.status, 200);
  const { leads } = JSON.parse(await res.text());
  const byId = Object.fromEntries(leads.map(l => [String(l.id), l]));
  const old = byId[ids.old];
  const recent = byId[ids.recent];
  assert.ok(old && recent, 'both seeded leads are in the payload');
  assert.equal(old.days_in_stage, 3);
  assert.equal(recent.days_in_stage, 0);
  const seeded = Object.fromEntries(baseline.map(r => [String(r.id), r.stage_at]));
  assert.equal(new Date(old.stage_at).toISOString(), seeded[ids.old].toISOString());
  assert.equal(new Date(recent.stage_at).toISOString(), seeded[ids.recent].toISOString());
});

// --- the rendered card, DB-free ----------------------------------------------

// esc, netLabel, STAGE and leads lifted out of web/index.html with the `new Function` loader
// (the earlierLine/waiting pattern of test/web-state-contact.test.mjs). The returned `set`
// installs the S the helpers and leads() read — the served vocabulary rides every S (the
// `channels` leg of GET /api/state, the four seed rows), and a caller passes `extra` to
// over-ride or drop it.
const CHANNELS = [
  { name: 'email', label: 'Email' },
  { name: 'linkedin', label: 'LinkedIn' },
  { name: 'reddit', label: 'Reddit' },
  { name: 'x', label: 'X' },
];

function loadLeads(src = indexHtml) {
  const pieces = [
    src.match(/^const esc = .*$/m)?.[0],
    src.match(/^const netLabel = .*$/m)?.[0],
    src.match(/^const STAGE = .*$/m)?.[0],
    src.match(/^let leadsChannel = .*$/m)?.[0],
    src.match(/^let leadsDue = .*$/m)?.[0],
    src.match(/^const DUE_OPTIONS = .*$/m)?.[0],
    src.match(/^const DUE_EMPTY = .*$/m)?.[0],
    src.match(/^function byDue\([\s\S]*?^\}$/m)?.[0],
    src.match(/^let peopleChannel = .*$/m)?.[0],
    src.match(/^function byChannel\(.*$/m)?.[0],
    src.match(/^function leads\(\) \{[\s\S]*?^\}$/m)?.[0],
  ];
  assert.ok(pieces.every(Boolean),
    'web/index.html must define esc, netLabel, STAGE, leadsChannel, leadsDue, DUE_OPTIONS, DUE_EMPTY, byDue, peopleChannel, byChannel and leads');
  return new Function('CHANNELS', `${pieces.join('\n')}\nlet S = null;\nreturn { set: (rows, extra = {}) => { S = { channels: CHANNELS, ...extra, leads: rows }; }, leads, byChannel, byDue };`)(CHANNELS);
}

// One served lead row — the leads leg's shape (`l.*` joined with the person's name, network,
// profile and headline, plus the database-computed days_in_stage). None of its text carries
// the word the asserts below forbid ("undefined"), so a dropped netLabel fallback cannot
// pass against the fixture's own text — the scout-124 rule.
const leadRow = over => ({
  id: 42, person: 'li:dana', stage: 'invited', stage_at: '2026-12-12T10:30:00.000Z',
  days_in_stage: 3, name: 'Dana Lead', network: 'linkedin',
  profile: 'https://linkedin.example/in/dana', headline: 'growth at a small shop',
  pain: null, next_step: null, ...over,
});

// The tag used to read the three-literal `const NET`, so an `email` or operator-added channel
// rendered "undefined" (scout-358). Now the words come from `S.channels` — the channels leg of
// GET /api/state — and the raw stored name is the fallback, never "undefined".
test('leads() words an email lead\'s network tag Email from the served vocabulary, and never undefined', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ network: 'email' })]);
  const html = leads();
  assert.match(html, /<span>Dana Lead · Email<\/span>/,
    'the tag reads the label the served channel row carries');
  assert.doesNotMatch(html, /undefined/,
    'no literal const NET ever worded this channel, so no tag can fall back to undefined');
});

test('leads() renders a channel the served vocabulary does not know as its raw name', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ network: 'mastodon' })]);
  const html = leads();
  assert.match(html, /<span>Dana Lead · mastodon<\/span>/,
    'the raw stored name is the fallback — a page loaded before the channel was added shows it');
  assert.doesNotMatch(html, /undefined/);
});

test('leads() renders with no served vocabulary at all: the raw name, and no crash', () => {
  const { set, leads } = loadLeads();
  set([leadRow()], { channels: undefined });
  const html = leads();
  assert.match(html, /<span>Dana Lead · linkedin<\/span>/,
    'S.channels absent (this suite\'s own old shape) renders the raw name');
  assert.doesNotMatch(html, /undefined/);
});

test('leads() escapes the served label on the way out — the site newly escapes it', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ name: 'Dana <b>Lead</b> & co', network: 'email' })], { channels: [{ name: 'email', label: '<b>E</b> & co' }] });
  const html = leads();
  assert.match(html, /<span>Dana &lt;b&gt;Lead&lt;\/b&gt; &amp; co · &lt;b&gt;E&lt;\/b&gt; &amp; co<\/span>/,
    'the label is served operator text and escapes with the name on this hand-built line');
  assert.doesNotMatch(html, /<b>/);
});

// --- days_until_due, the DB leg ------------------------------------------------

test('GET /api/state leads carry days_until_due on the database clock: +3 days -> 3, -2 days -> -2, no date -> null, and the date as YYYY-MM-DD text',
  { timeout: 30_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const res = await fetch(`${baseUrl}/api/state`, { signal: AbortSignal.timeout(5_000) });
  assert.equal(res.status, 200);
  const { leads } = JSON.parse(await res.text());
  const byId = Object.fromEntries(leads.map(l => [String(l.id), l]));
  const dbDate = async delta => (await sql(`select (current_date + $1::int)::text as d`, [delta]))[0].d;
  assert.strictEqual(byId[ids.dueIn].days_until_due, 3);
  assert.strictEqual(byId[ids.dueIn].deferred_until, await dbDate(3));
  assert.strictEqual(byId[ids.dueOver].days_until_due, -2);
  assert.strictEqual(byId[ids.dueOver].deferred_until, await dbDate(-2));
  assert.strictEqual(byId[ids.dueNull].days_until_due, null);
  assert.strictEqual(byId[ids.dueNull].deferred_until, null);
  // a non-deferred lead has no return date, hence no days_until_due
  assert.strictEqual(byId[ids.old].days_until_due, null);
  assert.strictEqual(byId[ids.old].deferred_until, null);
  for (const l of [byId[ids.dueIn], byId[ids.dueOver]]) {
    assert.match(l.deferred_until, /^\d{4}-\d{2}-\d{2}$/, 'DATE arrives as plain YYYY-MM-DD text');
    assert.equal(typeof l.days_until_due, 'number', 'int, not a string');
  }
});

// --- the "Due back" line, DB-free ----------------------------------------------

test('leads() words the deferred stage and a Due back line from the served days_until_due: in N d / today / N d overdue', () => {
  const { set, leads } = loadLeads();
  const cases = [
    [3, /<b>Due back:<\/b> 2026-12-19 \(in 3 d\)/],
    [0, /<b>Due back:<\/b> 2026-12-19 \(today\)/],
    [-2, /<b>Due back:<\/b> 2026-12-19 \(2 d overdue\)/],
  ];
  for (const [n, re] of cases) {
    set([leadRow({ stage: 'deferred', deferred_until: '2026-12-19', days_until_due: n })]);
    const html = leads();
    assert.match(html, re);
    assert.match(html, /<span class="tag">deferred \(comes back on a date\)<\/span>/);
    assert.doesNotMatch(html, /undefined/);
  }
});

test('leads() renders no Due back line when deferred_until is null, and escapes the served date', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ stage: 'deferred', deferred_until: null, days_until_due: null }), leadRow({ id: 43 })]);
  const none = leads();
  assert.doesNotMatch(none, /Due back/);
  assert.doesNotMatch(none, /undefined/);
  set([leadRow({ stage: 'deferred', deferred_until: '<i>x</i>', days_until_due: 1 })]);
  const esced = leads();
  assert.match(esced, /&lt;i&gt;x&lt;\/i&gt;/);
  assert.doesNotMatch(esced, /<i>/);
});

// --- channels ("Reached on"), the DB leg -----------------------------------------

test('GET /api/state leads carry channels: network plus every contact point in any status, distinct and sorted, one row per lead',
  { timeout: 30_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const res = await fetch(`${baseUrl}/api/state`, { signal: AbortSignal.timeout(5_000) });
  assert.equal(res.status, 200);
  const { leads } = JSON.parse(await res.text());
  const byId = Object.fromEntries(leads.map(l => [String(l.id), l]));
  assert.deepEqual(byId[ids.multi].channels, ['email', 'linkedin', 'x'],
    'linkedin (network) + active email + bounced x + duplicate email -> distinct, sorted, status ignored');
  assert.deepEqual(byId[ids.single].channels, ['linkedin'], 'only the backfilled point -> just linkedin');
  assert.deepEqual(byId[ids.old].channels, ['linkedin'], 'no contact point at all -> the network alone');
  assert.equal(leads.length, baseline.length, 'every lead is still returned');
  assert.equal(new Set(leads.map(l => String(l.id))).size, leads.length, 'one row per lead: no fan-out');
});

// --- the "Reached on" line, DB-free --------------------------------------------

test('leads() words a Reached on line from the served channels when the person has more than one', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ channels: ['email', 'linkedin', 'x'] })]);
  const html = leads();
  assert.match(html, /<div class="facts"><b>Reached on:<\/b> Email, LinkedIn, X<\/div>/);
  assert.match(html, /<span>Dana Lead · LinkedIn<\/span>/, 'the existing name · network span is kept');
  assert.doesNotMatch(html, /undefined/);
});

test('leads() renders an unknown channel in the Reached on line as its raw name', () => {
  const { set, leads } = loadLeads();
  set([leadRow({ channels: ['linkedin', 'mastodon'] })]);
  const html = leads();
  assert.match(html, /<b>Reached on:<\/b> LinkedIn, mastodon<\/div>/);
  assert.doesNotMatch(html, /undefined/);
});

test('leads() renders no Reached on line for a single channel, an empty channels, or no channels key', () => {
  const { set, leads } = loadLeads();
  for (const channels of [['linkedin'], [], undefined, null]) {
    set([leadRow({ channels })]);
    const html = leads();
    assert.doesNotMatch(html, /Reached on/);
    assert.doesNotMatch(html, /undefined/);
  }
});

// --- the «reached on» select (scout-444) --------------------------------------------------

const withChannel = (value, name = 'leadsChannel') => indexHtml.replace(`let ${name} = '';`, `let ${name} = '${value}';`);
const leadIds = html => [...html.matchAll(/<span>(L\d)\b/g)].map(m => m[1]);
// Names L1..L3 carry the lead's identity into the card's meta line.
const pickRows = [
  leadRow({ id: 1, name: 'L1 Dana', network: 'linkedin', channels: ['linkedin', 'email'] }),
  leadRow({ id: 2, name: 'L2 Eli', network: 'x', channels: ['x'] }),
  leadRow({ id: 3, name: 'L3 Fay', network: 'linkedin', channels: ['linkedin'] }),
];

test('a lead filed on linkedin that holds an email contact point shows under both email and linkedin', () => {
  const { byChannel } = loadLeads();
  assert.deepEqual(byChannel(pickRows, 'email').map(l => l.id), [1]);
  assert.deepEqual(byChannel(pickRows, 'linkedin').map(l => l.id), [1, 3]);
  const heldOnly = { ...pickRows[1], channels: ['x', 'email'] };
  assert.deepEqual(byChannel([heldOnly], 'email').map(l => l.id), [2], 'a contact point alone is enough');
  assert.deepEqual(byChannel([{ ...pickRows[1], channels: undefined }], 'x'), [], 'a row without the key does not throw');
});

test('an empty selection keeps every lead and says N of N', () => {
  const { byChannel, set, leads } = loadLeads();
  assert.deepEqual(byChannel(pickRows, '').map(l => l.id), [1, 2, 3]);
  set(pickRows);
  const html = leads();
  assert.deepEqual(leadIds(html), ['L1', 'L2', 'L3']);
  assert.match(html, /<span class="meta">3 of 3<\/span>/);
  assert.match(html, /<select onchange="leadsChannel=this\.value;render\(\)">/);
  const opts = [...html.split('<label>due back')[0].matchAll(/<option value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(m => [m[1], m[2]]);
  assert.deepEqual(opts, [['', 'all channels'], ['email', 'Email'], ['linkedin', 'LinkedIn'], ['reddit', 'Reddit'], ['x', 'X']]);
});

test('a chosen channel narrows the cards and the count', () => {
  const { set, leads } = loadLeads(withChannel('email'));
  set(pickRows);
  const html = leads();
  assert.deepEqual(leadIds(html), ['L1']);
  assert.match(html, /<span class="meta">1 of 3<\/span>/);
  assert.match(html, /<option value="email" selected>/);
});

test('an unknown selection reads as all channels', () => {
  for (const value of ['fax', 'mastodon']) {
    const { set, leads } = loadLeads(withChannel(value));
    set(pickRows);
    const html = leads();
    assert.deepEqual(leadIds(html), ['L1', 'L2', 'L3']);
    assert.match(html, /3 of 3/);
  }
  const { set, leads } = loadLeads(withChannel('email'));
  set(pickRows, { channels: undefined });
  assert.match(leads(), /3 of 3/, 'with no served vocabulary every selection reads as all');
});

test('a selection with no leads renders a short empty line, not a blank page', () => {
  const { set, leads } = loadLeads(withChannel('reddit'));
  set(pickRows);
  const html = leads();
  assert.match(html, /<div class="empty">No leads reached on Reddit\.<\/div>/);
  assert.match(html, /0 of 3/);
  assert.deepEqual(leadIds(html), []);
});

test('an empty S.leads keeps the original empty state and no select', () => {
  const { set, leads } = loadLeads(withChannel('email'));
  set([]);
  const html = leads();
  assert.match(html, /No leads yet\./);
  assert.doesNotMatch(html, /<select/);
});

test('the Leads selection is independent of the People selection', () => {
  const { set, leads } = loadLeads(withChannel('email', 'peopleChannel'));
  set(pickRows);
  assert.deepEqual(leadIds(leads()), ['L1', 'L2', 'L3'], 'peopleChannel does not narrow leads');
  const both = loadLeads(withChannel('x'));
  both.set(pickRows);
  assert.deepEqual(leadIds(both.leads()), ['L2'], 'leadsChannel alone narrows');
});

test('option labels are escaped', () => {
  const { set, leads } = loadLeads();
  set(pickRows, { channels: [{ name: 'x', label: '<b>X</b> & "co"' }] });
  const html = leads();
  assert.doesNotMatch(html, /<b>X<\/b>/);
  assert.match(html, /&lt;b&gt;X&lt;\/b&gt; &amp; &quot;co&quot;/);
});

// --- the «due back» select (scout-448) ----------------------------------------------------

const withDue = (value, base = indexHtml) => base.replace(`let leadsDue = '';`, `let leadsDue = '${value}';`);
// One lead per bucket; the name L<n> carries identity into the card's meta line. Dates are served
// text and never read by the predicate, only the served days_until_due is.
const dueRows = [
  leadRow({ id: 1, name: 'L1 over3', network: 'linkedin', channels: ['linkedin', 'email'], stage: 'deferred', deferred_until: '2026-12-09', days_until_due: -3 }),
  leadRow({ id: 2, name: 'L2 today', network: 'x', channels: ['x'], stage: 'deferred', deferred_until: '2026-12-12', days_until_due: 0 }),
  leadRow({ id: 3, name: 'L3 in5', network: 'linkedin', channels: ['linkedin'], stage: 'deferred', deferred_until: '2026-12-17', days_until_due: 5 }),
  leadRow({ id: 4, name: 'L4 in30', network: 'x', channels: ['x'], stage: 'deferred', deferred_until: '2026-01-11', days_until_due: 30 }),
  leadRow({ id: 5, name: 'L5 in31', network: 'linkedin', channels: ['linkedin'], stage: 'deferred', deferred_until: '2026-01-12', days_until_due: 31 }),
  leadRow({ id: 6, name: 'L6 nodate', network: 'x', channels: ['x'], stage: 'deferred', deferred_until: null, days_until_due: null }),
  leadRow({ id: 7, name: 'L7 invited', network: 'linkedin', channels: ['linkedin'], stage: 'invited', deferred_until: null, days_until_due: null }),
];
const idsOf = rows => rows.map(l => l.id);

test('every due-back option keeps exactly its bucket', () => {
  const { byDue } = loadLeads();
  assert.deepEqual(idsOf(byDue(dueRows, 'due')), [1, 2]);
  assert.deepEqual(idsOf(byDue(dueRows, 'soon')), [3, 4]);
  assert.deepEqual(idsOf(byDue(dueRows, 'later')), [5]);
  assert.deepEqual(idsOf(byDue(dueRows, 'nodate')), [6], 'a non-deferred lead with no date is not "deferred, no date"');
  assert.deepEqual(idsOf(byDue(dueRows, '')), [1, 2, 3, 4, 5, 6, 7]);
});

test('the bucket boundaries 0 / 1 / 30 / 31 land in the Django DueBackFilter buckets', () => {
  const { byDue } = loadLeads();
  const at = n => [leadRow({ stage: 'deferred', deferred_until: '2026-12-31', days_until_due: n })];
  const bucketOf = n => ['due', 'soon', 'later'].filter(m => byDue(at(n), m).length);
  assert.deepEqual(bucketOf(-1), ['due']);
  assert.deepEqual(bucketOf(0), ['due'], 'today is due');
  assert.deepEqual(bucketOf(1), ['soon'], 'tomorrow is the first day of the 30-day window');
  assert.deepEqual(bucketOf(30), ['soon'], 'day 30 is still in the window');
  assert.deepEqual(bucketOf(31), ['later']);
  assert.deepEqual(byDue([leadRow({ stage: 'deferred', days_until_due: null, deferred_until: '2026-12-31' })], 'due'), [],
    'an unserved days_until_due is in no dated bucket');
});

test('the due select ANDs with the channel select', () => {
  const { set, leads } = loadLeads(withDue('due', withChannel('x')));
  set(dueRows);
  const html = leads();
  assert.deepEqual(html.match(/<span>(L\d)\b/g).map(x => x.slice(6)), ['L2'], 'x AND due: only L2');
  assert.match(html, /<span class="meta">1 of 7<\/span>/);
  const only = loadLeads(withDue('due'));
  only.set(dueRows);
  assert.match(only.leads(), /<span class="meta">2 of 7<\/span>/, 'due alone is not narrowed by the channel select');
});

test('the due select renders its options and marks the chosen one', () => {
  const { set, leads } = loadLeads(withDue('soon'));
  set(dueRows);
  const html = leads();
  assert.match(html, /<label>due back <select onchange="leadsDue=this\.value;render\(\)">/);
  const opts = [...html.split('<label>due back')[1].matchAll(/<option value="([^"]*)"([^>]*)>([\s\S]*?)<\/option>/g)]
    .map(m => [m[1], m[3], /selected/.test(m[2])]);
  assert.deepEqual(opts, [['', 'all leads', false], ['due', 'due today or overdue', false], ['soon', 'due in the next 30 days', true],
    ['later', 'later', false], ['nodate', 'deferred, no date', false]]);
  assert.match(html, /<span class="meta">2 of 7<\/span>/);
});

test('an unknown due-back value reads as all leads', () => {
  for (const value of ['overdue', 'constructor', '__proto__']) {
    const { set, leads } = loadLeads(withDue(value));
    set(dueRows);
    const html = leads();
    assert.match(html, /<span class="meta">7 of 7<\/span>/, value);
    assert.match(html, /<option value="" selected>all leads/);
  }
  assert.deepEqual(idsOf(loadLeads().byDue(dueRows, 'toString')), [1, 2, 3, 4, 5, 6, 7]);
});

test('a due-back selection with no leads renders a due-specific empty line', () => {
  const { set, leads } = loadLeads(withDue('later'));
  set(dueRows.filter(l => l.id !== 5));
  const html = leads();
  assert.match(html, /<div class="empty">No leads are due back later than 30 days\.<\/div>/);
  assert.match(html, /0 of 6/);
  const both = loadLeads(withDue('due', withChannel('reddit')));
  both.set(dueRows);
  assert.match(both.leads(), /<div class="empty">No leads are due today or overdue that are reached on Reddit\.<\/div>/);
});

test('the due select starts at all leads and the page declares it', () => {
  assert.match(indexHtml, /^let leadsDue = '';/m);
});
