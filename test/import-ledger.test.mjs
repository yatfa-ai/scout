// Pins the ledger restore contract in bin/import.mjs: the send log is restored
// from ledger.jsonl (written by `soc export`) without deleting live rows, and the id sequence
// is moved past the restored rows so the next `soc sent` does not hit the PK.
//
// Plus the same contract for every table `soc export` writes, which is where this file
// has repeatedly caught the project's own recurring defect: `export` does `select *`
// over a hardcoded table list and `import` inserts a hardcoded column list, so a new
// table is never exported and a new column is silently thrown away on restore — exit 0,
// no warning (scout-20/34 ledger, scout-57/62 drafts, scout-14/61 leads, and
// campaigns/`drafts.campaign_id` here, plus the campaigns' sending limits and ramp).
//
// Runner is the built-in node:test, zero new dependencies (convention of test/web-server.test.mjs).
//
// A real database is needed here: restore behaviour cannot be checked without Postgres.
// Lookup order: TEST_DATABASE_URL, then typical local DSNs. If there is no live
// Postgres, the DB tests are honestly skipped; the static test runs everywhere.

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
const importPath = path.join(repoRoot, 'bin', 'import.mjs');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

// The export directory is temporary and passed via SCOUT_DATA_DIR: the test does not touch ./data.
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-import-test-'));

const SCRATCH_DB = `scout_import_ledger_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;      // DSN that connected successfully
let dbUrl = null;         // DSN of this run's scratch database
let adminClient = null;   // kept open: create/drop of the database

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

// Run a CLI (soc/import) with the scratch database's DATABASE_URL.
function runCli(script, args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, SCOUT_DATA_DIR: seedDir },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let out = '';
    c.stdout.on('data', d => { out += d; });
    c.stderr.on('data', d => { out += d; });
    c.on('exit', code => resolve({ code, output: out }));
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

const ledgerRows = () => sql('select id, at, network, topic, url, outcome from ledger order by id');

// Live publishing scenario: draft -> approval (like a button click on the web screen) -> soc sent ->
// a row in ledger (+ interaction).
async function publishOne(note) {
  const added = await runCli(socPath, ['add', '--network', 'linkedin', '--kind', 'comment',
    '--url', 'https://example.com/post', '--note', note, '--body', 'draft text']);
  assert.equal(added.code, 0, `soc add failed:\n${added.output}`);
  const draftId = JSON.parse(added.output).id;
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1 and status = 'waiting'`, [draftId]);
  const sent = await runCli(socPath, ['sent', String(draftId), '--url', 'https://example.com/sent', '--outcome', 'reply received']);
  assert.equal(sent.code, 0, `soc sent failed:\n${sent.output}`);
  return JSON.parse(sent.output);
}

before(async () => {
  // The static test needs no database, but before() runs for it too, so exit silently.
  adminUrl = await probeDsn();
  if (!adminUrl) return;

  adminClient = await connectOnce(adminUrl);
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  dbUrl = new URL(adminUrl);
  dbUrl.pathname = `/${SCRATCH_DB}`;
  dbUrl = dbUrl.toString();

  const migrated = await runCli(socPath, ['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);

  // Base rows of the reference tables: import reads all four files and does not survive
  // an empty jsonl, so seed through soc itself and dump with the regular export.
  for (const [script, args] of [
    [socPath, ['person', '--id', 'p-test', '--name', 'Test', '--network', 'linkedin', '--segment', 'founder']],
    [socPath, ['inbound', '--network', 'linkedin', '--person', 'p-test', '--text', 'incoming', '--url', 'https://example.com/in']],
    [socPath, ['question', '--network', 'linkedin', '--asker', 'p-test', '--question', 'question?', '--to-us', 'true', '--topic', 'test']],
  ]) {
    const r = await runCli(script, args);
    assert.equal(r.code, 0, `${path.basename(script)} ${args[0]} failed:\n${r.output}`);
  }
});

after(async () => {
  fs.rmSync(seedDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL): behavioural checks skipped';
// node:test evaluates the skip option at module registration, before before(), so
// skipping without a live database is done in the test body (t.skip), not in the options.

test('bin/import.mjs no longer reads ledger.md and contains no delete from ledger', () => {
  const src = fs.readFileSync(importPath, 'utf8');
  assert.ok(!src.includes('ledger.md'), 'import.mjs still references ledger.md');
  assert.ok(!/delete\s+from\s+ledger/i.test(src), 'import.mjs still contains a destructive delete from ledger');
});

test('restore keeps the send log: export -> clean database -> import returns the same rows with the same ids', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await publishOne('first publication');
  const before = await ledgerRows();
  assert.equal(before.length, 1);

  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);

  // Data loss: tables are empty (restore into empty), schema and sequences are reset.
  await sql('truncate people, drafts, interactions, questions, ledger restart identity cascade');

  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);

  const restored = await ledgerRows();
  assert.deepEqual(restored, before, 'the restored ledger differs from the exported one');
});

test('after restoring into an empty database soc sent inserts without a PK collision: id = max(id) + 1', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // The previous test left the database after a restore: the row id=1 was inserted with an explicit id,
  // and truncate reset the sequence to 1; without setval this sent would fail on the PK.
  await publishOne('second publication');
  const rows = await ledgerRows();
  assert.equal(rows.length, 2);
  assert.equal(String(rows[1].id), '2',
    `the new ledger row must get id 2 (= max(id) + 1), got ${rows[1]?.id}`);
});

