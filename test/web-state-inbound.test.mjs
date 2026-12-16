// Pins the «In reply to» line of the web screen's replies pane (the `inbound` tab) and the
// served field behind it. GET /api/state's inbound leg (web/server.mjs) now words WHAT EACH
// REPLY ANSWERS as the parent interaction's own label — `{ts} {network} {direction}/{kind}`,
// `Interactions.__str__` verbatim — joined server-side, and web/index.html's inbound() renders
// it as a conditional `.contact` line under the meta row. This is the pane-parallel of the
// admin's read-only *in reply to* column (web-django/social/admin.py:
// `InteractionsAdmin.in_reply_to_name`, slice scout-326), and the words are ONE vocabulary
// across console, admin and web: the parent's own `__str__` string, minted once in SQL and
// never re-spelled in JS.
//
// WHY the join lives in web/server.mjs: the inbound leg filters `direction = 'in'`, and a
// reply's parent is an OUT row (`soc inbound --reply-to/--draft` resolves to the
// out-interaction's id), so the parent can never be in `S.inbound` — a client-side lookup over
// the served rows is impossible by construction, and only this query can resolve
// `in_reply_to` (which rides every row of `i.*`) to the row it names. `ts`, `network`,
// `direction` and `kind` are all NOT NULL on `interactions` (schema.sql), so the SQL
// concatenation is NULL iff the left join misses: the honest null for a reply that threads to
// nothing, exactly the rows the admin's column leaves empty, and NULL labels never render
// (`inReplyLine` shows nothing, like `earlierLine`). The `mail/` tree's `in_reply_to` matches
// are the email add-on's own Message-ID threading seam (mail/scout_mail/threads.py) — a
// different mechanism from the outreach ledger's interaction threading, touched by neither
// this slice nor these pins.
//
// NAMED MUTANTS, each observable through a named assert below:
//   * the parent join dropped            -> the served-label pin fails (in_reply_to_name reads
//                                            null, the threaded card renders no line);
//   * the label composed from the WRONG SIDE (the reply's own ts/network/direction/kind) or
//     diverging from `__str__` (the `/` between direction and kind dropped)
//                                        -> the exact-string pin fails: the fixture seeds the
//                                            reply with a ts, a direction and a kind that all
//                                            differ from the parent's, so no wrong-side
//                                            composition can satisfy it;
//   * the RAW id rendered instead of the joined label (`i.in_reply_to` read as the label)
//                                        -> the exact-string pin fails (the id is not the
//                                            label);
//   * the null guard dropped in inReplyLine -> the unlinked card renders «In reply to: null»,
//                                            caught by the no-line assert on that card;
//   * either left join turned INNER       -> the count pin fails: the unlinked reply (no
//                                            parent) and the unlinked reply's missing person
//                                            would drop rows the pane must still show.
//
// ⚠️ The fixture seeds none of the line's own words — *In reply to* — into a person's name,
// a text or a note (the scout-124 rule), so the no-line absence claims cannot pass against the
// fixture's own text. The parent is seeded as a real OUT row, so the join is proven
// server-side, against a row the leg itself never serves.
//
// The label pin is an EXACT-STRING pin against the parent's stored ts verbatim — string
// equality, never an ordering or collation claim (ts is free text and this slice reads it
// back, it does not sort it).
//
// Needs a real Postgres (DSN order: TEST_DATABASE_URL, then the usual local ones); with none
// these tests skip honestly, like test/web-state-contact.test.mjs, whose harness this mirrors.
// The client helpers are pinned DB-free, lifted out of web/index.html with that suite's
// `new Function` loader (its earlierLine/waiting pattern).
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

const SCRATCH_DB = `scout_web_inbound_test_${process.pid}`;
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

// The parent OUT interaction and the label its own `__str__` words. The reply's ts, direction
// and kind all differ from the parent's (see the fixture below), so a label composed from the
// wrong side of the join cannot satisfy the exact-string pin.
const PARENT = { id: 'int-parent-1', ts: '2026-12-10 09:15', network: 'linkedin', direction: 'out', kind: 'comment' };
const PARENT_LABEL = `${PARENT.ts} ${PARENT.network} ${PARENT.direction}/${PARENT.kind}`;

// --- harness (test/web-state-contact.test.mjs's, minus the POST round-trip) ----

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

