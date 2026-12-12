// Pins the operator-record contract in bin/import.mjs: the same importer that restores a full
// `soc export` also takes a person, a campaign and a draft written by hand, in their minimal shape
// (README: "Importing your own records"), while a dump that carries every key still restores exactly
// as before -- test/import-ledger.test.mjs is that half and is untouched by this file.
//
// What the minimal shape may leave out, and what the importer does about it:
//   * a person without `status` is `watching` (the column default; an explicit NULL used to roll
//     the whole import back);
//   * a campaign without `id` is keyed by its NAME (campaigns_name_uniq), active from now;
//   * a draft without `id` is a NEW row, deduplicated on (network, kind, target_person, body,
//     campaign_id) so a re-run inserts 0, and it may only be `draft` or `waiting` -- the bulk
//     path must not manufacture an approval;
//   * a template without `id` is an operator-written one: it names its campaign by NAME, is checked
//     (network, kind, placeholders, status) before it is written, lands `waiting`, is inserted by
//     (campaign, name) and never overwrites, so a re-run inserts 0 and a revised template is kept;
//     a template WITH an id still restores (test/soc-template.test.mjs holds the dump round trip);
//   * a draft may name its campaign by `campaign` (its NAME), resolved to `campaign_id`; an
//     unknown name is a rollback naming the line, never the silent NULL it used to be.
//
// Runner is the built-in node:test, zero new dependencies (convention of test/import-ledger.test.mjs).
//
// A real database is needed here: insert behaviour cannot be checked without Postgres.
// Lookup order: TEST_DATABASE_URL, then typical local DSNs. If there is no live
// Postgres, the tests are honestly skipped.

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

// The import directory is temporary and passed via SCOUT_DATA_DIR: the test does not touch ./data.
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-import-operator-test-'));

const SCRATCH_DB = `scout_import_operator_test_${process.pid}`;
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

// Each test starts from an empty database and writes its own files: one shape per test, so a
// failure names the shape rather than the test order.
const reset = () => sql('truncate people, campaigns, templates, drafts, interactions, questions, ledger, leads, addons restart identity cascade');

function writeFiles(files) {
  fs.rmSync(seedDir, { recursive: true, force: true });
  fs.mkdirSync(seedDir, { recursive: true });
  for (const [name, rows] of Object.entries(files)) {
    fs.writeFileSync(path.join(seedDir, name + '.jsonl'), rows.map(r => JSON.stringify(r)).join('\n') + '\n');
  }
}

const counts = async () => (await sql(`select (select count(*)::int from people) p,
                                              (select count(*)::int from campaigns) c,
                                              (select count(*)::int from drafts) d`))[0];

const draftCount = async () => (await sql('select count(*)::int as n from drafts'))[0].n;

before(async () => {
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

test('a person with only id, name and network imports as watching, and a status that is written is kept', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [
      { id: 'ann', name: 'Ann', network: 'x' },
      { id: 'bob', name: 'Bob', network: 'linkedin', status: 'contacted' },
    ],
  });

  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  assert.match(imported.output, /^imported: /m, 'the imported: count line is gone');

  assert.deepEqual(await sql('select id, status from people order by id'), [
    { id: 'ann', status: 'watching' },
    { id: 'bob', status: 'contacted' },
  ], 'a person without a status must come in as watching, and one that carries a status keeps it');
});

test('a campaign without an id imports by name as active, and a draft naming it by name gets that campaign id', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [{ id: 'ann', name: 'Ann', network: 'linkedin' }],
    campaigns: [{ name: 'Alpha', purpose: 'find design partners' }],
    drafts: [{ network: 'linkedin', kind: 'comment', target_person: 'ann', body: 'Hello Ann', campaign: 'Alpha' }],
  });

  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);

  const campaign = (await sql('select id, name, status, created_at from campaigns'))[0];
  assert.equal(campaign?.name, 'Alpha', 'the campaign without an id was not imported by name');
  assert.equal(campaign.status, 'active', 'a campaign without a status must come in as active');
  assert.ok(campaign.created_at, 'a campaign without a created_at must still get one');

  const draft = (await sql('select campaign_id, status, created_at from drafts'))[0];
  // A mutant that drops the name resolution must fail HERE: the draft would still import, with
  // campaign_id NULL -- the silent drop this slice exists to remove.
  assert.equal(String(draft.campaign_id), String(campaign.id),
    'the draft named its campaign by NAME and must point at that campaign');
  assert.equal(draft.status, 'waiting', 'a draft without a status must come in as waiting');
  assert.ok(draft.created_at, 'a draft without a created_at must still get one');

  // Re-running keeps the campaign already in the database instead of adding a second one by name.
  const again = await runCli(importPath, []);
  assert.equal(again.code, 0, `the re-run failed:\n${again.output}`);
  assert.equal((await sql('select count(*)::int as n from campaigns'))[0].n, 1,
    'a re-run must not import the same name-keyed campaign twice');
});