test('a live ledger row that is missing from a stale export survives a repeated import', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // id=2 from the previous test appeared AFTER the last export, so it is not in ledger.jsonl.
  const before = await ledgerRows();
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const afterRows = await ledgerRows();
  assert.deepEqual(afterRows, before, 'the repeated import changed the ledger contents');
});

test('running import twice leaves the ledger unchanged (idempotency)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `first import failed:\n${first.output}`);
  const snapshot = await ledgerRows();
  const second = await runCli(importPath, []);
  assert.equal(second.code, 0, `second import failed:\n${second.output}`);
  assert.deepEqual(await ledgerRows(), snapshot, 'the second import run changed the ledger contents');
});

test('export -> clean database -> import returns drafts, the interactions.draft_id link and leads with the same ids', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const lead = await runCli(path.join(repoRoot, 'bin', 'lead.mjs'),
    ['add', '--person', 'p-test', '--stage', 'commented', '--pain', 'pain', '--next', 'wait']);
  assert.equal(lead.code, 0, `lead add failed:\n${lead.output}`);
  // A deferred lead with a due-back date: the default would be NULL, so a restore that drops
  // the column from its INSERT (the recurring defect this file exists for) leaves it NULL and
  // only an explicit date can catch that. `soc export` does `select *`, so the date reaches
  // leads.jsonl whatever the restore leg does.
  await sql(`insert into people (id, name, network, first_seen) values ('p-defer', 'Deferrer', 'linkedin', '2026-12-01') on conflict do nothing`);
  const parked = await runCli(path.join(repoRoot, 'bin', 'lead.mjs'), ['add', '--person', 'p-defer']);
  assert.equal(parked.code, 0, `lead add for p-defer failed:\n${parked.output}`);
  const staged = await runCli(path.join(repoRoot, 'bin', 'lead.mjs'),
    ['stage', JSON.parse(parked.output).id, '--stage', 'deferred', '--until', '2027-03-01']);
  assert.equal(staged.code, 0, `lead stage --until failed:\n${staged.output}`);
  // stage_at is database-set, so a date that differs from created_at/updated_at (and from "now") can only be
  // planted with the trigger off; without it the round trip could pass on a restore that merely re-defaulted it.
  await sql('alter table leads disable trigger leads_stage_at');
  await sql(`update leads set stage_at = '2025-02-03T04:05:06Z'`);
  await sql('alter table leads enable trigger leads_stage_at');

  const snap = async () => ({
    drafts: await sql('select id, status, body, sent_url from drafts order by id'),
    links: await sql('select id, draft_id from interactions where draft_id is not null order by id'),
    leads: await sql('select id, person, stage, stage_at, deferred_until::text as deferred_until, pain, next_step from leads order by id'),
  });
  const before = await snap();
  assert.ok(before.drafts.length > 0 && before.links.length > 0 && before.leads.length === 2, 'the seed created no rows');
  assert.deepEqual(before.leads.map(r => [r.person, r.stage, r.deferred_until]),
    [['p-test', 'commented', null], ['p-defer', 'deferred', '2027-03-01']],
    'the seed holds one ordinary lead and one deferred lead with its due-back date');

  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  assert.ok(fs.existsSync(path.join(seedDir, 'leads.jsonl')), 'soc export did not write leads.jsonl');

  await sql('truncate people, drafts, interactions, questions, ledger, leads restart identity cascade');
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  assert.deepEqual(await snap(), before, 'drafts, links or leads were not restored the way they were exported');
  assert.equal((await sql('select stage_at from leads'))[0].stage_at.toISOString(), '2025-02-03T04:05:06.000Z',
    'leads.stage_at must come back as exported, not re-defaulted to the restore time');
  assert.equal((await sql(`select deferred_until::text from leads where person = 'p-defer'`))[0].deferred_until, '2027-03-01',
    'leads.deferred_until must come back as exported, not re-defaulted to NULL');

  // sequences are moved: a new draft and a new lead do not hit the PK
  const next = await runCli(socPath, ['add', '--network', 'linkedin', '--kind', 'comment', '--url', 'https://example.com/p2', '--note', 'n', '--body', 'b']);
  assert.equal(next.code, 0, `soc add after restore failed:\n${next.output}`);
});