// One person the threaded reply is from. The name carries none of the line's own words.
const NADIA = ['li:nadia', 'Nadia', 'linkedin'];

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

  await sql(`insert into people (id, name, network) values ($1, $2, $3)`, NADIA);

  // The parent: a real OUT row (`soc sent` writes exactly this shape — direction 'out', a
  // post_url, the person). The leg's `direction = 'in'` filter must keep it OUT of the served
  // rows while the join still resolves it; that is what the served pins below check.
  await sql(
    `insert into interactions (id, ts, network, direction, kind, person, post_url, text)
     values ($1, $2, $3, $4, $5, $6, $7, $8)`,
    [PARENT.id, PARENT.ts, PARENT.network, PARENT.direction, PARENT.kind, NADIA[0],
     'https://linkedin.example/p/parent', 'our comment on the post']);

  // The threaded reply: an IN row naming the parent, seeded AFTER it (a real reply is written
  // after what it answers, and the leg's newest-first order must not be needed for the label
  // pin to hold). Its ts, direction and kind all differ from the parent's — a wrong-side
  // composition of the label fails the exact-string pin, whatever this database collates.
  await sql(
    `insert into interactions (id, ts, network, direction, kind, person, post_url, in_reply_to, text)
     values ($1, $2, $3, $4, $5, $6, $7, $8, $9)`,
    ['int-reply-1', '2026-12-12 10:30', 'linkedin', 'in', 'comment', NADIA[0],
     'https://linkedin.example/p/parent', PARENT.id, 'glad this helped']);

  // The unlinked reply: an IN row that threads to nothing and names nobody — the rows the
  // admin's column leaves empty, and the card that must render no line at all.
  await sql(
    `insert into interactions (id, ts, network, direction, kind, text)
     values ($1, $2, $3, $4, $5, $6)`,
    ['int-reply-2', '2026-12-12 11:00', 'x', 'in', 'comment', 'first time reading the thread']);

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — inbound in-reply-to checks skipped';

// --- the payload ------------------------------------------------------------

test('the inbound leg serves what each reply answers as the parent\'s own label, and still keeps the rows it always served',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { inbound } = await getState();
    // The leg is exactly the seeded IN rows: the OUT parent stays out (`direction = 'in'`) and
    // the unlinked reply stays in — an inner join on either join would drop it and this count
    // would fail.
    assert.deepEqual(inbound.map(r => r.id), ['int-reply-2', 'int-reply-1'],
      'the leg keeps `order by i.ts desc` (both stamps share one digit format, so this is the served order under any collation) and serves exactly the IN rows');
    const byId = new Map(inbound.map(r => [r.id, r]));

    // The threaded reply: the label is the parent's own `__str__` string, EXACTLY — the same
    // words the admin's *in reply to* column renders, byte for byte, the parent's stored ts
    // verbatim. A wrong-side composition (the reply's ts/direction/kind), a dropped `/` or the
    // raw `in_reply_to` id all fail this equality.
    const threaded = byId.get('int-reply-1');
    assert.equal(threaded.in_reply_to_name, PARENT_LABEL,
      `in_reply_to_name must be the parent's own label, got ${JSON.stringify(threaded)}`);
    assert.equal(threaded.in_reply_to, PARENT.id, '`i.*` still carries the raw link');
    assert.equal(threaded.person_name, NADIA[1], 'the person join still names who wrote it');

    // The unlinked reply: the honest null — the left join misses, and NULL is what the leg
    // serves, exactly the rows the admin's column leaves empty.
    const unlinked = byId.get('int-reply-2');
    assert.equal(unlinked.in_reply_to_name, null,
      `a reply that threads to nothing serves null, got ${JSON.stringify(unlinked)}`);
    assert.equal(unlinked.in_reply_to, null);
  });

// --- the client helpers, DB-free --------------------------------------------

// esc, netLabel, inReplyLine and inbound lifted out of web/index.html with the suite's new Function
// loader. The returned `set` installs the S the helpers and inbound() read — the served
// vocabulary rides every S (the `channels` leg of GET /api/state, the four seed rows), and a
// caller passes `extra` to over-ride or drop it.
const CHANNELS = [
  { name: 'email', label: 'Email' },
  { name: 'linkedin', label: 'LinkedIn' },
  { name: 'reddit', label: 'Reddit' },
  { name: 'x', label: 'X' },
];

function loadInbound() {
  const pieces = [
    indexHtml.match(/^const esc = .*$/m)?.[0],
    indexHtml.match(/^const netLabel = .*$/m)?.[0],
    indexHtml.match(/^function inReplyLine\(i\) \{[\s\S]*?^\}$/m)?.[0],
    indexHtml.match(/^function inbound\(\) \{[\s\S]*?^\}$/m)?.[0],
  ];
  assert.ok(pieces.every(Boolean),
    'web/index.html must define esc, netLabel, inReplyLine and inbound');
  return new Function('CHANNELS', `${pieces.join('\n')}\nlet S = null;\nreturn { set: (rows, extra = {}) => { S = { channels: CHANNELS, ...extra, inbound: rows }; }, inReplyLine, inbound };`)(CHANNELS);
}

test('inReplyLine() words the served label with the In reply to prefix and shows nothing for a null',
  () => {
    const { inReplyLine } = loadInbound();
    assert.equal(inReplyLine({ in_reply_to_name: PARENT_LABEL }),
      `In reply to: ${PARENT_LABEL}`);
    assert.equal(inReplyLine({ in_reply_to_name: null }), null,
      'a reply that threads to nothing says nothing');
    assert.equal(inReplyLine({ in_reply_to_name: '' }), null);
    assert.equal(inReplyLine({}), null, 'no served field at all: nothing either');
  });

