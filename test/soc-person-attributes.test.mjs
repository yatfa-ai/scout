// Pins the per-target attribute store — `people.attributes` in schema.sql, the `--attr` / `--attrs` /
// `--unset` flags of `soc person` in bin/soc.mjs, and the people leg of `soc export` / bin/import.mjs.
//
// What it is for. A template's `{{first_name}}` had nowhere to come from: `people` held no
// per-target value. This slice files ONLY the storage seam. Nothing reads the column to render a
// draft, approve a template or send anything, and "one text, one approval" is untouched; the
// assertions are about ROWS and EXIT CODES, never stdout prose, except where the prose is the
// contract (a refusal that names the offending token).
//
// Two groups, the convention of test/soc-template.test.mjs:
//
//   1. no database. Every usage refusal fires before the first query and is pinned with a dummy
//      DATABASE_URL, so it runs everywhere: a refusal must reach no database at all.
//   2. a real Postgres (scratch databases created from schema.sql and dropped again). DSN search
//      order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres these skip honestly.
//
// The export/import round trip is in the second group on purpose. `soc export` is `select *` and
// bin/import.mjs inserts an explicit column list, so a new column is exported for free and lost on
// the way back (exit 0, value gone) unless the restore leg names it. Dropping `attributes` from the
// import leg fails the round trip below (the mutation check recorded on the ticket).
//
// Run: npm test   (or: node --test test/soc-person-attributes.test.mjs)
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

const BASE = ['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin'];

test('help documents the attribute flags on the person line', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const line = r.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('person '));
  assert.ok(line, 'help should carry a person line');
  for (const f of ['--attr', '--attrs', '--unset']) assert.ok(line.includes(f), `the person help line should name ${f}: ${line}`);
});

const REFUSALS = [
  ['an upper-case key in --attr', ['--attr', 'First=Ann'], /First/],
  ['a key starting with a digit in --attr', ['--attr', '1st=Ann'], /1st/],
  ['a key with a hyphen in --attr', ['--attr', 'first-name=Ann'], /first-name/],
  ['an empty key in --attr', ['--attr', '=Ann'], /=Ann/],
  ['an --attr with no "="', ['--attr', 'first_name'], /first_name/],
  ['a trailing --attr with no value', ['--attr'], /--attr/],
  ['a trailing --attrs with no value', ['--attrs'], /--attrs/],
  ['malformed --attrs JSON', ['--attrs', '{"first_name":'], /not valid JSON/],
  ['--attrs that is an array', ['--attrs', '["first_name"]'], /JSON object/],
  ['--attrs that is a string', ['--attrs', '"Ann"'], /JSON object/],
  ['--attrs that is null', ['--attrs', 'null'], /JSON object/],
  ['a number in --attrs', ['--attrs', '{"age":30}'], /age/],
  ['a null in --attrs', ['--attrs', '{"first_name":null}'], /first_name/],
  ['a nested object in --attrs', ['--attrs', '{"first_name":{"a":"b"}}'], /first_name/],
  ['a bad key in --attrs', ['--attrs', '{"First Name":"Ann"}'], /First Name/],
  ['a bad key in --unset', ['--unset', 'Bad'], /Bad/],
  ['a trailing --unset with no value', ['--unset'], /--unset/],
  ['a key both set and unset', ['--attr', 'topic=x', '--unset', 'topic'], /topic/],
];
for (const [what, extra, token] of REFUSALS) {
  test(`${what} is a usage refusal (exit 2) naming the token, and never reaches the database`, () => {
    const r = socDummy(...BASE, ...extra);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good attribute call gets past validation (it only fails at the dummy database, exit 1)', () => {
  const r = socDummy(...BASE, '--attr', 'first_name=Ann', '--attrs', '{"topic":"approvals"}', '--unset', 'old');
  assert.equal(r.status, 1, `validation must pass and the database refuse:\n${r.stderr}`);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_person_attr_test_${process.pid}`;
const RESTORE_DB = `scout_soc_person_attr_restore_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let restoreUrl = null;
let adminClient = null;
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-attr-export-'));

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

function run(script, args, url = dbUrl, extraEnv = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: url, SCOUT_DATA_DIR: exportDir, ...extraEnv },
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
const person = async (id, url = dbUrl) => (await sql('select * from people where id = $1', [id], url))[0];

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
const mk = (id, ...extra) => soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin', ...extra]);

test('migrate adds people.attributes as a NOT NULL object defaulting to {}, and applying the schema twice is harmless', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['migrate'])).code, 0);
  const col = (await sql(`select data_type, is_nullable, column_default from information_schema.columns
                           where table_name = 'people' and column_name = 'attributes'`))[0];
  assert.equal(col.data_type, 'jsonb');
  assert.equal(col.is_nullable, 'NO');
  assert.match(col.column_default, /'\{\}'::jsonb/);
  await sql(`insert into people (id, name, network) values ('raw', 'Raw', 'x')`);
  assert.deepEqual((await person('raw')).attributes, {}, 'a row inserted without the column reads {}');
  await assert.rejects(sql(`update people set attributes = '[]'::jsonb where id = 'raw'`), /check/i, 'the database refuses a non-object');
  await assert.rejects(sql(`update people set attributes = null where id = 'raw'`), /not-null|null value/i);
});

