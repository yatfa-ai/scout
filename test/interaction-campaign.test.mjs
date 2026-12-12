// Pins `interactions.campaign_id`: a message names its OWN campaign, so a reply and an imported past
// contact (neither has a draft) still answer "what came back, in which campaign".
//
// Properties pinned, every assertion on rows and exit codes:
//   * `soc sent` copies the draft's campaign onto the out row; a draft with none writes NULL;
//   * a reply linked by --draft, by --reply-to and by a --file line inherits its parent's campaign, and
//     an unlinked reply stays NULL;
//   * export -> truncate -> import keeps campaign_id on every row (the restore leg's explicit column
//     list is the place a column is silently dropped with exit 0);
//   * a dump written before the column existed restores it from the draft / the parent;
//   * a hand-written history row with `campaign: "Alpha"` lands under Alpha, re-running inserts nothing,
//     and an unknown name (or a name that disagrees with `campaign_id`) rolls the import back naming the
//     line;
//   * `schema.sql`'s backfill fills the rows written before the column and is idempotent.
//
// Runner -- built-in node:test, a scratch database created from schema.sql. Skipped without Postgres.
//
// Run: npm test   (or: node --test test/interaction-campaign.test.mjs)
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
const importPath = path.join(repoRoot, 'bin', 'import.mjs');
const schemaSql = fs.readFileSync(path.join(repoRoot, 'schema.sql'), 'utf8');

const SCRATCH_DB = `scout_interaction_campaign_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;
const dataDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-interaction-campaign-'));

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

function run(script, args, { input = '' } = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, SCOUT_DATA_DIR: dataDir },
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
const soc = (args, opts) => run(socPath, args, opts);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try { await c.connect(); return (await c.query(text, params)).rows; } finally { await c.end(); }
};

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- interactions.campaign_id checks skipped';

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
  fs.rmSync(dataDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

// A campaign, returning its id (`soc campaign` receipts carry it).
async function campaign(name) {
  const r = await soc(['campaign', '--name', name]);
  assert.equal(r.code, 0, r.output);
  return Number((await sql(`select id from campaigns where name = $1`, [name]))[0].id);
}
// A draft (optionally in a campaign) approved by SQL and reported sent: { id, interaction }.
async function sentDraft(body, campaignId = null) {
  const args = ['add', '--network', 'linkedin', '--kind', 'comment', '--body', body, '--status', 'waiting'];
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const a = await soc(args);
  assert.equal(a.code, 0, a.output);
  const id = Number(JSON.parse(a.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  const s = await soc(['sent', String(id), '--url', `https://linkedin.example/out/${id}`]);
  assert.equal(s.code, 0, s.output);
  return { id, interaction: JSON.parse(s.stdout).interaction };
}
const campaignOf = async id => (await sql(`select campaign_id from interactions where id = $1`, [id]))[0].campaign_id;

let alpha;
let beta;
let outAlpha;
let outNone;
const replies = {};

test('soc sent copies the draft\'s campaign onto the out row, and a campaign-less draft writes NULL', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  alpha = await campaign('Alpha');
  beta = await campaign('Beta');
  outAlpha = await sentDraft('alpha draft', alpha);
  outNone = await sentDraft('campaign-less draft');
  assert.equal(Number(await campaignOf(outAlpha.interaction)), alpha);
  assert.equal(await campaignOf(outNone.interaction), null);
});

