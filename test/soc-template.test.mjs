// Pins the template record — `templates` and `template` in bin/soc.mjs, the `templates` table of
// schema.sql, and its legs in `soc export` / bin/import.mjs.
//
// What it is for. A message that is written once for forty targets had nowhere to live: Scout had
// no template record at all, so forty targets cost forty drafts and forty approvals. This slice
// files ONLY the storage seam. A template is a stored text with `{{field}}` placeholders, a
// network, a kind and a review status; no `soc` command approves it (a human does, on the web page
// /queue/templates/), nothing renders a draft from it and nothing substitutes a placeholder, and "one text, one approval" — the web queue's approve
// updates exactly one `drafts` row — is untouched. The assertions below are about ROWS and EXIT
// CODES, never about stdout prose, except where the prose is the contract (the refusal that names
// the offending token).
//
// Two groups, the convention of test/soc-add-status-guard.test.mjs:
//
//   1. no database. Every usage and state refusal that fires before the first query is pinned with
//      a dummy DATABASE_URL, so it runs everywhere: a refusal must reach no database at all.
//   2. a real Postgres (scratch databases created from schema.sql and dropped again). DSN search
//      order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres these are
//      skipped honestly.
//
// The export/import round trip is in the second group on purpose. scout-98 found a column silently
// dropped on restore (exit 0, value gone): `soc export` is `select *` and bin/import.mjs inserts an
// explicit column list, so a new column is exported for free and lost on the way back unless the
// restore leg names it. The round trip below compares EVERY column of EVERY template row, the
// `status` and `approved_at` of an approved row and the sequence included.
//
// Run: npm test   (or: node --test test/soc-template.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const importPath = path.join(repoRoot, 'bin', 'import.mjs');

// --- no database: every refusal that precedes the first query ---------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) =>
  spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });

// A well-formed call; each refusal test changes one thing.
const GOOD = ['template', '--campaign', 'Alpha', '--name', 'intro', '--network', 'linkedin',
  '--kind', 'connect', '--body', 'Hi {{first_name}}, saw your post on {{topic}}.'];
const without = flag => {
  const i = GOOD.indexOf(flag);
  return [...GOOD.slice(0, i), ...GOOD.slice(i + 2)];
};
const withValue = (flag, value) => {
  const a = [...GOOD];
  a[a.indexOf(flag) + 1] = value;
  return a;
};

test('help lists templates and template with the flags they take', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  const list = lines.find(l => l.startsWith('templates '));
  const one = lines.find(l => l.startsWith('template '));
  assert.ok(list, 'help should carry a templates line');
  assert.ok(one, 'help should carry a template line');
  assert.match(list, /--campaign/);
  for (const f of ['--campaign', '--name', '--network', '--kind', '--body-file', '--status draft|waiting']) {
    assert.ok(one.includes(f), `the template help line should name ${f}: ${one}`);
  }
  assert.match(one, /approved/, 'the help should say what happens to an approved template on revision');
});

for (const flag of ['--campaign', '--name', '--network', '--kind', '--body']) {
  test(`template without ${flag} is a usage refusal (exit 2) that never reaches the database`, () => {
    const r = socDummy(...without(flag));
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), /^required: /);
  });
}

test('an unknown --kind is refused (exit 2) naming the value', () => {
  const r = socDummy(...withValue('--kind', 'story'));
  assert.equal(r.status, 2);
  assert.equal(r.stdout.toString(), '');
  assert.match(r.stderr.toString(), /--kind "story": expected post, comment, reply, thread, connect, dm/);
});