test('a new person gets the attributes given, and a new person without any gets {}', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await mk('set1', '--attr', 'first_name=Ann', '--attr', 'topic=approvals');
  assert.equal(r.code, 0, r.output);
  assert.deepEqual((await person('set1')).attributes, { first_name: 'Ann', topic: 'approvals' });
  assert.equal((await person('set1')).status, 'watching', 'a NEW person is still created as watching');
  assert.equal((await mk('plain')).code, 0);
  assert.deepEqual((await person('plain')).attributes, {});
});

test('--attrs takes a JSON object, --attr wins over it, and a value may contain "=" or be empty', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await mk('json1', '--attrs', '{"first_name":"Ann","topic":"a"}', '--attr', 'topic=b=c', '--attr', 'note=');
  assert.equal(r.code, 0, r.output);
  assert.deepEqual((await person('json1')).attributes, { first_name: 'Ann', topic: 'b=c', note: '' });
});

test('supplied attributes MERGE over the stored object: an earlier key survives a later call', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('merge', '--attr', 'first_name=Ann', '--attr', 'topic=old')).code, 0);
  assert.equal((await mk('merge', '--attr', 'topic=new', '--attrs', '{"company":"Acme"}')).code, 0);
  assert.deepEqual((await person('merge')).attributes, { first_name: 'Ann', topic: 'new', company: 'Acme' });
});

test('--unset removes a key, leaves the others, and removing an absent key is harmless; an empty value is not a removal', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('unset', '--attr', 'first_name=Ann', '--attr', 'topic=x', '--attr', 'company=Acme')).code, 0);
  assert.equal((await mk('unset', '--unset', 'topic', '--unset', 'never_there')).code, 0);
  assert.deepEqual((await person('unset')).attributes, { first_name: 'Ann', company: 'Acme' });
  assert.equal((await mk('unset', '--attr', 'company=')).code, 0);
  assert.deepEqual((await person('unset')).attributes, { first_name: 'Ann', company: '' }, 'an empty value is stored, not removed');
});

test('attributes given without --status leave an existing person\'s status untouched', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('keep', '--status', 'replied')).code, 0);
  assert.equal((await mk('keep', '--attr', 'first_name=Ann')).code, 0);
  assert.equal((await person('keep')).status, 'replied');
  assert.equal((await mk('keep', '--unset', 'first_name')).code, 0);
  assert.equal((await person('keep')).status, 'replied', '--unset alone leaves the status too');
  assert.equal((await mk('keep', '--attr', 'first_name=Ann', '--status', 'contacted')).code, 0);
  assert.equal((await person('keep')).status, 'contacted', 'an explicit --status still wins');
});