test('a reply linked by --draft, --reply-to or a --file line inherits its parent\'s campaign; an unlinked one stays NULL', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const byDraft = await soc(['inbound', '--network', 'linkedin', '--text', 'by draft', '--draft', String(outAlpha.id), '--id', 'r-draft']);
  assert.equal(byDraft.code, 0, byDraft.output);
  const byReplyTo = await soc(['inbound', '--network', 'linkedin', '--text', 'by reply-to', '--reply-to', outAlpha.interaction, '--id', 'r-replyto']);
  assert.equal(byReplyTo.code, 0, byReplyTo.output);
  const file = path.join(dataDir, 'replies.jsonl');
  fs.writeFileSync(file, [
    { network: 'linkedin', text: 'file by draft', draft: String(outAlpha.id), id: 'r-file-draft' },
    { network: 'linkedin', text: 'file by reply_to', reply_to: outAlpha.interaction, id: 'r-file-replyto' },
    { network: 'linkedin', text: 'file unlinked', id: 'r-file-none' },
  ].map(l => JSON.stringify(l)).join('\n') + '\n');
  const batch = await soc(['inbound', '--file', file]);
  assert.equal(batch.code, 0, batch.output);
  const unlinked = await soc(['inbound', '--network', 'linkedin', '--text', 'no parent', '--id', 'r-none']);
  assert.equal(unlinked.code, 0, unlinked.output);
  const toNone = await soc(['inbound', '--network', 'linkedin', '--text', 'parent without a campaign', '--draft', String(outNone.id), '--id', 'r-parent-none']);
  assert.equal(toNone.code, 0, toNone.output);

  for (const id of ['r-draft', 'r-replyto', 'r-file-draft', 'r-file-replyto']) {
    assert.equal(Number(await campaignOf(id)), alpha, `${id} should name its parent's campaign`);
  }
  for (const id of ['r-file-none', 'r-none', 'r-parent-none']) {
    assert.equal(await campaignOf(id), null, `${id} names no campaign`);
  }
  assert.equal((await sql(`select draft_id from interactions where id = 'r-draft'`))[0].draft_id, null,
    'the reply still carries no draft id of its own');
});