// The offending token is named on stderr, exactly as the operator typed it.
const MALFORMED = [
  ['unclosed', 'Hi {{first_name, welcome', '{{first_name,'],
  ['unopened', 'Hi first_name}} welcome', 'first_name}}'],
  ['capitalised field', 'Hi {{Name}}', '{{Name}}'],
  ['space inside', 'Hi {{ name }}', '{{ name }}'],
  ['empty', 'Hi {{}} there', '{{}}'],
  ['leading digit', 'Hi {{1st}}', '{{1st}}'],
  ['hyphen', 'Hi {{first-name}}', '{{first-name}}'],
  ['triple brace', 'Hi {{{name}}}', '{{{name}}}'],
  ['one good one bad', '{{ok}} and {{bad name}}', '{{bad name}}'],
];
for (const [label, body, token] of MALFORMED) {
  test(`a malformed placeholder (${label}) is refused with exit 2 naming ${token}`, () => {
    const r = socDummy(...withValue('--body', body));
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.ok(r.stderr.toString().includes(`"${token}"`), `stderr should name ${token}:\n${r.stderr}`);
  });
}

test('a malformed placeholder in --body-file is refused the same way', () => {
  const f = path.join(os.tmpdir(), `soc-template-body-${process.pid}.txt`);
  fs.writeFileSync(f, 'line one\nHi {{first_name\n');
  try {
    const args = without('--body');
    const r = socDummy(...args, '--body-file', f);
    assert.equal(r.status, 2);
    assert.match(r.stderr.toString(), /"\{\{first_name"/);
  } finally {
    fs.rmSync(f, { force: true });
  }
});

for (const status of ['approved', 'sent', 'skipped', 'bogus', 'Approved', '']) {
  const shown = status === '' ? '(empty)' : status;
  test(`template --status ${shown} is refused with exit 3 before the database`, () => {
    const r = socDummy(...GOOD, '--status', status);
    assert.equal(r.status, 3, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.equal(r.stderr.toString(),
      `status "${status}" cannot be set on a template: a template is created and revised as draft or waiting\n`);
  });
}

test('a trailing --status with no value is refused rather than ignored', () => {
  const r = socDummy(...GOOD, '--status');
  assert.equal(r.status, 3);
  assert.match(r.stderr.toString(), /cannot be set on a template/);
});

test('templates with a trailing --campaign is a usage refusal (exit 2), not the whole list', () => {
  const r = socDummy('templates', '--campaign');
  assert.equal(r.status, 2);
  assert.equal(r.stdout.toString(), '');
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_template_test_${process.pid}`;
const RESTORE_DB = `scout_soc_template_restore_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let restoreUrl = null;  // DSN of the fresh database the round trip restores into
let adminClient = null; // kept open: create/drop the databases
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-template-export-'));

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

const dsnFor = db => {
  const u = new URL(adminUrl);
  u.pathname = `/${db}`;
  return u.toString();
};

// Run a CLI against the given database. stdout and stderr are kept apart: which stream a
// message goes to is part of the contract.
function run(script, args, url = dbUrl) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: url, SCOUT_DATA_DIR: exportDir },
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
const soc = args => run(socPath, args);

const sql = async (text, params = [], url = dbUrl) => {
  const c = new pg.Client({ connectionString: url });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};
const templateCount = async () => Number((await sql('select count(*)::int as n from templates'))[0].n);

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  for (const db of [SCRATCH_DB, RESTORE_DB]) {
    await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.query(`create database ${db}`);
  }
  dbUrl = dsnFor(SCRATCH_DB);
  restoreUrl = dsnFor(RESTORE_DB);
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
  for (const name of ['Alpha', 'Beta']) {
    const c = await soc(['campaign', '--name', name]);
    assert.equal(c.code, 0, `soc campaign failed:\n${c.output}`);
  }
});