test('soc migrate run twice keeps exactly one deferred_until column and one leads_deferred_until_check, and the stage CHECK names deferred', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  for (let run = 1; run <= 2; run++) { // twice: the migration is idempotent
    const m = await runCli(socPath, ['migrate']);
    assert.equal(m.code, 0, `soc migrate (run ${run}) failed:\n${m.output}`);
  }
  const cols = await sql(`select data_type, is_nullable, column_default from information_schema.columns
                           where table_name = 'leads' and column_name = 'deferred_until'`);
  assert.deepEqual(cols, [{ data_type: 'date', is_nullable: 'YES', column_default: null }],
    'deferred_until must exist exactly once: a nullable date column with no default');
  const checks = await sql(`select pg_get_constraintdef(oid) as def from pg_constraint where conname = 'leads_deferred_until_check'`);
  assert.equal(checks.length, 1, 'exactly one leads_deferred_until_check must exist');
  assert.match(checks[0].def, /deferred_until IS NULL.*OR/i,
    `the CHECK must tie the date to the deferred stage, got: ${checks[0].def}`);
  const stageDef = (await sql(`select pg_get_constraintdef(oid) as def from pg_constraint where conname = 'leads_stage_check'`))[0].def;
  assert.match(stageDef, /deferred/, `the live stage CHECK must name the deferred stage, got: ${stageDef}`);
});

