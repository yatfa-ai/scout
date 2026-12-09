// Pins the campaign write path of `soc add` (bin/soc.mjs#commands.add): a draft can be
// filed into a campaign with --campaign <id>, a draft filed without it keeps a NULL
// campaign_id, and an id no campaign has is refused by the foreign key rather than stored.
//
// Why this flag is load-bearing rather than a convenience: `drafts.campaign_id` has
// exactly one writer that an operator can reach. `DraftsAdmin` (web-django/social/admin.py)
// declares has_add_permission, has_change_permission and has_delete_permission all
// returning False, `social/queue.py` writes only status/approved_at, body and
// skip_reason, and web/server.mjs's four routes write the same columns — so without this
// flag no surface in the project could put a campaign on a draft and the column would be
// inert. `git grep -n "insert into drafts"` finds this INSERT and bin/import.mjs's
// restore leg, and nothing else; no UPDATE anywhere touches the column.
//
// Runner — built-in node:test, no extra dependencies (the convention of
// test/soc-cli.test.mjs and test/soc-add-status-guard.test.mjs).
//
// Two kinds of test, the split test/soc-add-status-guard.test.mjs draws: discoverability
// is a claim about the help text and needs no database; what a created row stores, and
// that a refused insert leaves nothing behind, are claims about rows and need a real
// Postgres. DSN search order is TEST_DATABASE_URL, then the usual local ones; with no
// live Postgres the row checks are skipped honestly.
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

// --- discoverability: no database -----------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' };

test('help names --campaign on the add line, so the only way to file a draft into a campaign is discoverable', () => {
  const r = spawnSync(process.execPath, [socPath], { env: DUMMY_ENV, timeout: 10_000 });
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').find(l => l.trim().startsWith('add '));
  assert.ok(line, 'help should carry an add line');
  assert.ok(line.includes('--campaign'), `the add help line should name --campaign: ${line}`);
});

test('the usage comment above commands.add names --campaign too, so the source agrees with the help', () => {
  const source = fs.readFileSync(socPath, 'utf8');
  const line = source.split('\n').find(l => l.trim().startsWith('// soc add '));
  assert.ok(line, 'commands.add should keep its usage comment');
  assert.ok(line.includes('--campaign'), `the add usage comment should name --campaign: ${line}`);
});

// --- what gets stored: real Postgres --------------------------------------

const SCRATCH_DB = `scout_soc_add_campaign_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database
let campaignId = null;  // the one campaign the drafts below name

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

// stdout and stderr are kept apart: `soc` prints the created row on stdout and its
// failures on stderr, and which stream a message goes to is part of the contract.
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

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

const draftCount = async () => Number((await sql('select count(*)::int as n from drafts'))[0].n);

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

  // A campaign is created on the ops surface (the Django admin), not by this CLI, so the
  // fixture row is inserted the way that surface does: name and purpose, status defaulted.
  campaignId = (await sql(
    `insert into campaigns (name, purpose) values ('Design partners, December', 'find teams that live in approvals') returning id`
  ))[0].id;
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';

test('add --campaign files the draft into that campaign, and says so on stdout', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', 'in a campaign', '--campaign', String(campaignId)]);
  assert.equal(r.code, 0, `soc add failed:\n${r.output}`);

  const created = JSON.parse(r.stdout);
  assert.equal(String(created.campaign_id), String(campaignId),
    'the created row should report the campaign it was filed into');

  const row = (await sql('select campaign_id, status from drafts where id = $1', [Number(created.id)]))[0];
  assert.equal(String(row.campaign_id), String(campaignId),
    'the stored campaign_id should be the campaign, not just the printed one');
  assert.equal(row.status, 'waiting', 'the campaign must not disturb the creation status');
});

test('add without --campaign stores NULL, so every draft written before campaigns existed still reads the same', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['add', '--network', 'linkedin', '--kind', 'post', '--body', 'no campaign']);
  assert.equal(r.code, 0, `soc add failed:\n${r.output}`);

  const created = JSON.parse(r.stdout);
  assert.equal(created.campaign_id, null, 'an absent flag is no campaign, not an empty string');
  const row = (await sql('select campaign_id from drafts where id = $1', [Number(created.id)]))[0];
  assert.equal(row.campaign_id, null, 'the column is nullable with no default: adoption, not replacement');
});

test('add --campaign with an id no campaign has is refused by the foreign key and writes no row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const absent = Number(campaignId) + 100_000;
  const before = await draftCount();

  const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', 'into nothing', '--campaign', String(absent)]);

  assert.equal(r.code, 1, `the insert should fail, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', 'a failed add prints no created row');
  assert.match(r.stderr, /drafts_campaign_id_fkey/,
    `the refusal should come from the foreign key: ${r.stderr}`);
  assert.equal(await draftCount(), before, 'a refused add must leave no draft behind');
});
