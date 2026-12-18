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
//   * an interaction without `id` is past contact history: required network, direction, kind and ts,
//     checked (incl. that a `person` exists) before it is written, id derived from its content
//     (lib/interaction-id.mjs), `on conflict do nothing` so a re-run inserts 0; draft_id, in_reply_to,
//     addon and stats are refused on it; an `in` row gets the id `soc inbound` derives; a row WITH
//     an id still restores;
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

// ---- interactions without an id: operator-written contact history --------------------------------------

const interactionRows = () => sql('select id, ts, network, direction, kind, person, post_url, parent_url, text, note, draft_id, in_reply_to, addon, stats from interactions order by id');

test('id-less in and out interactions import with derived ids, approximate ts kept as text, and a re-run inserts 0 and reports the skip', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [{ id: 'ann', name: 'Ann', network: 'linkedin' }],
    interactions: [
      { network: 'linkedin', direction: 'out', kind: 'comment', ts: '2026-03-02 09:30', person: 'ann', post_url: 'https://example.test/p/1', text: 'Nice post', note: 'from my notes' },
      { network: 'linkedin', direction: 'in', kind: 'reply', ts: '~2026-03', person: 'ann', text: 'Thanks!', parent_url: 'https://example.test/p/1' },
      { network: 'x', direction: 'out', kind: 'dm', ts: '2026-01-05' },
    ],
  });
  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `import failed:\n${first.output}`);
  assert.doesNotMatch(first.output, /skipped \d+ interaction/);
  const rows = await interactionRows();
  assert.equal(rows.length, 3);
  const byDir = Object.fromEntries(rows.map(r => [r.direction + r.network, r]));
  assert.match(byDir.outlinkedin.id, /^li-out-202603020930-[0-9a-f]{12}$/);
  assert.match(byDir.inlinkedin.id, /^li-in-202603-[0-9a-f]{12}$/);
  assert.match(byDir.outx.id, /^x-out-20260105-[0-9a-f]{12}$/);
  assert.equal(byDir.inlinkedin.ts, '~2026-03', 'ts is kept as text exactly as written');
  assert.equal(byDir.outlinkedin.note, 'from my notes');
  assert.equal(byDir.inlinkedin.parent_url, 'https://example.test/p/1');
  assert.equal(byDir.outx.person, null);
  assert.ok(rows.every(r => r.draft_id === null && r.in_reply_to === null && r.addon === null && r.stats === null));

  const again = await runCli(importPath, []);
  assert.equal(again.code, 0, `re-run failed:\n${again.output}`);
  assert.match(again.output, /skipped 3 interactions without an id \(already present\)/);
  assert.deepEqual((await interactionRows()).map(r => r.id), rows.map(r => r.id), 're-run inserts nothing');
});

test('a bad id-less interaction rolls the whole import back naming interactions.jsonl line N: unknown person, bad network, bad direction, missing kind, missing ts, each refused key', { timeout: 180_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const good = { network: 'x', direction: 'out', kind: 'comment', ts: '2026-01-01 10:00', text: 'ok' };
  const cases = [
    ['an unknown person', { ...good, text: 'b', person: 'nobody' }, /person "nobody"/],
    ['a bad network', { ...good, text: 'b', network: 'myspace' }, /network "myspace"/],
    ['a bad direction', { ...good, text: 'b', direction: 'sideways' }, /direction "sideways"/],
    ['a missing kind', { network: 'x', direction: 'in', ts: '2026-01-01', text: 'b' }, /"kind"/],
    ['a missing ts', { network: 'x', direction: 'in', kind: 'reply', text: 'b' }, /"ts"/],
    ['a draft_id', { ...good, text: 'b', draft_id: 1 }, /"draft_id"/],
    ['an in_reply_to', { ...good, text: 'b', in_reply_to: 'x-out-1-abc' }, /"in_reply_to"/],
    ['an addon', { ...good, text: 'b', addon: 'foo' }, /"addon"/],
    ['stats', { ...good, text: 'b', stats: { likes: 1 } }, /"stats"/],
  ];
  for (const [label, bad, expected] of cases) {
    await reset();
    writeFiles({ people: [{ id: 'ann', name: 'Ann', network: 'x' }], interactions: [good, bad] });
    const imported = await runCli(importPath, []);
    assert.equal(imported.code, 1, `${label} must exit 1, got ${imported.code}:\n${imported.output}`);
    assert.match(imported.output, /rolled back/, `${label}: not a rollback`);
    assert.match(imported.output, /interactions\.jsonl line 2/, `${label}: the refusal must name the line`);
    assert.match(imported.output, expected, `${label}: the refusal must name the offender`);
    assert.doesNotMatch(imported.output, /violates (check|not-null) constraint/, `${label}: a raw database error leaked out`);
    assert.equal((await counts()).p, 0, `${label}: the people leg must be rolled back too`);
    assert.equal((await interactionRows()).length, 0, `${label}: the good row on line 1 must be rolled back too`);
  }
});

