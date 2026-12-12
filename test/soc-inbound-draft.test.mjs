// Pins `soc inbound --draft <id>` and the `draft` key of a `--file` line (bin/soc.mjs, DRAFT_ID_SHAPE
// and resolveDraftReplies): "this reply answers draft <id>", resolved to the draft's out-interaction.
//
// What it is for. An add-on holds the draft id from the hand-out but not the date `soc sent` stamps
// into the out-interaction's id, so before --draft its replies carried an empty in_reply_to.
//
// Properties pinned, every assertion on rows and exit codes:
//   * after `soc sent`, `soc inbound --draft <id>` stores in_reply_to equal to the receipt's `interaction`;
//   * the same reply by --reply-to <that id> is the SAME row (inserted: false), and --draft retried is too;
//   * the inbound row's own draft_id stays NULL;
//   * a draft never reported sent and an unknown draft are exit 3 with nothing written;
//   * --draft with --reply-to, and a non-numeric --draft, are exit 2; --file with --draft is exit 2;
//   * a --file `draft` line resolves, a line with both draft and reply_to or a non-numeric draft is exit 2
//     naming the line, and one bad draft line writes nothing from the file (exit 3, line named).
//
// Runner -- built-in node:test, a scratch database created from schema.sql. Skipped without Postgres.
//
// Run: npm test   (or: node --test test/soc-inbound-draft.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_inbound_draft_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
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

// Run bin/soc.mjs against the scratch database. `input` is written to stdin (the `--file -` form).
function soc(args, { input = '', env = {} } = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, ...env },
      stdio: ['pipe', 'pipe', 'pipe'],
    });
    let stdout = '';
    let stderr = '';
    c.stdout.on('data', d => { stdout += d; });
    c.stderr.on('data', d => { stderr += d; });
    c.on('exit', code => resolve({ code, stdout, stderr, output: stdout + stderr }));
    c.on('error', reject);
    c.stdin.on('error', () => {});
    c.stdin.end(input);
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

const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-inbound-file-'));
let seq = 0;
// A JSONL file of the given line objects (strings pass through verbatim), written to disk.
function jsonl(lines) {
  const file = path.join(workDir, `batch-${++seq}.jsonl`);
  fs.writeFileSync(file, lines.map(l => (typeof l === 'string' ? l : JSON.stringify(l))).join('\n') + '\n');
  return file;
}

// Rows are scoped by the post_url prefix each example owns.

const rowsFor = post => sql(
  `select id, in_reply_to, draft_id, addon, text from interactions where direction = 'in' and post_url like $1 order by text`, [post + '%']);

const TS = '2026-03-04 09:15';
const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- inbound --draft checks skipped';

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
  fs.rmSync(workDir, { recursive: true, force: true });
});

// A draft, approved with SQL and reported sent: returns { id, interaction }.
async function sentDraft(body) {
  const a = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', body, '--status', 'waiting']);
  assert.equal(a.code, 0, a.output);
  const id = Number(JSON.parse(a.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  const s = await soc(['sent', String(id), '--url', `https://linkedin.example/out/${id}`]);
  assert.equal(s.code, 0, s.output);
  return { id, interaction: JSON.parse(s.stdout).interaction };
}
async function unsentDraft(body) {
  const a = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', body, '--status', 'waiting']);
  assert.equal(a.code, 0, a.output);
  return Number(JSON.parse(a.stdout).id);
}
const inboundArgs = (post, extra, text = 'a reply') =>
  ['inbound', '--network', 'linkedin', '--url', post, '--ts', TS, '--text', text, ...extra];
const totalIn = async () => Number((await sql(`select count(*)::int as n from interactions where direction = 'in'`))[0].n);

test('--draft <id> threads the reply to the out-interaction soc sent minted, and leaves the inbound draft_id NULL',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-basic';
    const { id, interaction } = await sentDraft('draft-basic body');
    const r = await soc(inboundArgs(post, ['--draft', String(id)]));
    assert.equal(r.code, 0, r.output);
    assert.equal(JSON.parse(r.stdout).inserted, true);
    const rows = await rowsFor(post);
    assert.equal(rows.length, 1);
    assert.equal(rows[0].in_reply_to, interaction, 'in_reply_to is the receipt\'s interaction id');
    assert.equal(rows[0].draft_id, null, 'the inbound row carries no draft_id of its own');
  });

test('the same reply by --reply-to <that interaction id> is the same row, and --draft retried is a no-op',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-same-row';
    const { id, interaction } = await sentDraft('draft-same-row body');
    const first = JSON.parse((await soc(inboundArgs(post, ['--draft', String(id)]))).stdout);
    assert.equal(first.inserted, true);
    const viaReplyTo = await soc(inboundArgs(post, ['--reply-to', interaction]));
    assert.equal(viaReplyTo.code, 0, viaReplyTo.output);
    assert.deepEqual(JSON.parse(viaReplyTo.stdout), { id: first.id, inserted: false });
    const again = await soc(inboundArgs(post, ['--draft', String(id)]));
    assert.deepEqual(JSON.parse(again.stdout), { id: first.id, inserted: false });
    assert.equal((await rowsFor(post)).length, 1);
  });