test('a draft naming a campaign that is not there rolls the whole import back: exit 1, nothing written, the line and the name in the message', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [{ id: 'ann', name: 'Ann', network: 'x' }],
    drafts: [
      { network: 'x', kind: 'post', body: 'first, on its own' },
      { network: 'x', kind: 'post', body: 'second, names a campaign nobody has', campaign: 'Nope' },
    ],
  });

  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 1, `an unknown campaign name must exit 1, got ${imported.code}:\n${imported.output}`);
  assert.match(imported.output, /drafts\.jsonl line 2/, 'the refusal must name the line the bad record sits on');
  assert.match(imported.output, /Nope/, 'the refusal must name the campaign');

  assert.deepEqual(await counts(), { p: 0, c: 0, d: 0 },
    'a refused import must write nothing: the person on line 1 is rolled back with the draft on line 2');
});

test('an id-less draft imported twice leaves one row, and the second run reports the skipped duplicate', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({ drafts: [{ network: 'x', kind: 'post', body: 'the same text' }] });

  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `the first import failed:\n${first.output}`);
  assert.equal(await draftCount(), 1, 'the first import must insert the draft');

  const second = await runCli(importPath, []);
  assert.equal(second.code, 0, `the second import must still exit 0:\n${second.output}`);
  assert.equal(await draftCount(), 1, 'the second import inserted a second copy of an id-less draft');
  assert.match(second.output, /skipped 1 duplicate draft without an id/,
    'the re-run must report how many id-less duplicates it skipped');
});

test('an id-less draft may only be draft or waiting: approved and sent roll the import back with nothing written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  for (const status of ['approved', 'sent']) {
    writeFiles({ drafts: [{ network: 'x', kind: 'post', body: `arrives as ${status}`, status }] });
    const imported = await runCli(importPath, []);
    assert.equal(imported.code, 1, `an id-less draft with status "${status}" must be refused:\n${imported.output}`);
    assert.match(imported.output, /drafts\.jsonl line 1/, 'the refusal must name the line');
    assert.ok(imported.output.includes(status), `the refusal must name the status "${status}"`);
    assert.equal(await draftCount(), 0, `the refused "${status}" draft was written`);
  }

  // The two statuses the queue owns are the ones an operator may hand over.
  for (const status of ['draft', 'waiting']) {
    await reset();
    writeFiles({ drafts: [{ network: 'x', kind: 'post', body: `arrives as ${status}`, status }] });
    const imported = await runCli(importPath, []);
    assert.equal(imported.code, 0, `an id-less draft with status "${status}" must import:\n${imported.output}`);
    assert.equal((await sql('select status from drafts'))[0].status, status);
  }
});

test('campaign and campaign_id that disagree roll the import back with nothing written', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    campaigns: [{ id: 5, name: 'Beta' }],
    drafts: [{ network: 'x', kind: 'post', body: 'names two different campaigns', campaign: 'Beta', campaign_id: 99 }],
  });

  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 1, `a disagreeing campaign and campaign_id must exit 1, got ${imported.code}:\n${imported.output}`);
  assert.match(imported.output, /drafts\.jsonl line 1/, 'the refusal must name the line');
  assert.match(imported.output, /Beta/, 'the refusal must name the campaign');
  assert.deepEqual(await counts(), { p: 0, c: 0, d: 0 }, 'a refused import must write nothing, the campaign included');
});

const templateCount = async () => (await sql('select count(*)::int as n from templates'))[0].n;

