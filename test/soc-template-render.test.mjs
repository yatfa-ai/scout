// Pins `soc template render` -- the READ-ONLY preview of a stored template against people.attributes
// (bin/soc.mjs#templateRender, the pure lib/template.mjs#renderTemplate). It writes nothing, so the
// DB-backed group counts the rows of drafts, templates and people before and after.
//
// Three groups: (1) the pure function, no database; (2) usage refusals that precede the first query,
// with a dummy DATABASE_URL; (3) a real Postgres (scratch database from schema.sql, skipped honestly
// without one -- DSN search order as in test/soc-template.test.mjs).
//
// Run: node --test test/soc-template-render.test.mjs
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';
import { renderTemplate } from '../lib/template.mjs';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

// --- (1) the pure function ---------------------------------------------------

test('render fills every placeholder of a complete person', () => {
  assert.deepEqual(renderTemplate('Hi {{first_name}}, about {{topic}}.', { first_name: 'Ann', topic: 'approvals' }),
    { text: 'Hi Ann, about approvals.', missing: [] });
});

test('render names the missing fields in order of first appearance, once each, and returns no text', () => {
  const r = renderTemplate('{{c}} {{a}} {{c}} {{b}} {{a}}', { b: 'B' });
  assert.deepEqual(r.missing, ['c', 'a']);
  assert.equal(r.text, null, 'a partly filled text is never returned');
});

test('render of a body without placeholders returns it unchanged, whatever the attributes', () => {
  assert.deepEqual(renderTemplate('Plain {text} here', {}), { text: 'Plain {text} here', missing: [] });
  assert.deepEqual(renderTemplate('Plain', { x: 'y' }), { text: 'Plain', missing: [] });
});

test('render inserts a value containing braces literally and never expands it again', () => {
  const r = renderTemplate('A {{a}} B {{b}}', { a: '{{b}}', b: 'x{{a}}' });
  assert.equal(r.text, 'A {{b}} B x{{a}}');
  assert.deepEqual(r.missing, []);
});

test('render fills a repeated placeholder everywhere', () => {
  assert.equal(renderTemplate('{{n}}, {{n}}! {{n}}', { n: 'Ann' }).text, 'Ann, Ann! Ann');
});

test('render counts an empty string as a value, a null as missing, and only own properties', () => {
  assert.deepEqual(renderTemplate('[{{a}}]', { a: '' }), { text: '[]', missing: [] });
  assert.deepEqual(renderTemplate('{{a}}', { a: null }), { text: null, missing: ['a'] });
  assert.deepEqual(renderTemplate('{{constructor}}', {}), { text: null, missing: ['constructor'] });
});

test('render reads a non-string value the way attributes->>field does', () => {
  assert.equal(renderTemplate('{{n}} {{b}}', { n: 3, b: true }).text, '3 true');
});

// --- (2) usage refusals, no database -----------------------------------------

const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' };
const socDummy = (...args) => spawnSync(process.execPath, [socPath, ...args], { env: DUMMY_ENV, timeout: 10_000 });
const RENDER = ['template', 'render', '--campaign', 'Alpha', '--name', 'intro'];

for (const [label, args] of [
  ['without --name', ['template', 'render', '--campaign', 'Alpha', '--person', 'ann']],
  ['without --campaign', ['template', 'render', '--name', 'intro', '--person', 'ann']],
  ['with neither --person nor --all', RENDER],
  ['with both --person and --all', [...RENDER, '--person', 'ann', '--all']],
  ['with a trailing --person', [...RENDER, '--person']],
]) {
  test(`template render ${label} is a usage refusal (exit 2) that never reaches the database`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
  });
}

test('help lists template render with its flags', () => {
  const line = socDummy().stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('template render '));
  assert.ok(line, 'help should carry a template render line');
  for (const f of ['--campaign', '--name', '--person', '--all']) assert.ok(line.includes(f), `${f}: ${line}`);
});

// --- (3) real Postgres -------------------------------------------------------

