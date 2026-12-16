// Pins examples/csv-importer-addon.mjs — the add-on authoring kit's second teaching example, the
// importer — and the guide section that walks through it ("A second example: an importer" in
// docs/writing-an-add-on.md).
//
// What they are for. The sender example (examples/outbox-addon.mjs, pinned by
// test/addon-example.test.mjs) teaches the hand-out/report cycle; the importer path
// (`soc person|contact|post --addon`) was only reference-documented. An example is the part of the
// kit that can go FALSE silently: a renamed flag, a changed exit code or a changed upsert, and the
// file a newcomer copies still looks like an importer. So the example is RUN here, against a scratch
// database, and every assertion is on rows, exit codes and files rather than on prose.
//
// Properties pinned:
//
//   * attribution. The people, contact points and posts a CSV files carry `addon = <name>`.
//   * re-run safety. The same CSV again adds no row of any kind.
//   * the status-reset trap. A person an operator moved to `contacted` is still `contacted` after
//     the file is imported again, because the example gives `soc person` an --attr on every call.
//     Mutation check (recorded on the ticket): dropping the --attr from the example turns this red,
//     because a bare `soc person` over an existing person resets them to `watching`.
//   * the registry. An unregistered ADDON_NAME exits non-zero and writes nothing; a PAUSED add-on
//     still files (the registry's stop sits on the hand-out alone).
//   * the file as another program writes it. A CSV with CRLF line endings and a leading UTF-8
//     byte-order mark stores exactly the rows the same CSV with LF endings stores.
//   * a refused row. A post row naming a person that does not exist is reported on stderr (exit 3
//     from `soc post`) and the run goes on to the next row.
//   * it stays an example. Node built-ins only, no network API anywhere in it; the guide names the
//     file, and the file exists.
//
// Runner — built-in node:test, no extra dependency (the harness is test/addon-example.test.mjs's:
// a scratch database from schema.sql, dropped again). DSN search order: TEST_DATABASE_URL, then the
// usual local ones; with no live Postgres the DB-gated tests are skipped honestly and the file-level
// ones still run.
//
// Run: npm test   (or: node --test test/addon-importer-example.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { builtinModules } from 'node:module';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const examplePath = path.join(repoRoot, 'examples', 'csv-importer-addon.mjs');
const guidePath = path.join(repoRoot, 'docs', 'writing-an-add-on.md');
const addOnsDocPath = path.join(repoRoot, 'docs', 'add-ons.md');

const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-importer-example-'));