after(async () => {
  fs.rmSync(exportDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    for (const db of [SCRATCH_DB, RESTORE_DB]) await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const campaignId = async name => (await sql('select id from campaigns where name = $1', [name]))[0].id;
const tpl = (campaign, name, extra = []) => soc(['template', '--campaign', campaign, '--name', name,
  '--network', 'linkedin', '--kind', 'connect', '--body', 'Hi {{first_name}}', ...extra]);
const stored = async (campaign, name) => (await sql(
  `select t.* from templates t join campaigns c on c.id = t.campaign_id where c.name = $1 and t.name = $2`,
  [campaign, name]))[0];

test('migrate creates the templates table and applying the schema twice is harmless', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const again = await soc(['migrate']);
  assert.equal(again.code, 0, `a second soc migrate failed:\n${again.output}`);
  const cols = (await sql(`select column_name from information_schema.columns where table_name = 'templates' order by ordinal_position`))
    .map(r => r.column_name);
  assert.deepEqual(cols, ['id', 'campaign_id', 'name', 'network', 'kind', 'body', 'status', 'approved_at', 'created_at']);
});

test('a new template is stored as waiting with its campaign, network, kind and the body verbatim', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['template', '--campaign', 'Alpha', '--name', 'intro', '--network', 'x', '--kind', 'dm',
    '--body', 'Hi {{first_name}}, about {{topic_2}}.']);
  assert.equal(r.code, 0, `soc template failed:\n${r.output}`);
  const printed = JSON.parse(r.stdout);
  assert.equal(printed.status, 'waiting');
  assert.equal(printed.approved_at, null);
  const row = await stored('Alpha', 'intro');
  assert.equal(String(row.campaign_id), String(await campaignId('Alpha')));
  assert.equal(row.network, 'x');
  assert.equal(row.kind, 'dm');
  assert.equal(row.status, 'waiting');
  assert.equal(row.approved_at, null);
  // The placeholders are stored exactly as typed: nothing substitutes them.
  assert.equal(row.body, 'Hi {{first_name}}, about {{topic_2}}.');
});

test('--status draft creates the template as draft', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await tpl('Alpha', 'drafty', ['--status', 'draft']);
  assert.equal(r.code, 0, r.output);
  assert.equal((await stored('Alpha', 'drafty')).status, 'draft');
});

test('a campaign is named by id or by name, and both reach the same row', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const id = await campaignId('Alpha');
  const r = await soc(['template', '--campaign', String(id), '--name', 'intro', '--network', 'x', '--kind', 'dm', '--body', 'by id']);
  assert.equal(r.code, 0, r.output);
  assert.equal((await stored('Alpha', 'intro')).body, 'by id', 'naming the campaign by id revised the by-name row');
  assert.equal((await sql(`select count(*)::int as n from templates where name = 'intro' and campaign_id = $1`, [id]))[0].n, 1);
});

test('the same name in another campaign is a separate template', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await tpl('Beta', 'intro');
  assert.equal(r.code, 0, r.output);
  assert.equal((await sql(`select count(*)::int as n from templates where name = 'intro'`))[0].n, 2);
});

test('revising by (campaign, name) keeps the id and the status, replaces network, kind and body, and adds no row', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const created = JSON.parse((await tpl('Alpha', 'revisable', ['--status', 'draft'])).stdout);
  const before = await templateCount();
  const r = await soc(['template', '--campaign', 'Alpha', '--name', 'revisable', '--network', 'reddit', '--kind', 'reply', '--body', 'second {{x}}']);
  assert.equal(r.code, 0, r.output);
  assert.equal(await templateCount(), before, 'a revision must not add a row');
  const row = await stored('Alpha', 'revisable');
  assert.equal(String(row.id), String(created.id));
  assert.equal(row.status, 'draft', 'a revision without --status keeps the status');
  assert.equal([row.network, row.kind, row.body].join('|'), 'reddit|reply|second {{x}}');
  assert.deepEqual(row.created_at, new Date(created.created_at), 'a revision keeps created_at');
});