test('bare soc person is unchanged: the status resets to watching, attributes and relevance are left alone', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('bare', '--status', 'replied', '--relevance', 'high', '--attr', 'first_name=Ann')).code, 0);
  assert.equal((await mk('bare')).code, 0);
  const p = await person('bare');
  assert.equal(p.status, 'watching');
  assert.equal(p.relevance, 'high');
  assert.deepEqual(p.attributes, { first_name: 'Ann' });
});

test('refused calls write nothing: a bad token beside a good one leaves the person as it was', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('refuse', '--attr', 'first_name=Ann', '--status', 'replied')).code, 0);
  const before = await person('refuse');
  const bad = await mk('refuse', '--attr', 'topic=x', '--attr', 'Bad=y', '--status', 'contacted');
  assert.equal(bad.code, 2, bad.output);
  assert.deepEqual(await person('refuse'), before);
  const fresh = await mk('refuse-new', '--attrs', '{"a":1}');
  assert.equal(fresh.code, 2);
  assert.equal(await person('refuse-new'), undefined, 'a refused call creates no person');
});

test('soc export writes the attributes column on every person', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['export']);
  assert.equal(r.code, 0, r.output);
  const rows = fs.readFileSync(path.join(exportDir, 'people.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
  assert.ok(rows.length >= 5);
  for (const row of rows) assert.ok(row.attributes && typeof row.attributes === 'object' && !Array.isArray(row.attributes), `${row.id}: attributes is an object`);
});

test('export then import into a fresh database restores the attributes column of every person', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mk('rt', '--attrs', '{"first_name":"Анна","topic":"line1\\nline2 \\"q\\"","empty":""}')).code, 0);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql('select id, attributes from people order by id');
  assert.ok(source.some(r => Object.keys(r.attributes).length > 0), 'fixture: people with attributes');
  assert.ok(source.some(r => Object.keys(r.attributes).length === 0), 'fixture: people without');

  assert.equal((await run(socPath, ['migrate'], restoreUrl)).code, 0);
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  const target = await sql('select id, attributes from people order by id', [], restoreUrl);
  assert.deepEqual(target, source, 'the attributes column of every person must come back exactly as it was');

  const again = await run(importPath, [], restoreUrl);
  assert.equal(again.code, 0, again.output);
  assert.deepEqual(await sql('select id, attributes from people order by id', [], restoreUrl), source);
});

// An old dump has no `attributes` key and an operator-written record never had one. The column is
// NOT NULL, so an absent key bound as an explicit NULL would roll the whole import back.
test('an old dump or an id-less operator record without the key restores attributes as {}, and a null restores as {} too', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-person-attr-old-'));
  try {
    fs.writeFileSync(path.join(dir, 'people.jsonl'), [
      { id: 'old1', name: 'Old', network: 'x', status: 'replied', profile: null, headline: null, followers: null, segment: null, relevance: null, first_seen: null },
      { id: 'op1', name: 'Operator', network: 'linkedin' },
      { id: 'nul1', name: 'Null', network: 'reddit', attributes: null },
      { id: 'new1', name: 'New', network: 'x', attributes: { first_name: 'Ann' } },
    ].map(r => JSON.stringify(r)).join('\n') + '\n');
    const r = await new Promise((resolve, reject) => {
      const c = spawn(process.execPath, [importPath, '--dir', dir], { env: { ...process.env, DATABASE_URL: restoreUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
      let out = '';
      c.stdout.on('data', d => { out += d; });
      c.stderr.on('data', d => { out += d; });
      c.on('exit', code => resolve({ code, out }));
      c.on('error', reject);
    });
    assert.equal(r.code, 0, `the import must not roll back:\n${r.out}`);
    const got = Object.fromEntries((await sql(`select id, attributes from people where id in ('old1','op1','nul1','new1')`, [], restoreUrl)).map(x => [x.id, x.attributes]));
    assert.deepEqual(got, { old1: {}, op1: {}, nul1: {}, new1: { first_name: 'Ann' } });
    assert.equal((await person('old1', restoreUrl)).status, 'replied', 'the rest of the record is restored as before');
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
});