const SCRATCH_DB = `scout_importer_example_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;

const NAME = 'csv-importer-example';
// All synthetic and obviously fake.
const HEADER = 'id,name,network,channel,address,post_url,post_text';
const ROWS = [
  'ann-example,Ann Example,linkedin,email,ann@example.invalid,https://linkedin.example/posts/ann-1,"Hello, world ""quoted"""',
  'bob-example,Bob Example,linkedin,email,bob@example.invalid,,',
  'cy-example,Cy Example,x,,,https://x.example/cy/status/1,',
];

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

function run(script, args, env = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl ?? 'postgres://dummy@127.0.0.1/dummy', ...env },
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
const example = (csv, addon = NAME) => run(examplePath, [], { SCOUT_DIR: repoRoot, ADDON_NAME: addon, PEOPLE_CSV: csv });

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  return r;
}

const reset = () => sql(
  'truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads, posts, contact_points restart identity cascade');

// What the three tables hold, without the ids and timestamps a second run would legitimately differ in.
const stored = async () => ({
  people: await sql(`select id, name, network, status, attributes, addon from people order by id`),
  contacts: await sql(`select person, channel, address, status, addon from contact_points order by person, channel, address`),
  posts: await sql(`select person, url, kind, text, addon from posts order by url`),
});
const rowCount = async () => (await sql(
  `select (select count(*)::int from people) p, (select count(*)::int from contact_points) c, (select count(*)::int from posts) o`))[0];

const writeCsv = (name, rows = ROWS, { eol = '\n', bom = false } = {}) => {
  const file = path.join(workDir, name);
  fs.writeFileSync(file, `${bom ? '\uFEFF' : ''}${[HEADER, ...rows].join(eol)}${eol}`);
  return file;
};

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
  fs.rmSync(workDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — importer example checks skipped';

test('the example files people, contact points and posts, every one attributed to the add-on', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  const r = await example(writeCsv('people.csv'));
  assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a run with nothing refused prints nothing on stderr:\n${r.stderr}`);

  const rows = await stored();
  assert.deepEqual(rows.people, [
    { id: 'ann-example', name: 'Ann Example', network: 'linkedin', status: 'watching', attributes: { source: 'people.csv' }, addon: NAME },
    { id: 'bob-example', name: 'Bob Example', network: 'linkedin', status: 'watching', attributes: { source: 'people.csv' }, addon: NAME },
    { id: 'cy-example', name: 'Cy Example', network: 'x', status: 'watching', attributes: { source: 'people.csv' }, addon: NAME },
  ], 'every person must be filed, attributed, and carry the csv they came from');
  // The email contact points are the importer's (attributed); `soc person` itself files each person's
  // network contact point (address = the id, the CSV carries no profile) with no add-on.
  assert.deepEqual(rows.contacts, [
    { person: 'ann-example', channel: 'email', address: 'ann@example.invalid', status: 'active', addon: NAME },
    { person: 'ann-example', channel: 'linkedin', address: 'ann-example', status: 'active', addon: null },
    { person: 'bob-example', channel: 'email', address: 'bob@example.invalid', status: 'active', addon: NAME },
    { person: 'bob-example', channel: 'linkedin', address: 'bob-example', status: 'active', addon: null },
    { person: 'cy-example', channel: 'x', address: 'cy-example', status: 'active', addon: null },
  ], 'an email contact point is filed only where the row has a channel and an address; each person also has their network one');
  assert.deepEqual(rows.posts, [
    { person: 'ann-example', url: 'https://linkedin.example/posts/ann-1', kind: 'post', text: 'Hello, world "quoted"', addon: NAME },
    { person: 'cy-example', url: 'https://x.example/cy/status/1', kind: 'post', text: null, addon: NAME },
  ], 'a post is filed only where the row has a url; a quoted field keeps its comma and its quotes');

  assert.deepEqual(JSON.parse(r.stdout), {
    people: 3, contacts: { inserted: 2, existing: 0 }, posts: { inserted: 2, existing: 0 }, refused: 0,
  }, 'the counts line says what was filed');
});

test('a second run with the same CSV adds no row and says so', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  const csv = writeCsv('people-rerun.csv');
  assert.equal((await example(csv)).code, 0);
  const before = await stored();

  const again = await example(csv);
  assert.equal(again.code, 0, `the second run must exit 0:\n${again.output}`);
  assert.deepEqual(await rowCount(), { p: 3, c: 5, o: 2 }, 'the second run must add no person, contact point or post');
  assert.deepEqual(await stored(), before, 'and must change nothing it stored');
  assert.deepEqual(JSON.parse(again.stdout), {
    people: 3, contacts: { inserted: 0, existing: 2 }, posts: { inserted: 0, existing: 2 }, refused: 0,
  }, 'every contact point and post is reported as already there (inserted false)');
});

test('a person an operator already moved to contacted is still contacted after the CSV is imported again', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // `soc person` resets an existing person to `watching` on a bare re-run. The example passes
  // --attr on every person call, which leaves the status alone. Without that --attr this is red.
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  const csv = writeCsv('people-status.csv');
  assert.equal((await example(csv)).code, 0);
  await sql(`update people set status = 'contacted' where id = 'ann-example'`);

  const again = await example(csv);
  assert.equal(again.code, 0, `the second run must exit 0:\n${again.output}`);
  assert.deepEqual(await sql(`select id, status from people order by id`), [
    { id: 'ann-example', status: 'contacted' },
    { id: 'bob-example', status: 'watching' },
    { id: 'cy-example', status: 'watching' },
  ], 'the contacted person keeps their status; the others are untouched');
});