test('inReplyLine() escapes the served label', () => {
  const { inReplyLine } = loadInbound();
  const s = inReplyLine({ in_reply_to_name: '<b>A</b> & co' });
  assert.match(s, /In reply to: &lt;b&gt;A&lt;\/b&gt; &amp; co/);
  assert.doesNotMatch(s, /<b>/);
});

// --- the rendered card -------------------------------------------------------

// The client fixture mirrors the served shape: a threaded reply and an unlinked one, neither
// carrying any of the line's own words in its text.
const threadedRow = {
  id: 'int-reply-1', network: 'linkedin', person_name: 'Nadia', person: 'li:nadia',
  ts: '2026-12-12 10:30', post_url: 'https://linkedin.example/p/parent',
  in_reply_to: PARENT.id, in_reply_to_name: PARENT_LABEL, text: 'glad this helped',
};
const unlinkedRow = {
  id: 'int-reply-2', network: 'x', person_name: null, person: null,
  ts: '2026-12-12 11:00', post_url: null,
  in_reply_to: null, in_reply_to_name: null, text: 'first time reading the thread',
};

test('inbound() renders «In reply to: <label>» between the meta row and the text on a threaded reply',
  () => {
    const { set, inbound } = loadInbound();
    set([threadedRow]);
    const html = inbound();
    assert.match(html,
      /<div class="contact">In reply to: 2026-12-10 09:15 linkedin out\/comment<\/div>/,
      'the line is the parent\'s own label under the In reply to prefix, exactly as served');
    const metaAt = html.indexOf('<div class="meta"');
    const lineAt = html.indexOf('<div class="contact">In reply to:');
    const preAt = html.indexOf('<pre class="text">');
    assert.ok(metaAt !== -1 && lineAt > metaAt && lineAt < preAt,
      'the line sits between the meta row and the text — the waiting card\'s contact slot');
    assert.match(html, /<a href="https:\/\/linkedin\.example\/p\/parent"[^>]*>thread<\/a>/,
      'the meta row\'s thread link is unchanged');
    assert.match(html, /<pre class="text">glad this helped<\/pre>/);
    assert.equal(html.match(/In reply to:/g).length, 1, 'the line renders once per card');
  });

test('inbound() renders no line on a reply that threads to nothing', () => {
  const { set, inbound } = loadInbound();
  set([unlinkedRow]);
  const html = inbound();
  assert.doesNotMatch(html, /In reply to/,
    'the null guard dropped in inReplyLine would render «In reply to: null» here');
  assert.doesNotMatch(html, /class="contact"/, 'and no empty line element either');
  assert.match(html, /<pre class="text">first time reading the thread<\/pre>/,
    'the reply itself still renders');
});

test('inbound() escapes the label on the way out', () => {
  const { set, inbound } = loadInbound();
  set([{ ...threadedRow, in_reply_to_name: '<b>A</b> & co' }]);
  const html = inbound();
  assert.match(html, /<div class="contact">In reply to: &lt;b&gt;A&lt;\/b&gt; &amp; co<\/div>/);
  assert.doesNotMatch(html, /<b>/);
});

// --- the network tag, worded from the served vocabulary -----------------------

// The tag used to read the three-literal `const NET`, so an `email` or operator-added channel
// rendered "undefined" (scout-358). Now the words come from `S.channels` — the channels leg of
// GET /api/state — and the raw stored name is the fallback, never "undefined".
test('inbound() words an email reply\'s network tag Email from the served vocabulary, and never undefined', () => {
  const { set, inbound } = loadInbound();
  set([{ ...threadedRow, network: 'email' }]);
  const html = inbound();
  assert.match(html, /<span class="tag">Email<\/span>/,
    'the tag reads the label the served channel row carries');
  assert.doesNotMatch(html, /undefined/,
    'no literal const NET ever worded this channel, so no tag can fall back to undefined');
});

test('inbound() renders a channel the served vocabulary does not know as its raw name', () => {
  const { set, inbound } = loadInbound();
  set([{ ...threadedRow, network: 'mastodon' }]);
  const html = inbound();
  assert.match(html, /<span class="tag">mastodon<\/span>/,
    'the raw stored name is the fallback — a page loaded before the channel was added shows it');
  assert.doesNotMatch(html, /undefined/);
});

test('inbound() renders with no served vocabulary at all: the raw name, and no crash', () => {
  const { set, inbound } = loadInbound();
  set([threadedRow], { channels: undefined });
  const html = inbound();
  assert.match(html, /<span class="tag">linkedin<\/span>/,
    'S.channels absent (this suite\'s own old shape) renders the raw name');
  assert.doesNotMatch(html, /undefined/);
});
