// Pins `soc contract` (bin/soc.mjs): the read-only command that prints the add-on contract's
// version, its commands with their flags, the keys of a hand-out row and the exit codes.
//
// What it is for. docs/add-ons.md calls the contract "version 1", and until `soc contract` nothing
// an add-on could run said so, so an add-on could not refuse to run against a different Scout. A
// version marker is only worth having while it stays tied to what it names, so four things are
// pinned:
//
//   * NO DATABASE. `soc contract` exits 0 with DATABASE_URL removed from the environment:
//     lib/db.mjs opens its pool at module load and throws without a
//     URL, so the command only works while the database module is loaded lazily. `soc help` is the
//     same, and an unknown flag on `contract` is a usage refusal (exit 2), like the eight commands.
//   * COMMANDS. The printed `commands` list the eight commands of docs/add-ons.md's
//     `contract:commands` table, in that table's set, and each one's flags equal the flags its own
//     unknown-flag refusal names (bin/soc.mjs#CONTRACT_FLAGS is what both read; the refusal text is
//     the only way a test can see it without importing the console).
//   * VERSION. `contract_version` is the integer in the title of docs/add-ons.md.
//   * HAND-OUT KEYS (database group; skipped honestly without a Postgres, like its neighbours,
//     test/soc-campaign-lifecycle.test.mjs): `handout_keys` equal, in order, the keys of a real
//     `soc approved` row, and `soc approved` still prints a bare JSON array.
//
// Run: npm test   (or: node --test test/soc-contract.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const SOC = path.join(repoRoot, 'bin', 'soc.mjs');
const DOC = path.join(repoRoot, 'docs', 'add-ons.md');

// DATABASE_URL removed entirely. lib/db.mjs falls back to <repo>/.env, so a checkout whose .env
// carries a DATABASE_URL would let `soc contract` and `soc help` exit 0 even if lib/db.mjs were
// loaded eagerly again. A configured developer checkout is a supported setup, not a failure, so the
// two tests that prove the laziness are SKIPPED honestly there (see ENV_FILE_SKIP), the way the
// database group below skips without Postgres; CI, which has no .env, keeps their full strength.
const NO_DB_ENV = { ...process.env };
delete NO_DB_ENV.DATABASE_URL;

const envFile = path.join(repoRoot, '.env');
const ENV_FILE_SKIP = fs.existsSync(envFile) && /^\s*(export\s+)?DATABASE_URL\s*=/m.test(fs.readFileSync(envFile, 'utf8'))
  ? 'a .env with DATABASE_URL is present, so lib/db.mjs would connect from it and this no-database proof would be vacuous — skipped'
  : false;

const socNoDb = (...args) =>
  spawnSync(process.execPath, [SOC, ...args], { env: NO_DB_ENV, timeout: 10_000, encoding: 'utf8' });

function contractOutput() {
  const r = socNoDb('contract');
  assert.equal(r.status, 0, `soc contract must exit 0 without a database, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stderr, '', `soc contract prints nothing on stderr, got:\n${r.stderr}`);
  return { raw: r.stdout, json: JSON.parse(r.stdout) };
}

function block(doc, name) {
  const open = `<!-- contract:${name} -->`;
  const from = doc.indexOf(open);
  assert.ok(from >= 0, `docs/add-ons.md should carry a ${open} block`);
  const to = doc.indexOf(`<!-- /contract:${name} -->`, from);
  assert.ok(to >= 0, `the ${open} block should be closed`);
  return doc.slice(from + open.length, to);
}

test('soc contract exits 0 and prints one two-space-indented JSON object with DATABASE_URL removed', { skip: ENV_FILE_SKIP }, () => {
  const { raw, json } = contractOutput();
  assert.deepEqual(Object.keys(json), ['contract_version', 'commands', 'handout_keys', 'exit_codes']);
  assert.equal(raw, JSON.stringify(json, null, 2) + '\n', 'the object is printed with two-space indentation');
});

test('soc help exits 0 with DATABASE_URL removed, and lists contract', { skip: ENV_FILE_SKIP }, () => {
  const r = socNoDb('help');
  assert.equal(r.status, 0, `soc help must exit 0 without a database, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.ok(r.stdout.split('\n').some(l => l.trim().startsWith('contract ')), 'help names the contract command');
});

test('an unknown flag on soc contract is a usage refusal: exit 2, nothing on stdout', () => {
  const r = socNoDb('contract', '--verbose');
  assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, /unknown flag --verbose for contract; accepted: none/);
});