test('an unregistered add-on name exits non-zero and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  const r = await example(writeCsv('people-unregistered.csv'), 'never-registered');
  assert.notEqual(r.code, 0, `an unregistered add-on must not end the run at 0:\n${r.output}`);
  assert.match(r.stderr, /not registered/, 'stderr names the refusal');
  assert.deepEqual(await rowCount(), { p: 0, c: 0, o: 0 }, 'nothing is written');
});

test('a paused add-on still files: the registry stops the hand-out, not the importer', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await socOk(['addon', '--name', NAME, '--enabled', 'false', '--reason', 'paused while the example is checked']);
  const r = await example(writeCsv('people-paused.csv'));
  assert.equal(r.code, 0, `got ${r.code}:\n${r.output}`);
  assert.deepEqual(await rowCount(), { p: 3, c: 5, o: 2 }, 'everything is filed');
  assert.equal((await sql(`select count(*)::int n from people where addon = $1`, [NAME]))[0].n, 3, 'and attributed');
});

test('a CSV with CRLF line endings and a byte-order mark stores exactly the rows the LF file stores', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  assert.equal((await example(writeCsv('same.csv'))).code, 0);
  const lf = await stored();

  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  const r = await example(writeCsv('same.csv', ROWS, { eol: '\r\n', bom: true }));
  assert.equal(r.code, 0, `a file a spreadsheet wrote is not an error:\n${r.output}`);
  assert.equal(r.stderr, '');
  assert.deepEqual(await stored(), lf, 'no \\r in any value and no BOM in the first column: the same rows as the LF file');
});

test('a post row naming a person that does not exist is reported and the run continues', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the importer example']);
  // A blank name files no person, so the post goes to a person that must already exist: ghost does not.
  const csv = writeCsv('people-ghost.csv', [
    ROWS[0],
    'ghost-example,,linkedin,,,https://linkedin.example/posts/ghost-1,a post by nobody',
    ROWS[1],
  ]);
  const r = await example(csv);
  assert.equal(r.code, 0, `a refused row is reported, not raised; got ${r.code}:\n${r.output}`);
  assert.match(r.stderr, /row 2 \(ghost-example\) refused: no such person "ghost-example"/, 'stderr names the row and Scout\'s reason');
  assert.deepEqual((await sql(`select id from people order by id`)).map(p => p.id), ['ann-example', 'bob-example'],
    'the rows before and after the refused one are both filed');
  assert.deepEqual((await sql(`select url from posts`)).map(p => p.url), ['https://linkedin.example/posts/ann-1'],
    'the refused post is not stored');
  assert.equal(JSON.parse(r.stdout).refused, 1, 'and the counts line says one row was refused');
});

test('the example imports nothing outside node built-ins and uses no network API', () => {
  const src = fs.readFileSync(examplePath, 'utf8');
  const specifiers = [...src.matchAll(/^\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]/gm)].map(m => m[1]);
  assert.ok(specifiers.length > 0, 'the example should import something, or this check reads no specifier at all');
  for (const s of specifiers) {
    const bare = s.startsWith('node:') ? s.slice('node:'.length) : s;
    assert.ok(builtinModules.includes(bare), `"${s}" is not a node built-in: the example must run on a bare Node`);
    assert.ok(!/^(node:)?(http|https|net|tls|dgram|dns)$/.test(s), `"${s}" can open a network connection`);
  }
  assert.doesNotMatch(src, /\bfetch\s*\(/, 'the example must make no network call');
  assert.doesNotMatch(src, /\bhttp\b/, 'the example must name no http module or scheme');
  assert.doesNotMatch(src, /\bnet\b/, 'the example must name no net module');
});

test('the guide names the importer example and its section, add-ons.md points at the guide, and the file exists', () => {
  const guide = fs.readFileSync(guidePath, 'utf8');
  assert.match(guide, /^## A second example: an importer$/m, 'the guide should have the importer section');
  assert.match(guide, /examples\/csv-importer-addon\.mjs/, 'the guide should name the example it walks through');
  assert.ok(fs.existsSync(examplePath), 'examples/csv-importer-addon.mjs should exist: the guide walks through it');
  assert.match(fs.readFileSync(addOnsDocPath, 'utf8'), /examples\/csv-importer-addon\.mjs/,
    'docs/add-ons.md "Importers and enrichers" should point at the guide');
});