test('an id-less interaction may name a person imported in the same run', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [{ id: 'bob', name: 'Bob', network: 'reddit' }],
    interactions: [{ network: 'reddit', direction: 'in', kind: 'reply', ts: '2026-02-02', person: 'bob', text: 'hello' }],
  });
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  assert.equal((await interactionRows())[0].person, 'bob');
});

test('an interaction WITH an id still restores unchanged, in_reply_to included, beside an id-less one', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({
    people: [{ id: 'ann', name: 'Ann', network: 'x' }],
    interactions: [
      { id: 'reply-1', ts: '2026-01-02 03:04', network: 'x', direction: 'in', kind: 'reply', person: 'ann', post_url: 'u2',
        in_reply_to: 'sent-1', text: 'back', note: 'n', addon: null },
      { id: 'sent-1', ts: '2026-01-01 03:04', network: 'x', direction: 'out', kind: 'comment', person: 'ann', post_url: 'u1',
        text: 'first', stats: { likes: 2 } },
      { network: 'x', direction: 'out', kind: 'dm', ts: '2025-12-01', person: 'ann', text: 'older' },
    ],
  });
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const rows = Object.fromEntries((await interactionRows()).map(r => [r.id, r]));
  assert.equal(rows['reply-1'].in_reply_to, 'sent-1');
  assert.equal(rows['reply-1'].ts, '2026-01-02 03:04');
  assert.deepEqual(rows['sent-1'].stats, { likes: 2 });
  assert.equal(Object.keys(rows).length, 3);
  assert.doesNotMatch(imported.output, /skipped \d+ interaction/);
});

test('an id-less in row derives the same id as soc inbound for the same fields, so a later report is a no-op, and out differs only by the direction segment', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const row = { network: 'linkedin', direction: 'in', kind: 'reply', ts: '2026-03-02 09:30', person: 'ann',
    post_url: 'https://example.test/p/9', text: 'Sounds great' };
  writeFiles({
    people: [{ id: 'ann', name: 'Ann', network: 'linkedin' }],
    interactions: [row, { ...row, direction: 'out' }],
  });
  const imported = await runCli(importPath, []);
  assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
  const ids = (await interactionRows()).map(r => r.id).sort();
  assert.equal(ids.length, 2);
  const [inId, outId] = ids.sort((a, b) => (a.includes('-in-') ? -1 : 1));
  assert.equal(outId, inId.replace('-in-', '-out-'), 'both directions digest the same content fields');

  const reported = await runCli(socPath, ['inbound', '--network', 'linkedin', '--person', 'ann', '--url', row.post_url,
    '--text', row.text, '--ts', row.ts]);
  assert.equal(reported.code, 0, `soc inbound failed:\n${reported.output}`);
  const result = JSON.parse(reported.output);
  assert.equal(result.id, inId, 'soc inbound derives the id the import wrote');
  assert.equal(result.inserted, false, 'the later report is a no-op, not a duplicate');
  assert.equal((await interactionRows()).length, 2);
});

test('people.created_at: a dump keeps each person\'s value through export -> truncate -> import, a record without created_at defaults to now, and a re-run moves nothing', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await sql(`insert into people (id,name,network,created_at) values ('old','Old','x','2024-03-05T10:00:00Z')`);
  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  const exportedRow = (await sql(`select created_at from people where id='old'`))[0].created_at;
  await reset();

  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `import failed:\n${first.output}`);
  const restored = (await sql(`select created_at from people where id='old'`))[0].created_at;
  assert.equal(restored.toISOString(), exportedRow.toISOString(), 'the restore must carry the dump\'s created_at, not the restore time');
  assert.equal(restored.toISOString(), '2024-03-05T10:00:00.000Z');

  // (b) an operator record without created_at lands at now(), not NULL and not rolled back.
  fs.appendFileSync(path.join(seedDir, 'people.jsonl'), JSON.stringify({ id: 'new', name: 'New', network: 'x' }) + '\n');
  const second = await runCli(importPath, []);
  assert.equal(second.code, 0, `import with a created_at-less record failed:\n${second.output}`);
  const fresh = (await sql(`select extract(epoch from (now() - created_at)) as age from people where id='new'`))[0];
  assert.ok(fresh.age !== null && Math.abs(Number(fresh.age)) < 30, `created_at should be about now, age ${fresh.age}s`);

  // (c) re-running the import leaves both rows' created_at where they were.
  const before = await sql(`select id, created_at from people order by id`);
  const third = await runCli(importPath, []);
  assert.equal(third.code, 0, `re-run failed:\n${third.output}`);
  assert.deepEqual(await sql(`select id, created_at from people order by id`), before, 're-running the import moved a created_at');
});