test('soc export writes a SQL date as a day (YYYY-MM-DD), not as a point in time: the date does not shift between time zones', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  const lines = f => fs.readFileSync(path.join(seedDir, f + '.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
  for (const [f, col] of [['questions', 'date'], ['people', 'first_seen']]) {
    for (const r of lines(f)) assert.match(String(r[col]), /^\d{4}-\d{2}-\d{2}$/, `${f}.${col} exported as ${r[col]}`);
  }
});

test('export -> clean database -> import restores the campaigns with their ids, every drafts.campaign_id both sending limits and the ramp, re-runnably', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // A campaign is created on the ops surface (the Django admin), not by this CLI, so it
  // is inserted the way that surface does; the draft then names it through `soc add`,
  // which is the only writer of the column outside the restore leg this test exercises.
  const campaignId = (await sql(
    `insert into campaigns (name, purpose, daily_cap, min_gap_min, ramp_days,
                            send_tz, send_from_hour, send_until_hour, send_days)
     values ('Design partners, December', 'find teams that live in approvals', 7, 15, 4,
             'Europe/Berlin', 9, 17, '{mon,tue,wed,thu,fri}') returning id`
  ))[0].id;
  // A second campaign with ONE limit set, so the restore is pinned to carry a NULL limit as
  // NULL rather than as the other campaign's number or as 0. Measured without the two columns
  // in the restore leg: exit 0 and every campaign back to UNLIMITED -- the direction that
  // loses the operator's own ceiling, and the same dropped-column class the other legs name.
  await sql(
    `insert into campaigns (name, purpose, daily_cap) values ('Conference follow-ups', 'the talks we went to', 3)`);
  const added = await runCli(socPath, ['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', 'a draft in a campaign', '--campaign', String(campaignId)]);
  assert.equal(added.code, 0, `soc add --campaign failed:\n${added.output}`);

  const snap = async () => ({
    campaigns: await sql(`select id, name, purpose, status, created_at, daily_cap, min_gap_min, ramp_days,
                                 send_tz, send_from_hour, send_until_hour, send_days
                            from campaigns order by id`),
    filed: await sql('select id, campaign_id from drafts where campaign_id is not null order by id'),
  });
  const before = await snap();
  assert.equal(before.campaigns.length, 2, 'the seed created two campaigns');
  assert.equal(before.filed.length, 1, 'the seed filed no draft into either');

  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  assert.ok(fs.existsSync(path.join(seedDir, 'campaigns.jsonl')),
    'soc export did not write campaigns.jsonl: a table missing from its hardcoded list is a table missing from every backup');
  const dumped = fs.readFileSync(path.join(seedDir, 'campaigns.jsonl'), 'utf8')
    .trim().split('\n').map(l => JSON.parse(l)).find(r => Number(r.id) === Number(campaignId));
  assert.equal(dumped.daily_cap, 7, 'soc export did not carry the cap out');
  assert.equal(dumped.min_gap_min, 15, 'soc export did not carry the gap out');
  assert.equal(dumped.ramp_days, 4, 'soc export did not carry the ramp out');
  assert.deepEqual([dumped.send_tz, dumped.send_from_hour, dumped.send_until_hour, dumped.send_days],
    ['Europe/Berlin', 9, 17, ['mon', 'tue', 'wed', 'thu', 'fri']], 'soc export did not carry the send window out');

  await sql('truncate people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);

  assert.deepEqual(await snap(), before,
    'the campaigns (limits included), or the drafts.campaign_id pointing at them, were not restored the way they were exported');
  assert.deepEqual(
    (await sql(`select daily_cap, min_gap_min, ramp_days, send_tz, send_from_hour, send_until_hour, send_days
                  from campaigns where name = 'Conference follow-ups'`))[0],
    { daily_cap: 3, min_gap_min: null, ramp_days: null, send_tz: null, send_from_hour: null, send_until_hour: null, send_days: null },
    'a limit, ramp or send window that was never set must come back NULL, not 0 and not another campaign\'s number');

  // The restore is re-runnable: `on conflict (id) do nothing` keeps a campaign already in this
  // database exactly as the operator has it here, limits included.
  const again = await runCli(importPath, []);
  assert.equal(again.code, 0, `the second restore must still exit 0:\n${again.output}`);
  assert.deepEqual(await snap(), before, 'a re-run of the same restore must change nothing');

  // The sequence is moved past the restored ids, so the next campaign the admin adds
  // does not collide with one of them.
  const next = await sql(`select nextval(pg_get_serial_sequence('campaigns','id')) as n`);
  assert.ok(Number(next[0].n) > Number(campaignId),
    `the campaigns sequence must be past the restored ids: nextval returned ${next[0].n} for a restored id of ${campaignId}`);

  // The name-keyed arm (a record without an id, an operator's own campaign) carries the ramp too,
  // and a re-run keeps the campaign as it is.
  fs.appendFileSync(path.join(seedDir, 'campaigns.jsonl'),
    JSON.stringify({ name: 'Name keyed ramp', daily_cap: 10, ramp_days: 2,
      send_tz: 'Asia/Tokyo', send_from_hour: 8, send_until_hour: 20, send_days: ['sat', 'sun'] }) + '\n');
  const keyed = await runCli(importPath, []);
  assert.equal(keyed.code, 0, `import of a name-keyed campaign failed:\n${keyed.output}`);
  const keyedRows = () => sql(`select daily_cap, min_gap_min, ramp_days, send_tz, send_from_hour, send_until_hour, send_days
                                 from campaigns where name = 'Name keyed ramp'`);
  const keyedWindow = { send_tz: 'Asia/Tokyo', send_from_hour: 8, send_until_hour: 20, send_days: ['sat', 'sun'] };
  assert.deepEqual(await keyedRows(), [{ daily_cap: 10, min_gap_min: null, ramp_days: 2, ...keyedWindow }],
    'a name-keyed campaign must carry ramp_days and the send window in');
  await sql(`update campaigns set ramp_days = 5 where name = 'Name keyed ramp'`);
  assert.equal((await runCli(importPath, [])).code, 0);
  assert.deepEqual(await keyedRows(), [{ daily_cap: 10, min_gap_min: null, ramp_days: 5, ...keyedWindow }],
    'a re-run must keep the campaign as the operator has it');
});

test('soc pace counts only what was sent: the last send time and the 24-hour count per network', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = JSON.parse((await runCli(socPath, ['pace', '--network', 'linkedin'])).output);
  await publishOne('for pace');
  const after = JSON.parse((await runCli(socPath, ['pace', '--network', 'linkedin'])).output);
  assert.equal(after.sent_24h, before.sent_24h + 1);
  assert.ok(new Date(after.last_sent_at) >= new Date(before.last_sent_at ?? 0));
  const x = JSON.parse((await runCli(socPath, ['pace', '--network', 'x'])).output);
  assert.deepEqual(x, { last_sent_at: null, sent_24h: 0 }, 'linkedin sends must not count in pace for x');
});

test('import of a leads.jsonl written before stage_at existed (no such key) falls back to updated_at, then created_at', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql('insert into people (id, name, network) values ($1, $2, $3), ($4, $5, $6) on conflict do nothing',
    ['p-old-1', 'Old One', 'linkedin', 'p-old-2', 'Old Two', 'linkedin']);
  await sql('truncate leads restart identity');
  fs.writeFileSync(path.join(seedDir, 'leads.jsonl'), [
    { id: 901, person: 'p-old-1', stage: 'commented', created_at: '2024-01-01T00:00:00Z', updated_at: '2024-02-02T00:00:00Z' },
    { id: 902, person: 'p-old-2', stage: 'dead', created_at: '2024-01-05T00:00:00Z' },
  ].map(r => JSON.stringify(r)).join('\n') + '\n');
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const rows = await sql('select id, stage_at from leads order by id');
  assert.deepEqual(rows.map(r => [Number(r.id), r.stage_at.toISOString()]), [
    [901, '2024-02-02T00:00:00.000Z'],
    [902, '2024-01-05T00:00:00.000Z'],
  ], 'an old-format backup without stage_at takes updated_at, else created_at (an upper bound, not a measurement)');
});