const SCRATCH_DB = `scout_soc_template_render_test_${process.pid}`;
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
function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['ignore', 'pipe', 'pipe'] });
    let stdout = '';
    let stderr = '';
    c.stdout.on('data', d => { stdout += d; });
    c.stderr.on('data', d => { stderr += d; });
    c.on('exit', code => resolve({ code, stdout, stderr, output: stdout + stderr }));
    c.on('error', reject);
  });
}
const sql = async (text, params = []) => {
  const c = await connectOnce(dbUrl);
  try { return (await c.query(text, params)).rows; } finally { await c.end(); }
};
const counts = async () => (await sql(
  `select (select count(*) from drafts)::int as drafts, (select count(*) from templates)::int as templates,
          (select count(*) from people)::int as people`))[0];
const snapshot = async () => JSON.stringify(await sql(
  `select 'p' as t, row_to_json(p)::text as r from people p union all
   select 't', row_to_json(t)::text from templates t order by 1, 2`));

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();
  const must = async args => { const r = await soc(args); assert.equal(r.code, 0, `soc ${args[0]} failed:\n${r.output}`); };
  await must(['migrate']);
  await must(['campaign', '--name', 'Alpha']);
  await must(['template', '--campaign', 'Alpha', '--name', 'intro', '--network', 'linkedin', '--kind', 'connect',
    '--body', 'Hi {{first_name}}, saw your post on {{topic}}. {{first_name}}!']);
  await must(['template', '--campaign', 'Alpha', '--name', 'plain', '--network', 'x', '--kind', 'dm', '--body', 'Hello there']);
  await must(['person', '--id', 'ann', '--name', 'Ann', '--network', 'linkedin', '--attr', 'first_name=Ann', '--attr', 'topic={{first_name}}']);
  await must(['person', '--id', 'bob', '--name', 'Bob', '--network', 'x', '--attr', 'topic=queues']);
  await must(['person', '--id', 'cy', '--name', 'Cy', '--network', 'reddit']);
});

after(async () => {
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const base = ['template', 'render', '--campaign', 'Alpha', '--name', 'intro'];

test('render for a complete person, a person missing a field, and an unknown id; exit 3 and nothing written', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await counts();
  const snap = await snapshot();
  const r = await soc([...base, '--person', 'ann', '--person', 'bob', '--person', 'nobody']);
  assert.equal(r.code, 3, r.output);
  assert.deepEqual(JSON.parse(r.stdout), [
    { person: 'ann', complete: true, text: 'Hi Ann, saw your post on {{first_name}}. Ann!', missing: [] },
    { person: 'bob', complete: false, text: null, missing: ['first_name'] },
    { person: 'nobody', complete: false, text: null, missing: null, error: 'no such person' },
  ]);
  assert.deepEqual(await counts(), before, 'a render must not insert into drafts, templates or people');
  assert.equal(await snapshot(), snap, 'a render must not change any people or templates row');
});

test('render of one complete person exits 0', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc([...base, '--person', 'ann']);
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).length, 1);
});

test('--all renders every person ordered by id and exits 3 while any is incomplete', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await counts();
  const r = await soc([...base, '--all']);
  assert.equal(r.code, 3, r.output);
  const out = JSON.parse(r.stdout);
  assert.deepEqual(out.map(e => e.person), ['ann', 'bob', 'cy']);
  assert.deepEqual(out.map(e => e.complete), [true, false, false]);
  assert.deepEqual(out[2].missing, ['first_name', 'topic']);
  assert.deepEqual(await counts(), before);
});

test('a template with no placeholders renders unchanged for everyone, exit 0', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['template', 'render', '--campaign', 'Alpha', '--name', 'plain', '--all']);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout).map(e => [e.person, e.complete, e.text]),
    [['ann', true, 'Hello there'], ['bob', true, 'Hello there'], ['cy', true, 'Hello there']]);
});

test('an unknown campaign and an unknown template name are exit 3 with a message', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const a = await soc(['template', 'render', '--campaign', 'Nope', '--name', 'intro', '--all']);
  assert.equal(a.code, 3);
  assert.equal(a.stdout, '');
  const b = await soc(['template', 'render', '--campaign', 'Alpha', '--name', 'nope', '--all']);
  assert.equal(b.code, 3);
  assert.equal(b.stdout, '');
  assert.match(b.stderr, /no template "nope"/);
});

test('the store call is unchanged: a template literally named render is still stored', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['template', '--campaign', 'Alpha', '--name', 'render', '--network', 'x', '--kind', 'dm', '--body', 'x {{topic}}']);
  assert.equal(r.code, 0, r.output);
  assert.equal(JSON.parse(r.stdout).name, 'render');
});