// ---- the network contact point of a person the import inserts (scout-412) -------------------------
//
// `soc migrate` backfills and `soc person` files each person's network contact point; the importer's
// people leg files it too, for the people it actually inserted, AFTER the contact_points leg.

const contactsOf = () => sql(`select person, channel, address, status, label, addon, created_at from contact_points order by person, channel`);

test('people.jsonl: a person with a profile gets a contact point at the trimmed profile, one without gets their id, and a re-run adds none', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({ people: [
    { id: 'with-profile', name: 'A', network: 'linkedin', profile: '  https://example.com/in/a  ', created_at: '2024-03-05T10:00:00Z' },
    { id: 'blank-profile', name: 'B', network: 'x', profile: '   ' },
    { id: 'no-profile', name: 'C', network: 'reddit' },
  ] });
  const first = await runCli(importPath, []);
  assert.equal(first.code, 0, `import failed:\n${first.output}`);
  const rows = await contactsOf();
  assert.deepEqual(rows.map(r => [r.person, r.channel, r.address, r.status, r.label, r.addon]), [
    ['blank-profile', 'x', 'blank-profile', 'active', null, null],
    ['no-profile', 'reddit', 'no-profile', 'active', null, null],
    ['with-profile', 'linkedin', 'https://example.com/in/a', 'active', null, null],
  ]);
  assert.equal(rows.find(r => r.person === 'with-profile').created_at.toISOString(), '2024-03-05T10:00:00.000Z',
    'the contact point carries the person\'s own created_at');

  const second = await runCli(importPath, []);
  assert.equal(second.code, 0, `re-run failed:\n${second.output}`);
  assert.deepEqual(await contactsOf(), rows, 'a re-run must add no contact point');
});

test('a restore of a dump with people.jsonl and explicit-id contact_points.jsonl restores exactly the dump\'s contact points, no extra row', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await sql(`insert into people (id,name,network,profile) values ('a','A','linkedin','https://example.com/in/a'), ('b','B','x','https://x.example/b')`);
  // the dump's own contact points: one at an address the operator corrected (not the profile), with a label
  await sql(`insert into contact_points (person,channel,address,label) values ('a','linkedin','https://example.com/in/a-corrected','work'), ('b','x','https://x.example/b',null)`);
  const exported = await runCli(socPath, ['export', '--dir', seedDir]);
  assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
  assert.ok(fs.readFileSync(path.join(seedDir, 'contact_points.jsonl'), 'utf8').includes('"id"'), 'the dump carries explicit contact point ids');
  const dumped = await sql(`select id, person, channel, address, label from contact_points order by id`);
  await reset();

  const restored = await runCli(importPath, []);
  assert.equal(restored.code, 0, `restore failed:\n${restored.output}`);
  assert.deepEqual(await sql(`select id, person, channel, address, label from contact_points order by id`), dumped,
    'ids and rows are exactly the dump\'s, nothing extra');
});

test('a person whose profile is already another person\'s address on that channel is stored, with no contact point, and the import exits 0', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  writeFiles({ people: [
    { id: 'first', name: 'First', network: 'linkedin', profile: 'https://example.com/in/shared' },
    { id: 'second', name: 'Second', network: 'linkedin', profile: 'HTTPS://example.com/in/shared' },
  ] });
  const run = await runCli(importPath, []);
  assert.equal(run.code, 0, `import failed:\n${run.output}`);
  assert.equal((await sql(`select count(*)::int n from people`))[0].n, 2, 'both people are stored');
  assert.deepEqual((await contactsOf()).map(r => r.person), ['first'], 'only the first holds the shared address');
});