test('a hand-written history row with `campaign: "Alpha"` lands under Alpha, re-running inserts nothing, and a row without one stays NULL', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exp = await soc(['export', '--dir', dataDir]);
  assert.equal(exp.code, 0, exp.output);
  // Only the operator file: this import must not re-insert anything else. A fresh dir keeps it so.
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-interaction-campaign-hist-'));
  try {
    await sql(`insert into people (id, name, network) values ('hist-p', 'Hist', 'x') on conflict do nothing`);
    fs.writeFileSync(path.join(dir, 'interactions.jsonl'), [
      { network: 'x', direction: 'in', kind: 'reply', ts: '~2026-02', person: 'hist-p', text: 'old reply', campaign: 'Alpha' },
      { network: 'x', direction: 'out', kind: 'comment', ts: '~2026-02', person: 'hist-p', text: 'old comment' },
    ].map(l => JSON.stringify(l)).join('\n') + '\n');
    const first = await run(importPath, ['--dir', dir]);
    assert.equal(first.code, 0, first.output);
    const rows = await sql(`select text, campaign_id from interactions where person = 'hist-p' order by text`);
    assert.deepEqual(rows.map(r => [r.text, r.campaign_id === null ? null : Number(r.campaign_id)]),
      [['old comment', null], ['old reply', alpha]]);
    const again = await run(importPath, ['--dir', dir]);
    assert.equal(again.code, 0, again.output);
    assert.equal((await sql(`select count(*)::int as n from interactions where person = 'hist-p'`))[0].n, 2,
      're-running the same file inserts nothing');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('an unknown campaign name, or one that disagrees with campaign_id, rolls the whole import back naming the line', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-interaction-campaign-bad-'));
  try {
    const write = lines => fs.writeFileSync(path.join(dir, 'interactions.jsonl'), lines.map(l => JSON.stringify(l)).join('\n') + '\n');
    const before = (await sql(`select count(*)::int as n from interactions`))[0].n;
    write([
      { network: 'x', direction: 'in', kind: 'reply', ts: '~2026-01', text: 'fine row' },
      { network: 'x', direction: 'in', kind: 'reply', ts: '~2026-01', text: 'bad row', campaign: 'Nope' },
    ]);
    const unknown = await run(importPath, ['--dir', dir]);
    assert.equal(unknown.code, 1, unknown.output);
    assert.match(unknown.output, /interactions\.jsonl line 2: campaign "Nope" is not in campaigns\.jsonl and not in this database/);
    write([{ network: 'x', direction: 'in', kind: 'reply', ts: '~2026-01', text: 'disagree', campaign: 'Alpha', campaign_id: beta }]);
    const disagree = await run(importPath, ['--dir', dir]);
    assert.equal(disagree.code, 1, disagree.output);
    assert.match(disagree.output, /interactions\.jsonl line 1: campaign "Alpha" is campaign \d+, but campaign_id \d+ names another/);
    assert.equal((await sql(`select count(*)::int as n from interactions`))[0].n, before, 'nothing was written');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

test('export -> truncate -> import keeps campaign_id on every interaction', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const snapshot = () => sql(`select id, campaign_id from interactions order by id`);
  const before = await snapshot();
  assert.ok(before.filter(r => r.campaign_id !== null).length >= 6, 'the fixture has campaigned rows to lose');
  fs.rmSync(dataDir, { recursive: true, force: true });
  fs.mkdirSync(dataDir, { recursive: true });
  const exp = await soc(['export', '--dir', dataDir]);
  assert.equal(exp.code, 0, exp.output);
  await sql('truncate people, campaigns, drafts, interactions, questions, ledger, templates, leads restart identity cascade');
  const imp = await run(importPath, ['--dir', dataDir]);
  assert.equal(imp.code, 0, imp.output);
  assert.deepEqual(await snapshot(), before, 'the restored campaign_id column differs from the exported one');
});

test('a dump written before the column existed restores campaign_id from the draft and from the parent', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await sql(`select id, campaign_id from interactions order by id`);
  const file = path.join(dataDir, 'interactions.jsonl');
  const stripped = fs.readFileSync(file, 'utf8').trim().split('\n').map(l => {
    const r = JSON.parse(l);
    delete r.campaign_id;
    return JSON.stringify(r);
  });
  fs.writeFileSync(file, stripped.join('\n') + '\n');
  await sql('truncate people, campaigns, drafts, interactions, questions, ledger, templates, leads restart identity cascade');
  const imp = await run(importPath, ['--dir', dataDir]);
  assert.equal(imp.code, 0, imp.output);
  const after = await sql(`select id, campaign_id from interactions order by id`);
  // Every row the writers filled comes back, except the history row the operator filed under a campaign
  // by name: with no draft and no parent there is nothing to restore it from, and nothing is invented.
  const lost = before.filter((r, n) => String(r.campaign_id) !== String(after[n].campaign_id)).map(r => r.id);
  assert.equal(lost.length, 1, `exactly the hand-filed history row is unrecoverable, got ${lost}`);
  assert.equal((await sql(`select text from interactions where id = $1`, [lost[0]]))[0].text, 'old reply');
});

test('schema.sql backfills rows written before the column existed, and a second run changes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const names = ['r-draft', 'r-replyto', 'r-file-draft'];
  await sql('update interactions set campaign_id = null');
  const n = (await sql(`select count(*)::int as n from interactions where campaign_id is null`))[0].n;
  await sql(schemaSql);
  const snap = () => sql(`select id, campaign_id from interactions order by id`);
  const filled = await snap();
  const byId = Object.fromEntries(filled.map(r => [r.id, r.campaign_id]));
  const alphaNow = Number((await sql(`select id from campaigns where name = 'Alpha'`))[0].id);
  assert.equal(Number(byId[outAlphaId()]), alphaNow, 'the out row is filled from its draft');
  for (const id of names) assert.equal(Number(byId[id]), alphaNow, `${id} is filled from its parent`);
  assert.ok(filled.filter(r => r.campaign_id === null).length < n);
  await sql(schemaSql);
  assert.deepEqual(await snap(), filled, 'a second run changes nothing');
});
function outAlphaId() { return outAlpha.interaction; }

test('a campaign that still has a message cannot be deleted: the foreign key refuses', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql('update drafts set campaign_id = null');
  await assert.rejects(sql(`delete from campaigns where name = 'Alpha'`), /interactions_campaign_id_fkey/);
});
