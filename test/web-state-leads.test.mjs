// Pins the leads leg of GET /api/state in web/server.mjs: every lead row carries `stage_at`
// and `days_in_stage`, the whole days since the lead reached its current stage, counted on
// the DATABASE clock (`now()` in the SQL), never the page's. The Leads tab renders both.
//
//   3 days 5 hours in stage -> 3        23 hours in stage -> 0   (floor, not round)
//
// The same boundary test/soc-leads.test.mjs and test/soc-dossier.test.mjs pin for their
// surfaces. There is no render-level pin: no test in this repo asserts page HTML.
//
// Needs a real Postgres (scratch database, TEST_DATABASE_URL then the usual local DSNs);
// skips honestly without one, like test/web-approval-gate.test.mjs. Not hosted in
// test/web-server.test.mjs, which is DB-free by design.
//
// Run: npm test   (or: node --test test/)
import test, { before, after, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const serverPath = path.join(repoRoot, 'web', 'server.mjs');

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

const ids = {};         // 'old' / 'recent' -> lead id, filled by before()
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