// ---- the network vocabulary is the `channels` table (scout-354) ----------------------------------------
//
// The importer's id-less templates and interactions legs read the vocabulary from the channels
// table (lib/channels.mjs#channelNames) on the importer's own client, AFTER the channels restore
// leg has run -- so a channel added as a row, or one that exists only in the dump's
// channels.jsonl, is a valid network for the rows written in the same import, and a name the
// table holds nowhere is a named-line rollback. `channels` is deliberately NOT truncated by
// reset() (the vocabulary survives a data wipe, test/channels.test.mjs), so these tests manage
// their own channel rows and are placed last: nothing above them adds one, and the custom rows
// they leave behind cannot disturb the earlier refusals, which match on the name alone.

test('an id-less interaction on a channel added as a row imports, and myspace stays a named-line rollback',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    await sql(`insert into channels (name, label) values ('peertube', 'PeerTube')`);
    writeFiles({
      people: [{ id: 'pv', name: 'Peer Viewer', network: 'peertube' }],
      interactions: [{ network: 'peertube', direction: 'out', kind: 'comment', ts: '2026-03-03 10:00',
        person: 'pv', text: 'first on peertube' }],
    });
    const ok = await runCli(importPath, []);
    assert.equal(ok.code, 0, `import failed:\n${ok.output}`);
    const row = (await sql(`select id, network from interactions where person = 'pv'`))[0];
    assert.equal(row.network, 'peertube');
    assert.match(row.id, /^pe-out-2026030310/, 'the id is derived the usual way on the custom channel');

    // myspace is still refused, naming the line -- and the refusal is the table's own rows, the
    // operator's custom one included, not the three literals.
    writeFiles({ interactions: [{ network: 'myspace', direction: 'out', kind: 'comment', ts: '2026-03-03 10:01' }] });
    const bad = await runCli(importPath, []);
    assert.equal(bad.code, 1, `myspace must roll the import back, got ${bad.code}:\n${bad.output}`);
    assert.match(bad.output, /rolled back/);
    assert.match(bad.output, /interactions\.jsonl line 1/);
    assert.match(bad.output, /network "myspace": expected email, linkedin, peertube, reddit, x/);
    assert.doesNotMatch(bad.output, /violates foreign key/, 'the refusal must be the readable check, not a raw FK error');
    assert.equal((await sql(`select count(*)::int as n from interactions where network = 'myspace'`))[0].n, 0,
      'the refused row must not have been written');
  });

test('a channel only in channels.jsonl is valid for an operator template and interaction row in the same run, and refused when the channels leg is absent',
  { timeout: 120_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    await sql(`delete from channels where name = 'fosstodon'`);
    writeFiles({
      channels: [{ name: 'fosstodon', label: 'Fosstodon', created_at: '2026-03-01T00:00:00Z' }],
      campaigns: [{ name: 'Chan' }],
      templates: [{ campaign: 'Chan', name: 'intro', network: 'fosstodon', kind: 'post', body: 'Hi {{first_name}}' }],
      interactions: [{ network: 'fosstodon', direction: 'out', kind: 'comment', ts: '2026-03-04 11:00',
        text: 'first on fosstodon' }],
    });
    const ok = await runCli(importPath, []);
    assert.equal(ok.code, 0, `import failed:\n${ok.output}`);
    assert.deepEqual(await sql(`select name, label from channels where name = 'fosstodon'`),
      [{ name: 'fosstodon', label: 'Fosstodon' }], 'the dump-only channel came back');
    assert.equal((await sql(`select network from templates where name = 'intro'`))[0].network, 'fosstodon',
      'the operator template row on the dump-only channel was written in the same run');
    assert.match((await sql(`select id from interactions where network = 'fosstodon'`))[0].id, /^fo-out-/,
      'the operator interaction row on the dump-only channel was written in the same run');

    // The channels leg absent: the channel is neither in the dump nor the database, so the same
    // operator rows are refused -- the templates leg first, naming the line and the table's rows.
    // reset() first: the first run's interaction row still points at the channel, and channels is
    // deliberately not among the tables reset truncates.
    await reset();
    await sql(`delete from channels where name = 'fosstodon'`);
    fs.rmSync(path.join(seedDir, 'channels.jsonl'));
    const bad = await runCli(importPath, []);
    assert.equal(bad.code, 1,
      `a channel in neither the dump nor the database must roll the import back, got ${bad.code}:\n${bad.output}`);
    assert.match(bad.output, /rolled back/);
    assert.match(bad.output, /templates\.jsonl line 1/);
    assert.match(bad.output, /network "fosstodon": expected email, linkedin, peertube, reddit, x/);
    assert.equal(await templateCount(), 0, 'the template row must not have been written without its channel');
    assert.equal((await sql(`select count(*)::int as n from interactions where network = 'fosstodon'`))[0].n, 0);
  });