test('a draft never reported sent and an unknown draft are exit 3 with nothing written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const post = 'https://linkedin.example/draft-refused';
  const unsent = await unsentDraft('draft-refused body');
  const before = await totalIn();
  const r = await soc(inboundArgs(post, ['--draft', String(unsent)]));
  assert.equal(r.code, 3, r.output);
  assert.equal(r.stdout, '');
  assert.match(r.stderr, new RegExp(`draft ${unsent} has no out-interaction`));
  const u = await soc(inboundArgs(post, ['--draft', '999999999']));
  assert.equal(u.code, 3, u.output);
  assert.equal(u.stdout, '');
  assert.match(u.stderr, /no such draft 999999999/);
  assert.equal(await totalIn(), before, 'no interaction row was added');
});

test('--draft with --reply-to, a non-numeric --draft and --file with --draft are exit 2 with nothing written',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-usage';
    const { id, interaction } = await sentDraft('draft-usage body');
    const before = await totalIn();
    const both = await soc(inboundArgs(post, ['--draft', String(id), '--reply-to', interaction]));
    assert.equal(both.code, 2, both.output);
    assert.match(both.stderr, /--draft and --reply-to/);
    for (const bad of ['abc', '7x', '-1', '1.5', '']) {
      const r = await soc(inboundArgs(post, ['--draft', bad]));
      assert.equal(r.code, 2, `--draft ${JSON.stringify(bad)}: ${r.output}`);
      assert.equal(r.stdout, '');
    }
    const file = jsonl([{ network: 'linkedin', text: 'x', url: post }]);
    const f = await soc(['inbound', '--file', file, '--draft', String(id)]);
    assert.equal(f.code, 2, f.output);
    assert.match(f.stderr, /--file cannot be combined with --draft/);
    assert.equal(await totalIn(), before);
  });

test('a --file line with `draft` resolves like the flag, and the same report by flag is the same row',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-file';
    const a = await sentDraft('draft-file body a');
    const b = await sentDraft('draft-file body b');
    const file = jsonl([
      { network: 'linkedin', url: post, ts: TS, text: 'reply one', draft: String(a.id) },
      { network: 'linkedin', url: post, ts: TS, text: 'reply two', draft: String(b.id) },
      { network: 'linkedin', url: post, ts: TS, text: 'reply three', draft: String(a.id) },
    ]);
    const r = await soc(['inbound', '--file', file]);
    assert.equal(r.code, 0, r.output);
    const rows = await rowsFor(post);
    assert.deepEqual(rows.map(x => [x.text, x.in_reply_to]), [
      ['reply one', a.interaction], ['reply three', a.interaction], ['reply two', b.interaction]]);
    assert.ok(rows.every(x => x.draft_id === null));
    const again = JSON.parse((await soc(['inbound', '--file', file])).stdout);
    assert.equal(again.inserted, 0, 'the whole file again inserts nothing');
    const flag = await soc(inboundArgs(post, ['--draft', String(a.id)], 'reply one'));
    assert.equal(JSON.parse(flag.stdout).inserted, false, 'flag and file derive one id');
  });

test('a --file line with both draft and reply_to, or a non-numeric draft, is exit 2 naming the line and writes nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-file-usage';
    const { id, interaction } = await sentDraft('draft-file-usage body');
    const ok = { network: 'linkedin', url: post, ts: TS, text: 'fine', draft: String(id) };
    const before = await totalIn();
    const both = await soc(['inbound', '--file', jsonl([ok, { ...ok, text: 'both', reply_to: interaction }])]);
    assert.equal(both.code, 2, both.output);
    assert.match(both.stderr, /line 2: "draft" and "reply_to"/);
    const nonNum = await soc(['inbound', '--file', jsonl([ok, { ...ok, text: 'nan', draft: 'abc' }])]);
    assert.equal(nonNum.code, 2, nonNum.output);
    assert.match(nonNum.stderr, /line 2: "draft" must be a draft id/);
    assert.equal(await totalIn(), before);
  });

test('a --file with one never-sent or unknown draft line is exit 3 naming the line and writes nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const post = 'https://linkedin.example/draft-file-refused';
    const { id } = await sentDraft('draft-file-refused body');
    const unsent = await unsentDraft('draft-file-refused unsent');
    const ok = { network: 'linkedin', url: post, ts: TS, text: 'fine', draft: String(id) };
    const before = await totalIn();
    const r1 = await soc(['inbound', '--file', jsonl([ok, { ...ok, text: 'unsent', draft: String(unsent) }])]);
    assert.equal(r1.code, 3, r1.output);
    assert.equal(r1.stdout, '');
    assert.match(r1.stderr, new RegExp(`line 2: draft ${unsent} has no out-interaction`));
    const r2 = await soc(['inbound', '--file', jsonl([ok, { ...ok, text: 'unknown', draft: '999999999' }])]);
    assert.equal(r2.code, 3, r2.output);
    assert.match(r2.stderr, /line 2: no such draft 999999999/);
    assert.equal(await totalIn(), before, 'the valid first line was not stored either');
  });
