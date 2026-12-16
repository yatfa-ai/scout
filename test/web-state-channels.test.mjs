// Pins the `channels` leg of GET /api/state in web/server.mjs (scout-358, channels slice 4):
// the vocabulary the waiting, leads, inbound and templates panes word their network tags with.
// Before this leg the Node screen spelled its networks in a three-literal `const NET`
// (web/index.html), so an `email` or operator-added channel rendered "undefined" on every
// card, lead and template it rode. The leg is one read-only select — `select name, label from
// channels order by name` — and no route is added: the parity surface stays exactly the seven
// API endpoints plus GET / (knowledge scout-2), pinned here by the 404 probe.
//
// The channels table's own contract (the four seeds, the FKs, the upgrade path, the restore
// half) is pinned in test/channels.test.mjs; this file only pins what GET /api/state serves,
// against the operator's documented write path — a channel is a row, `insert into channels`.
//
// Needs a real Postgres (scratch database, TEST_DATABASE_URL then the usual local DSNs);
// skips honestly without one, like test/web-state-inbound.test.mjs, whose harness this
// mirrors. The render-side pins (a label worded, a raw-name fallback, `S.channels` absent)
// live in the four web-state-* render suites (contact, leads, inbound, templates), DB-free.
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const serverPath = path.join(repoRoot, 'web', 'server.mjs');

const SCRATCH_DB = `scout_web_state_channels_test_${process.pid}`;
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

// The one channel the OLD screen could not word (it was never in the three literals), inserted
// the only way an operator adds one: as a row. The label carries none of this file's own words.
const CUSTOM = { name: 'mastodon', label: 'Mastodon' };

// --- harness (test/web-state-inbound.test.mjs's) ------------------------------

function connectOnce(connectionString) {
  const c = new pg.Client({ connectionString });
  return c.connect().then(() => c).catch(e => { c.end().catch(() => {}); throw e; });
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

const request = async (method, url, body) => {
  const res = await fetch(`${baseUrl}${url}`, {
    method,
    headers: body ? { 'Content-Type': 'application/json' } : undefined,
    body: body ? JSON.stringify(body) : undefined,
    signal: AbortSignal.timeout(5_000),
  });
  return { status: res.status, text: await res.text(), contentType: res.headers.get('content-type') || '' };
};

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

  // The operator's own write path: a channel is a row. Nothing in the app creates one.
  await sql(`insert into channels (name, label) values ($1, $2)`, [CUSTOM.name, CUSTOM.label]);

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — channels state-leg checks skipped';

// --- the payload ------------------------------------------------------------

test('GET /api/state serves the channels vocabulary: the four seeds plus the operator-added row, ordered by name',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { channels } = await request('GET', '/api/state').then(r => JSON.parse(r.text));
    // Names are CHECK-constrained lowercase tokens (`^[a-z][a-z0-9_-]*$`), so `order by name`
    // is the same sequence under any collation, custom row and all.
    assert.deepEqual(channels.map(c => c.name),
      ['email', 'linkedin', CUSTOM.name, 'reddit', 'x'],
      'the leg serves the whole table ordered by name — the seeds AND the row the screen\'s old three literals never knew');
    assert.deepEqual(channels.find(c => c.name === 'email'), { name: 'email', label: 'Email' },
      'the channel the old screen rendered as "undefined" words itself with its own label');
    assert.deepEqual(channels.find(c => c.name === CUSTOM.name), CUSTOM,
      'an operator-added channel is served with the label its row carries');
    assert.deepEqual(Object.keys(channels[0]).sort(), ['label', 'name'],
      'the leg serves exactly name and label — no created_at noise');
  });

test('the channels leg is read-only: a second state call serves the same vocabulary and the table is unchanged',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const first = await request('GET', '/api/state').then(r => JSON.parse(r.text).channels);
    const second = await request('GET', '/api/state').then(r => JSON.parse(r.text).channels);
    assert.deepEqual(second, first, 'serving the leg never writes');
  });

test('no channels route exists: the parity surface stays the seven API endpoints, unknown route answers the 404 envelope',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const r = await request('GET', '/api/channels');
    assert.equal(r.status, 404, 'adding a route would widen the parity surface the screen is pinned to');
    assert.deepEqual(JSON.parse(r.text), { error: 'no such route' });
  });