test('a template without an id names its campaign by a name imported in the same run, lands waiting, and a re-run inserts 0 and keeps a revised body', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    campaigns: [{ name: 'Alpha' }],
    templates: [{ campaign: 'Alpha', name: 'intro', network: 'linkedin', kind: 'connect', body: 'Hi {{first_name}}, saw your post on {{topic}}.' }],
  });

  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `import failed:\n${first.output}`);
  const row = (await sql('select t.campaign_id, c.name as campaign, t.name, t.network, t.kind, t.status, t.approved_at, t.created_at from templates t join campaigns c on c.id = t.campaign_id'))[0];
  assert.equal(row?.campaign, 'Alpha', 'the template must point at the campaign it named');
  assert.deepEqual([row.name, row.network, row.kind, row.status], ['intro', 'linkedin', 'connect', 'waiting'],
    'a template without a status must come in as waiting');
  assert.equal(row.approved_at, null, 'the bulk path must not stamp an approval');
  assert.ok(row.created_at, 'a template without a created_at must still get one');
  assert.doesNotMatch(first.output, /skipped \d+ template/, 'a first run skips nothing');

  // The operator revises the template in the database; a re-run of the same file must keep that.
  await sql(`update templates set body = 'revised in the database' where name = 'intro'`);
  const second = await runCli(importPath, []);
  assert.equal(second.code, 0, `the re-run failed:\n${second.output}`);
  assert.equal(await templateCount(), 1, 'a re-run inserted the same (campaign, name) template again');
  assert.equal((await sql('select body from templates'))[0].body, 'revised in the database',
    'a re-run must keep the template as the operator has it, not overwrite it');
  assert.match(second.output, /skipped 1 template without an id/, 'the re-run must report the skipped template');
  assert.match(second.output, /"t":"1"|"t":1/, 'the imported: line must still count the templates table');
});

test('a template without an id also resolves a campaign that is already in the database, and a matching campaign_id is accepted', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({ campaigns: [{ id: 7, name: 'Beta' }] });
  assert.equal((await runCli(importPath, [])).code, 0);
  writeFiles({ templates: [{ campaign: 'Beta', campaign_id: 7, name: 'dm1', network: 'x', kind: 'dm', body: 'plain text', status: 'draft' }] });
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const row = (await sql('select campaign_id, status from templates'))[0];
  assert.deepEqual([String(row.campaign_id), row.status], ['7', 'draft']);
});

test('a bad template without an id rolls the whole import back, naming the line: unknown campaign, approved, malformed placeholder, bad kind, bad network, disagreeing campaign_id, missing key', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const good = { campaign: 'Alpha', name: 'fine', network: 'x', kind: 'post', body: 'ok {{first_name}}' };
  const cases = [
    ['an unknown campaign name', { ...good, name: 'bad', campaign: 'Nope' }, /Nope/],
    ['status approved', { ...good, name: 'bad', status: 'approved' }, /approved/],
    ['a malformed placeholder', { ...good, name: 'bad', body: 'Hi {{First Name}}' }, /\{\{First Name\}\}/],
    ['a bad kind', { ...good, name: 'bad', kind: 'tweet' }, /kind "tweet"/],
    ['a bad network', { ...good, name: 'bad', network: 'myspace' }, /network "myspace"/],
    ['a campaign_id that disagrees with the name', { ...good, name: 'bad', campaign_id: 99 }, /Alpha/],
    ['a missing body', { campaign: 'Alpha', name: 'bad', network: 'x', kind: 'post' }, /"body"/],
  ];
  for (const [label, bad, expected] of cases) {
    await reset();
    writeFiles({
      people: [{ id: 'ann', name: 'Ann', network: 'x' }],
      campaigns: [{ name: 'Alpha' }],
      templates: [good, bad],
    });
    const imported = await runCli(importPath, []);
    assert.equal(imported.code, 1, `${label} must exit 1, got ${imported.code}:\n${imported.output}`);
    assert.match(imported.output, /rolled back/, `${label}: not a rollback`);
    assert.match(imported.output, /templates\.jsonl line 2/, `${label}: the refusal must name the line`);
    assert.match(imported.output, expected, `${label}: the refusal must name the offender`);
    assert.doesNotMatch(imported.output, /violates check constraint/, `${label}: a raw CHECK error leaked out`);
    assert.deepEqual(await counts(), { p: 0, c: 0, d: 0 }, `${label}: the import must write nothing`);
    assert.equal(await templateCount(), 0, `${label}: the good template on line 1 must be rolled back too`);
  }
});

test('a template WITH an id still restores every column, status and approval included', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    campaigns: [{ id: 3, name: 'Gamma' }],
    templates: [{ id: 41, campaign_id: 3, name: 'restored', network: 'reddit', kind: 'reply', body: 'dumped body',
      status: 'approved', approved_at: '2026-01-02T03:04:05Z', created_at: '2026-01-01T00:00:00Z' }],
  });
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const row = (await sql('select id, campaign_id, name, status, approved_at, created_at from templates'))[0];
  assert.equal(String(row.id), '41');
  assert.equal(row.status, 'approved', 'a restore keeps the status as dumped');
  assert.equal(row.approved_at.toISOString(), '2026-01-02T03:04:05.000Z');
  assert.equal(row.created_at.toISOString(), '2026-01-01T00:00:00.000Z');
  assert.doesNotMatch(imported.output, /skipped \d+ template/);
});