test('contract_version is the integer in the title of docs/add-ons.md', () => {
  const title = /^# The add-on contract, version (\d+)\s*$/m.exec(fs.readFileSync(DOC, 'utf8'));
  assert.ok(title, 'docs/add-ons.md should be titled "The add-on contract, version <n>"');
  const { json } = contractOutput();
  assert.ok(Number.isInteger(json.contract_version), 'contract_version is an integer, not a string');
  assert.equal(json.contract_version, Number(title[1]));
});

test('commands are the contract:commands table, and each one\'s flags equal what its own unknown-flag refusal accepts', () => {
  const { json } = contractOutput();
  const table = block(fs.readFileSync(DOC, 'utf8'), 'commands').split('\n')
    .map(line => /^\|\s*`soc ([a-z]+)(?=[\s`])/.exec(line)).filter(Boolean).map(m => m[1]);
  assert.deepEqual(Object.keys(json.commands).sort(), [...table].sort(),
    'soc contract lists exactly the commands of the document\'s table');

  for (const [name, flags] of Object.entries(json.commands)) {
    assert.ok(Array.isArray(flags), `${name}: flags are a list`);
    // CONTRACT_FLAGS is the one table the refusal below reads, so the list printed must equal it.
    const r = socNoDb(name, '--no-such-flag');
    assert.equal(r.status, 2, `${name} --no-such-flag must be a usage refusal:\n${r.stdout}${r.stderr}`);
    const accepted = /accepted: (.*)$/.exec(r.stderr.trim());
    assert.ok(accepted, `${name}: the refusal names the accepted flags, got: ${r.stderr}`);
    assert.deepEqual(flags, accepted[1] === 'none' ? [] : accepted[1].split(' '), `${name}: flags`);
  }
});

test('soc contract lists --draft (and --reply-to) among the inbound flags', () => {
  const { json } = contractOutput();
  assert.ok(json.commands.inbound.includes('--address'), `inbound flags: ${json.commands.inbound.join(' ')}`);
  assert.ok(json.commands.inbound.includes('--draft'), `inbound flags: ${json.commands.inbound.join(' ')}`);
  assert.ok(json.commands.inbound.includes('--reply-to'));
  assert.equal(json.contract_version, 1, 'the addition is additive: the contract version stays 1');
});

test('exit_codes names 0, 1, 2 and 3, each with a one-line meaning', () => {
  const { json } = contractOutput();
  assert.deepEqual(Object.keys(json.exit_codes), ['0', '1', '2', '3']);
  for (const [code, text] of Object.entries(json.exit_codes)) {
    assert.ok(typeof text === 'string' && text.length > 0 && !text.includes('\n'), `exit ${code} has a one-line meaning`);
  }
});

// ---- database group ---------------------------------------------------------------------------

const SCRATCH_DB = `scout_soc_contract_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres',
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;

const connectOnce = connectionString => {
  const c = new pg.Client({ connectionString });
  return c.connect().then(() => c).catch(e => { c.end().catch(() => {}); throw e; });
};

async function probeDsn() {
  for (const dsn of CANDIDATE_DSN) {
    try { const c = await connectOnce(dsn); await c.end(); return dsn; } catch { /* next */ }
  }
  return null;
}

const soc = args => new Promise((resolve, reject) => {
  const c = spawn(process.execPath, [SOC, ...args],
    { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
  let stdout = '', stderr = '';
  c.stdout.on('data', d => { stdout += d; });
  c.stderr.on('data', d => { stderr += d; });
  c.on('exit', code => resolve({ code, stdout, stderr }));
  c.on('error', reject);
});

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
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.stdout}${migrated.stderr}`);
});

after(async () => {
  if (!adminClient) return;
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.end();
});

test('handout_keys equal, in order, the keys of the real soc approved row, which is still a bare JSON array',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip('no live local Postgres (set TEST_DATABASE_URL) — hand-out key check skipped');
    const added = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', 'contract probe',
      '--note', 'contract probe', '--status', 'waiting']);
    assert.equal(added.code, 0, added.stderr);
    const id = JSON.parse(added.stdout).id;
    const c = await connectOnce(dbUrl);
    try { await c.query(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]); }
    finally { await c.end(); }

    const r = await soc(['approved']);
    assert.equal(r.code, 0, r.stderr);
    const rows = JSON.parse(r.stdout);
    assert.ok(Array.isArray(rows), 'soc approved prints a bare JSON array, not an envelope');
    assert.equal(rows.length, 1);
    assert.deepEqual(contractOutput().json.handout_keys, Object.keys(rows[0]));
  });