test('revising the body of an approved template resets it to waiting and clears approved_at', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await tpl('Alpha', 'was-approved');
  // No command reaches `approved` today; the state is set by hand, which is what a later
  // approval seam would do.
  await sql(`update templates set status = 'approved', approved_at = now() where name = 'was-approved'`);
  assert.equal((await stored('Alpha', 'was-approved')).status, 'approved');
  const r = await soc(['template', '--campaign', 'Alpha', '--name', 'was-approved', '--network', 'linkedin', '--kind', 'connect', '--body', 'new text']);
  assert.equal(r.code, 0, r.output);
  const row = await stored('Alpha', 'was-approved');
  assert.equal(row.status, 'waiting');
  assert.equal(row.approved_at, null);
  assert.equal(row.body, 'new text');
});

test('revising an approved template with --status draft lands in draft with approved_at cleared', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await tpl('Alpha', 'approved-to-draft');
  await sql(`update templates set status = 'approved', approved_at = now() where name = 'approved-to-draft'`);
  const r = await tpl('Alpha', 'approved-to-draft', ['--status', 'draft']);
  assert.equal(r.code, 0, r.output);
  const row = await stored('Alpha', 'approved-to-draft');
  assert.equal(row.status, 'draft');
  assert.equal(row.approved_at, null);
});

test('an unknown campaign is refused with a message and exit 3, and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await templateCount();
  for (const ref of ['Nope', '987654', '99999999999999999999999']) {
    const r = await tpl(ref, 'orphan');
    assert.equal(r.code, 3, `campaign «${ref}» must exit 3, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '');
    assert.ok(r.stderr.includes(`no campaign "${ref}"`), r.stderr);
    assert.ok(!/foreign key|violates|error:/i.test(r.stderr), `not a bare database error: ${r.stderr}`);
  }
  assert.equal(await templateCount(), before);
});

test('refused calls write nothing: bad status, bad placeholder, bad network', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await templateCount();
  const base = ['template', '--campaign', 'Alpha', '--name', 'refused', '--network', 'x', '--kind', 'post', '--body', 'ok'];
  for (const [flagName, value] of [['--status', 'approved'], ['--body', 'broken {{name'], ['--network', 'myspace']]) {
    const call = [...base];
    const i = call.indexOf(flagName);
    if (i >= 0) call[i + 1] = value; else call.push(flagName, value);
    const r = await soc(call);
    assert.notEqual(r.code, 0, `${flagName} ${value} should be refused`);
  }
  assert.equal(await templateCount(), before);
});

test('the database itself refuses a template outside the drafts vocabularies', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const cid = await campaignId('Alpha');
  // `network` takes its vocabulary from the `channels` table (a foreign key since the channels
  // table landed), so a network the table does not hold is a foreign-key violation now; `kind`
  // and `status` are still CHECKs and say so.
  for (const [network, kind, status, why] of [
    ['myspace', 'post', 'waiting', /violates foreign key constraint/],
    ['x', 'story', 'waiting', /check constraint/],
    ['x', 'post', 'sent', /check constraint/],
  ]) {
    await assert.rejects(
      sql(`insert into templates (campaign_id, name, network, kind, body, status) values ($1, 'chk', $2, $3, 'b', $4)`, [cid, network, kind, status]),
      why);
  }
});

test('templates lists every template with its campaign, the body shortened to 90 characters', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const long = 'x'.repeat(200);
  assert.equal((await soc(['template', '--campaign', 'Beta', '--name', 'long', '--network', 'x', '--kind', 'post', '--body', long])).code, 0);
  const r = await soc(['templates']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  assert.deepEqual(rows.map(x => Number(x.id)), rows.map(x => Number(x.id)).sort((a, b) => a - b), 'ordered by id');
  assert.deepEqual(Object.keys(rows[0]),
    ['id', 'campaign_id', 'campaign', 'name', 'network', 'kind', 'status', 'approved_at', 'body', 'created_at']);
  const longRow = rows.find(x => x.name === 'long');
  assert.equal(longRow.campaign, 'Beta');
  assert.equal(longRow.body, 'x'.repeat(90));
  assert.equal(rows.length, await templateCount());
});

test('templates --campaign narrows to one campaign, by name or by id, and refuses an unknown one', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const byName = JSON.parse((await soc(['templates', '--campaign', 'Beta'])).stdout);
  assert.ok(byName.length >= 2 && byName.every(x => x.campaign === 'Beta'));
  const byId = JSON.parse((await soc(['templates', '--campaign', String(await campaignId('Beta'))])).stdout);
  assert.deepEqual(byId, byName);
  const bad = await soc(['templates', '--campaign', 'Nope']);
  assert.equal(bad.code, 3);
  assert.equal(bad.stdout, '', 'an unknown campaign must not read as an empty list');
  assert.match(bad.stderr, /no campaign "Nope"/);
});

test('a template never touches drafts: no draft is created and none is approved', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.deepEqual(await sql('select id from drafts'), []);
  const approved = await soc(['approved']);
  assert.deepEqual(JSON.parse(approved.stdout), []);
});

test('soc export writes templates.jsonl with every column of every row', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['export']);
  assert.equal(r.code, 0, r.output);
  const lines = fs.readFileSync(path.join(exportDir, 'templates.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
  assert.equal(lines.length, await templateCount());
  assert.deepEqual(Object.keys(lines[0]),
    ['id', 'campaign_id', 'name', 'network', 'kind', 'body', 'status', 'approved_at', 'created_at']);
});

// The round trip. Seed the source with rows that make a dropped column visible: an APPROVED template
// carrying an approved_at (a restore that took the column defaults would come back `waiting`, with no
// stamp), a draft, a multi-line body with non-ASCII text, and ids that are not 1..n.
test('export then import into a fresh database restores every template column, and moves the sequence', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await tpl('Alpha', 'rt-approved')).code, 0);
  await sql(`update templates set status = 'approved', approved_at = '2026-01-02T03:04:05Z' where name = 'rt-approved'`);
  const multi = await soc(['template', '--campaign', 'Beta', '--name', 'rt-multi', '--network', 'reddit', '--kind', 'thread',
    '--body', 'Привіт {{first_name}},\n\nsecond "quoted" line\n---\nthird {{topic}}', '--status', 'draft']);
  assert.equal(multi.code, 0, multi.output);
  await sql(`update templates set id = id + 500 where name = 'rt-multi'`);

  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql('select * from templates order by id');
  assert.ok(source.some(r => r.status === 'approved' && r.approved_at), 'fixture: an approved row with a stamp');
  assert.ok(source.length >= 5);

  const migrated = await run(socPath, ['migrate'], restoreUrl);
  assert.equal(migrated.code, 0, migrated.output);
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.match(restored.stdout, /"t":"\d+"/, 'the imported: line counts the templates');

  const target = await sql('select * from templates order by id', [], restoreUrl);
  assert.deepEqual(JSON.parse(JSON.stringify(target)), JSON.parse(JSON.stringify(source)),
    'every column of every template must come back exactly as it was');
  assert.deepEqual(
    (await sql('select id, name from campaigns order by id', [], restoreUrl)),
    (await sql('select id, name from campaigns order by id')),
    'the campaigns the templates name came back with the same ids');

  // The sequence moved past the restored ids: the next template does not collide with one.
  const next = await run(socPath, ['template', '--campaign', 'Alpha', '--name', 'after-restore', '--network', 'x', '--kind', 'post', '--body', 'new'], restoreUrl);
  assert.equal(next.code, 0, next.output);
  assert.ok(Number(JSON.parse(next.stdout).id) > Math.max(...source.map(r => Number(r.id))));

  // Re-running the restore is harmless and changes nothing.
  const again = await run(importPath, [], restoreUrl);
  assert.equal(again.code, 0, again.output);
  assert.equal((await sql('select count(*)::int as n from templates', [], restoreUrl))[0].n, source.length + 1);
});

test('importing a template that names no existing campaign rolls the whole restore back', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-template-bad-'));
  try {
    fs.writeFileSync(path.join(dir, 'templates.jsonl'), JSON.stringify({
      id: 99999, campaign_id: 424242, name: 'x', network: 'x', kind: 'post', body: 'b', status: 'waiting', approved_at: null,
      created_at: '2026-01-01T00:00:00Z',
    }) + '\n');
    const r = await new Promise((resolve, reject) => {
      const c = spawn(process.execPath, [importPath, '--dir', dir], { env: { ...process.env, DATABASE_URL: restoreUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
      let out = '';
      c.stdout.on('data', d => { out += d; });
      c.stderr.on('data', d => { out += d; });
      c.on('exit', code => resolve({ code, out }));
      c.on('error', reject);
    });
    assert.equal(r.code, 1, r.out);
    assert.match(r.out, /rolled back/);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});

// --- the network vocabulary is the `channels` table (scout-354) -----------------------------
//
// `soc template` reads the vocabulary from the table (lib/channels.mjs#channelNames), not from a
// literal list: the refusal names the table's own rows, and a channel added as a row is accepted
// with no code change. These run in the real-Postgres group on purpose -- the refusal is a
// database read, so the old no-database pin of it was moved here. The usage refusals above stay
// in the no-database group and still reach no database: the network check runs after every one
// of them (bin/soc.mjs#commands.template), which the --kind test below pins against a live
// database too. The importer's half of the same vocabulary is pinned in
// test/import-operator-records.test.mjs.

test('an unknown --network is refused (exit 2) naming the channels table\'s four seed rows, and writes nothing',
  T, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await templateCount();
    const r = await soc(withValue('--network', 'myspace'));
    assert.equal(r.code, 2, `got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '');
    assert.match(r.stderr, /--network "myspace": expected email, linkedin, reddit, x/,
      'the refusal must list the table\'s own rows, in the order the table holds them (by name)');
    assert.equal(await templateCount(), before, 'a refused call must write nothing');
  });

test('the no-database usage refusals still precede the network check: an unknown --kind wins over an unknown --network',
  T, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const both = [...GOOD];
    both[both.indexOf('--kind') + 1] = 'story';
    both[both.indexOf('--network') + 1] = 'myspace';
    const r = await soc(both);
    assert.equal(r.code, 2, `got ${r.code}:\n${r.output}`);
    assert.match(r.stderr, /--kind "story"/, 'the kind refusal must fire before the network check reads the table');
    assert.doesNotMatch(r.stderr, /--network "myspace"/);
  });

test('soc template --network email stores a row: the fourth seed the old literal list refused', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['template', '--campaign', 'Alpha', '--name', 'by-email', '--network', 'email',
    '--kind', 'dm', '--body', 'Hello {{first_name}}, here is {{topic}}.']);
  assert.equal(r.code, 0, `soc template failed:\n${r.output}`);
  const row = await stored('Alpha', 'by-email');
  assert.equal(row.network, 'email');
  assert.equal(row.kind, 'dm');
  assert.equal(row.body, 'Hello {{first_name}}, here is {{topic}}.');
});

test('a channel added as a row is accepted by soc template with no code change, while myspace is still exit 2',
  T, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await sql(`insert into channels (name, label) values ('mastodon', 'Mastodon')`);
    const r = await soc(['template', '--campaign', 'Alpha', '--name', 'toot', '--network', 'mastodon',
      '--kind', 'post', '--body', 'Toot {{first_name}}.']);
    assert.equal(r.code, 0, `a channel that exists only as a row must be accepted:\n${r.output}`);
    const row = await stored('Alpha', 'toot');
    assert.equal(row.network, 'mastodon');

    // myspace is still refused, and the refusal now names the operator's row too -- it is the
    // table's own content, never a list a code change has to keep true.
    const before = await templateCount();
    const bad = await soc(withValue('--network', 'myspace'));
    assert.equal(bad.code, 2, `got ${bad.code}:\n${bad.output}`);
    assert.match(bad.stderr, /--network "myspace": expected email, linkedin, mastodon, reddit, x/);
    assert.equal(await templateCount(), before);
  });
