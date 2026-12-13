// Pins the person-publications store — the `posts` table in schema.sql, `soc post` / `soc posts` in
// bin/soc.mjs, and the posts leg of `soc export` / bin/import.mjs.
//
// What it is for. A person's publications had no table. This slice files ONLY the storage seam: one
// row per post, comment or repost, readable through soc. Nothing reads a post to render, approve or
// send anything, and collection stays in the private add-on. The assertions are about ROWS and EXIT
// CODES, never stdout prose, except where the prose is the contract (a refusal that names both the
// stored and the given person/kind).
//
// Two groups, the convention of test/soc-person-attributes.test.mjs:
//
//   1. no database. Every usage refusal fires before the first query and is pinned with a dummy
//      DATABASE_URL, so it runs everywhere: a refusal must reach no database at all.
//   2. a real Postgres (scratch databases created from schema.sql and dropped again). DSN search
//      order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres these skip honestly.
//
// The export/import round trip is in the second group on purpose. `soc export` is `select *` and
// bin/import.mjs inserts an explicit column list, so a column the restore leg does not name is
// exported for free and lost on the way back (exit 0, value gone). Dropping `reactions` from the
// import leg fails the round trip below, and making `--since` exclusive fails the boundary test (the
// mutation checks recorded on the ticket).
//
// Run: npm test   (or: node --test test/soc-post.test.mjs)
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

const BASE = ['post', '--person', 'ann', '--url', 'https://x.example/p/1', '--kind', 'post'];
const without = flagName => {
  const i = BASE.indexOf(flagName);
  return [...BASE.slice(0, i), ...BASE.slice(i + 2)];
};

test('help documents post and posts, and neither is in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  const post = lines.find(l => l.startsWith('post '));
  const posts = lines.find(l => l.startsWith('posts '));
  assert.ok(post, 'help should carry a post line');
  assert.ok(posts, 'help should carry a posts line');
  for (const f of ['--person', '--url', '--kind', '--text', '--text-file', '--published-at', '--reactions', '--comments', '--parent-url']) {
    assert.ok(post.includes(f), `the post help line should name ${f}`);
  }
  for (const f of ['--person', '--kind', '--since', '--limit']) assert.ok(posts.includes(f), `the posts help line should name ${f}`);
  const contract = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.ok(!('post' in contract.commands) && !('posts' in contract.commands), 'posts are not part of the add-on contract');
});

const REFUSALS = [
  ['a missing --person', without('--person'), /--person/],
  ['a missing --url', without('--url'), /--url/],
  ['a missing --kind', without('--kind'), /--kind/],
  ['a bad --kind', [...without('--kind'), '--kind', 'tweet'], /tweet/],
  ['a kind of another table (reply)', [...without('--kind'), '--kind', 'reply'], /reply/],
  ['a negative --reactions', [...BASE, '--reactions', '-1'], /--reactions/],
  ['a non-integer --reactions', [...BASE, '--reactions', '1.5'], /--reactions/],
  ['a text --comments', [...BASE, '--comments', 'many'], /--comments/],
  ['a --reactions beyond the integer column', [...BASE, '--reactions', '2147483648'], /--reactions/],
  ['a trailing --reactions with no value', [...BASE, '--reactions'], /--reactions/],
  ['an unparseable --published-at', [...BASE, '--published-at', 'yesterday'], /yesterday/],
  ['a calendar-impossible --published-at', [...BASE, '--published-at', '2026-02-30'], /2026-02-30/],
  ['an hour of 24 in --published-at', [...BASE, '--published-at', '2026-02-10T24:00:00Z'], /24:00/],
  ['a trailing --published-at with no value', [...BASE, '--published-at'], /--published-at/],
  ['--text with --text-file', [...BASE, '--text', 'a', '--text-file', '/dev/null'], /--text/],
  ['an unreadable --text-file', [...BASE, '--text-file', '/no/such/file'], /--text-file/],
  ['a trailing --parent-url with no value', [...BASE, '--parent-url'], /--parent-url/],
];
for (const [what, args, token] of REFUSALS) {
  test(`soc post with ${what} is a usage refusal (exit 2) naming the token, and never reaches the database`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

const POSTS_REFUSALS = [
  ['a bad --kind', ['--kind', 'tweet'], /tweet/],
  ['an unparseable --since', ['--since', 'last week'], /last week/],
  ['a trailing --since with no value', ['--since'], /--since/],
  ['a --limit of 0', ['--limit', '0'], /--limit/],
  ['a --limit above 500', ['--limit', '501'], /--limit/],
  ['a negative --limit', ['--limit', '-3'], /--limit/],
  ['a text --limit', ['--limit', 'ten'], /--limit/],
  ['a trailing --limit with no value', ['--limit'], /--limit/],
  ['a trailing --person with no value', ['--person'], /--person/],
];
for (const [what, args, token] of POSTS_REFUSALS) {
  test(`soc posts with ${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy('posts', ...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good post call gets past validation (it only fails at the dummy database, exit 1)', () => {
  const r = socDummy(...BASE, '--text', 'hi', '--published-at', '2026-12-01T09:30:00+02:00', '--reactions', '0', '--comments', '3', '--parent-url', 'u');
  assert.equal(r.status, 1, `validation must pass and the database refuse:\n${r.stderr}`);
  assert.equal(socDummy('posts', '--person', 'ann', '--kind', 'repost', '--since', '2026-12-01', '--limit', '500').status, 1);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_post_test_${process.pid}`;
const RESTORE_DB = `scout_soc_post_restore_test_${process.pid}`;
const OPERATOR_DB = `scout_soc_post_operator_test_${process.pid}`;   // the id-less / rollback import tests
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let restoreUrl = null;
let operatorUrl = null;
let adminClient = null;
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-post-export-'));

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
const postRow = async (url, db = dbUrl) => (await sql('select * from posts where url = $1', [url], db))[0];
const postCount = async (db = dbUrl) => Number((await sql('select count(*) as n from posts', [], db))[0].n);

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  for (const db of [SCRATCH_DB, RESTORE_DB, OPERATOR_DB]) {
    await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.query(`create database ${db}`);
  }
  dbUrl = dsnFor(SCRATCH_DB);
  restoreUrl = dsnFor(RESTORE_DB);
  operatorUrl = dsnFor(OPERATOR_DB);
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
  assert.equal((await run(socPath, ['migrate'], operatorUrl)).code, 0);
  for (const id of ['ann', 'bob']) {
    const r = await soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin']);
    assert.equal(r.code, 0, r.output);
  }
});

after(async () => {
  fs.rmSync(exportDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    for (const db of [SCRATCH_DB, RESTORE_DB, OPERATOR_DB]) await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const post = (url, ...extra) => soc(['post', '--person', 'ann', '--url', url, '--kind', 'post', ...extra]);

test('applying the schema twice is harmless, and the CHECKs and the unique url index refuse bad rows', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['migrate'])).code, 0);
  assert.equal((await soc(['migrate'])).code, 0);
  const col = n => sql(`select data_type, is_nullable, column_default from information_schema.columns where table_name = 'posts' and column_name = $1`, [n]).then(r => r[0]);
  assert.equal((await col('published_at')).is_nullable, 'YES', 'published_at is nullable on purpose');
  assert.equal((await col('published_at')).column_default, null, 'and never defaults to now()');
  assert.equal((await col('collected_at')).is_nullable, 'NO');
  const ins = (url, kind = 'post', extra = '') => sql(`insert into posts (person, url, kind${extra ? ', ' + extra.split('=')[0] : ''}) values ('ann', $1, $2${extra ? ', ' + extra.split('=')[1] : ''})`, [url, kind]);
  await ins('raw-1');
  await assert.rejects(ins('raw-1'), /posts_url_uniq|duplicate key/i, 'the same url twice');
  await assert.rejects(ins('raw-2', 'tweet'), /check/i, 'a kind outside post/comment/repost');
  await assert.rejects(ins('raw-3', 'reply'), /check/i, 'drafts\' kind "reply" is not this table\'s');
  await assert.rejects(ins('raw-4', 'post', 'reactions=-1'), /check/i);
  await assert.rejects(ins('raw-5', 'post', 'comments=-1'), /check/i);
  await assert.rejects(sql(`insert into posts (person, url, kind) values ('nobody', 'raw-6', 'post')`), /foreign key/i);
  assert.equal((await postRow('raw-1')).published_at, null, 'an unstated date stays NULL');
  await sql(`delete from posts where url like 'raw-%'`);
});

test('soc post inserts a row with every given column and prints inserted:true', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await post('https://x.example/p/ins', '--text', 'Hello — «мир»\nline2', '--published-at', '2026-12-01T09:30:00Z', '--reactions', '12', '--comments', '3', '--parent-url', 'https://x.example/p/parent');
  assert.equal(r.code, 0, r.output);
  const printed = JSON.parse(r.stdout);
  assert.equal(printed.inserted, true);
  assert.equal(printed.url, 'https://x.example/p/ins');
  const row = await postRow('https://x.example/p/ins');
  assert.equal(String(row.id), String(printed.id));
  assert.equal(row.person, 'ann');
  assert.equal(row.kind, 'post');
  assert.equal(row.text, 'Hello — «мир»\nline2');
  assert.equal(row.published_at.toISOString(), '2026-12-01T09:30:00.000Z');
  assert.equal(row.reactions, 12);
  assert.equal(row.comments, 3);
  assert.equal(row.parent_url, 'https://x.example/p/parent');
  assert.ok(row.collected_at instanceof Date);
});

test('a post with --reactions 0 --comments 0 stores a measured zero, not NULL', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await post('https://x.example/p/zero', '--reactions', '0', '--comments', '0')).code, 0);
  const row = await postRow('https://x.example/p/zero');
  assert.equal(row.reactions, 0);
  assert.equal(row.comments, 0);
});

test('a bare post stores NULL for everything it was not given — published_at is never now()', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await post('https://x.example/p/bare')).code, 0);
  const row = await postRow('https://x.example/p/bare');
  for (const k of ['text', 'published_at', 'reactions', 'comments', 'parent_url']) assert.equal(row[k], null, k);
});

test('--published-at without a zone is read as UTC, and an offset is honoured', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await post('https://x.example/p/z1', '--published-at', '2026-12-01')).code, 0);
  assert.equal((await postRow('https://x.example/p/z1')).published_at.toISOString(), '2026-12-01T00:00:00.000Z');
  assert.equal((await post('https://x.example/p/z2', '--published-at', '2026-12-01 10:15')).code, 0);
  assert.equal((await postRow('https://x.example/p/z2')).published_at.toISOString(), '2026-12-01T10:15:00.000Z');
  assert.equal((await post('https://x.example/p/z3', '--published-at', '2026-12-01T10:15:00+02:00')).code, 0);
  assert.equal((await postRow('https://x.example/p/z3')).published_at.toISOString(), '2026-12-01T08:15:00.000Z');
});

test('the same url again refreshes counts and keeps the earlier text and date when none are given', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const url = 'https://x.example/p/refresh';
  assert.equal((await post(url, '--text', 'first words', '--published-at', '2026-11-01T00:00:00Z', '--reactions', '1', '--comments', '1', '--parent-url', 'https://x.example/p/par')).code, 0);
  const before = await postRow(url);
  const again = await post(url, '--reactions', '9', '--comments', '0');
  assert.equal(again.code, 0, again.output);
  const printed = JSON.parse(again.stdout);
  assert.equal(printed.inserted, false);
  assert.equal(String(printed.id), String(before.id), 'the same row');
  const row = await postRow(url);
  assert.equal(row.reactions, 9);
  assert.equal(row.comments, 0, 'a given zero is a measured zero, not "not given"');
  assert.equal(row.text, 'first words', 'text kept');
  assert.equal(row.published_at.toISOString(), '2026-11-01T00:00:00.000Z', 'published_at kept');
  assert.equal(row.parent_url, 'https://x.example/p/par', 'parent_url kept');
  assert.equal(row.collected_at.toISOString(), before.collected_at.toISOString(), 'collected_at is the first sighting');
  assert.equal((await post(url, '--text', 'new words', '--published-at', '2026-11-02T00:00:00Z')).code, 0);
  const row2 = await postRow(url);
  assert.equal(row2.text, 'new words');
  assert.equal(row2.published_at.toISOString(), '2026-11-02T00:00:00.000Z');
  assert.equal(row2.reactions, 9, 'counts untouched when not given');
  assert.equal(await sql('select count(*)::int as n from posts where url = $1', [url]).then(r => r[0].n), 1);
});

test('--text-file stores the file\'s text', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const f = path.join(exportDir, 'post.txt');
  fs.writeFileSync(f, 'from a file\nsecond line\n');
  assert.equal((await post('https://x.example/p/file', '--text-file', f)).code, 0);
  assert.equal((await postRow('https://x.example/p/file')).text, 'from a file\nsecond line');
});

test('the same url with another person or another kind is exit 3 naming both, and changes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const url = 'https://x.example/p/owner';
  assert.equal((await post(url, '--text', 'mine', '--reactions', '5')).code, 0);
  const before = await postRow(url);
  const otherPerson = await soc(['post', '--person', 'bob', '--url', url, '--kind', 'post', '--text', 'stolen', '--reactions', '99']);
  assert.equal(otherPerson.code, 3, otherPerson.output);
  assert.match(otherPerson.stderr, /ann/);
  assert.match(otherPerson.stderr, /bob/);
  const otherKind = await soc(['post', '--person', 'ann', '--url', url, '--kind', 'comment', '--text', 'changed', '--reactions', '99']);
  assert.equal(otherKind.code, 3, otherKind.output);
  assert.match(otherKind.stderr, /post/);
  assert.match(otherKind.stderr, /comment/);
  assert.deepEqual(await postRow(url), before, 'no column of the stored row moved');
});

test('an unknown person is exit 3 and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const n = await postCount();
  const r = await soc(['post', '--person', 'ghost', '--url', 'https://x.example/p/ghost', '--kind', 'post']);
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /ghost/);
  assert.equal(await postCount(), n);
  assert.equal(await postRow('https://x.example/p/ghost'), undefined);
});

test('soc posts is a read-only array with the eleven documented keys, in the documented order', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['posts', '--person', 'ann', '--limit', '1']);
  assert.equal(r.code, 0, r.output);
  const rows = JSON.parse(r.stdout);
  assert.equal(rows.length, 1);
  assert.deepEqual(Object.keys(rows[0]), ['id', 'person', 'url', 'kind', 'text', 'published_at', 'reactions', 'comments', 'parent_url', 'collected_at', 'addon']);
});

// Own person ids so the ordering and --since rows are the only posts these assertions see.
test('soc posts lists newest published_at first, undated rows last, and ties by id descending', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('ord', 'Ord', 'x')`);
  const mk = (u, at, kind = 'post') => soc(['post', '--person', 'ord', '--url', u, '--kind', kind, ...(at ? ['--published-at', at] : [])]);
  for (const [u, at, kind] of [['o/old', '2026-01-01T00:00:00Z'], ['o/undated-1', null], ['o/new', '2026-03-01T00:00:00Z', 'comment'],
                                ['o/tie-a', '2026-02-01T00:00:00Z'], ['o/tie-b', '2026-02-01T00:00:00Z'], ['o/undated-2', null]]) {
    assert.equal((await mk(u, at, kind)).code, 0);
  }
  const urls = async (...extra) => JSON.parse((await soc(['posts', '--person', 'ord', ...extra])).stdout).map(r => r.url);
  assert.deepEqual(await urls(), ['o/new', 'o/tie-b', 'o/tie-a', 'o/old', 'o/undated-2', 'o/undated-1']);
  assert.deepEqual(await urls('--kind', 'comment'), ['o/new']);
  assert.deepEqual(await urls('--limit', '2'), ['o/new', 'o/tie-b']);
  const none = await soc(['posts', '--person', 'nobody']);
  assert.equal(none.code, 0, none.output);
  assert.deepEqual(JSON.parse(none.stdout), [], 'an unknown person is an empty list, not an error');
});

test('--since is an inclusive lower bound and drops rows with no date', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await sql(`insert into people (id, name, network) values ('since', 'Since', 'x')`);
  for (const [u, at] of [['s/before', '2026-05-01T11:59:59Z'], ['s/at', '2026-05-01T12:00:00Z'], ['s/after', '2026-05-01T12:00:01Z'], ['s/none', null]]) {
    assert.equal((await soc(['post', '--person', 'since', '--url', u, '--kind', 'post', ...(at ? ['--published-at', at] : [])])).code, 0);
  }
  const urls = async since => JSON.parse((await soc(['posts', '--person', 'since', '--since', since])).stdout).map(r => r.url);
  assert.deepEqual(await urls('2026-05-01T12:00:00Z'), ['s/after', 's/at'], 'the boundary row is included, the undated one is not');
  assert.deepEqual(await urls('2026-05-01T12:00:01Z'), ['s/after']);
  assert.deepEqual(await urls('2026-05-01'), ['s/after', 's/at', 's/before'], 'a bare date is midnight UTC');
  assert.deepEqual(await urls('2026-05-02'), [], 'and 2026-05-02 is after every row');
});

test('a post whose url equals an interaction\'s post_url joins on it', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const url = 'https://x.example/p/joined';
  assert.equal((await post(url, '--text', 'the post', '--reactions', '4')).code, 0);
  const inbound = await soc(['inbound', '--network', 'linkedin', '--person', 'bob', '--url', url, '--text', 'a reply about it']);
  assert.equal(inbound.code, 0, inbound.output);
  const rows = await sql(`select p.url, p.text as post_text, i.text as reply_text from posts p join interactions i on i.post_url = p.url where p.url = $1`, [url]);
  assert.deepEqual(rows, [{ url, post_text: 'the post', reply_text: 'a reply about it' }]);
});

// timestamptz keeps microseconds, JSON keeps milliseconds (as every other table's dump does), so the
// comparison truncates to milliseconds on both sides: what must come back is every value the dump can carry.
const ALL_POSTS = `select id, person, url, kind, text, date_trunc('milliseconds', published_at) as published_at, reactions, comments,
                          parent_url, date_trunc('milliseconds', collected_at) as collected_at from posts order by id`;

test('soc export writes posts.jsonl with every column of every post', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const r = await soc(['export']);
  assert.equal(r.code, 0, r.output);
  const rows = fs.readFileSync(path.join(exportDir, 'posts.jsonl'), 'utf8').trim().split('\n').map(l => JSON.parse(l));
  assert.equal(rows.length, await postCount());
  assert.deepEqual(Object.keys(rows[0]).sort(), ['addon', 'collected_at', 'comments', 'id', 'kind', 'parent_url', 'person', 'published_at', 'reactions', 'text', 'url']);
});

test('export then import into a fresh database returns every column of every post identical', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const exported = await soc(['export']);
  assert.equal(exported.code, 0, exported.output);
  const source = await sql(ALL_POSTS);
  assert.ok(source.length >= 10, 'fixture: several posts');
  for (const k of ['text', 'published_at', 'reactions', 'comments', 'parent_url']) {
    assert.ok(source.some(r => r[k] !== null), `fixture: some post has ${k}`);
    assert.ok(source.some(r => r[k] === null), `fixture: some post lacks ${k}`);
  }
  assert.ok(source.some(r => r.reactions === 0), 'fixture: a measured zero');
  assert.ok(source.some(r => r.kind === 'comment'));

  assert.equal((await run(socPath, ['migrate'], restoreUrl)).code, 0);
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await sql(ALL_POSTS, [], restoreUrl), source, 'every column of every post must come back exactly as it was');
  assert.match(restored.stdout, new RegExp(`"po":"${source.length}"`), 'the imported: line counts the posts');

  const again = await run(importPath, [], restoreUrl);
  assert.equal(again.code, 0, again.output);
  assert.deepEqual(await sql(ALL_POSTS, [], restoreUrl), source, 're-running the restore changes nothing');
  // The sequence moved past the restored ids: the next soc post must not collide with one.
  const next = await run(socPath, ['post', '--person', 'ann', '--url', 'https://x.example/p/after-restore', '--kind', 'post'], restoreUrl);
  assert.equal(next.code, 0, next.output);
  assert.ok(BigInt(JSON.parse(next.stdout).id) > BigInt(source.at(-1).id));
});

const importDir = async (records, url) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-post-import-'));
  try {
    for (const [name, rows] of Object.entries(records)) {
      fs.writeFileSync(path.join(dir, name + '.jsonl'), rows.map(r => JSON.stringify(r)).join('\n') + '\n');
    }
    return await run(importPath, ['--dir', dir], url);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
};

test('an id-less operator record imports by url, takes the defaults, and a re-run inserts nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const records = { people: [{ id: 'op', name: 'Op', network: 'x' }],
                    posts: [{ person: 'op', url: 'https://x.example/p/op1', kind: 'comment' },
                            { person: 'op', url: 'https://x.example/p/op2', kind: 'post', text: 'hand written', published_at: '2026-04-01T08:00:00Z', reactions: 0, comments: 2, parent_url: 'https://x.example/p/op1' }] };
  const first = await importDir(records, operatorUrl);
  assert.equal(first.code, 0, first.output);
  const one = await postRow('https://x.example/p/op1', operatorUrl);
  assert.equal(one.kind, 'comment');
  assert.equal(one.published_at, null, 'no date given, no date invented');
  assert.ok(one.collected_at instanceof Date, 'collected_at falls back to now');
  const two = await postRow('https://x.example/p/op2', operatorUrl);
  assert.equal(two.text, 'hand written');
  assert.equal(two.reactions, 0);
  assert.equal(two.comments, 2);
  assert.equal(two.published_at.toISOString(), '2026-04-01T08:00:00.000Z');
  const n = await postCount(operatorUrl);
  const second = await importDir(records, operatorUrl);
  assert.equal(second.code, 0, second.output);
  assert.equal(await postCount(operatorUrl), n, 'a re-run inserts nothing');
  assert.match(second.stdout, /skipped 2 posts/);
});

test('a post naming an unknown person rolls the whole import back, naming the line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const n = await postCount(operatorUrl);
  const r = await importDir({ people: [{ id: 'rolled', name: 'Rolled', network: 'x' }],
                              posts: [{ person: 'rolled', url: 'https://x.example/p/rb1', kind: 'post' },
                                      { person: 'ghost', url: 'https://x.example/p/rb2', kind: 'post' }] }, operatorUrl);
  assert.equal(r.code, 1, r.output);
  assert.match(r.stderr, /posts\.jsonl line 2/);
  assert.match(r.stderr, /ghost/);
  assert.equal(await postCount(operatorUrl), n);
  assert.equal((await sql(`select id from people where id = 'rolled'`, [], operatorUrl)).length, 0, 'the people leg rolled back too');
});

test('a post with a bad kind or count rolls the import back naming the line, not a raw CHECK error', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const people = [{ id: 'bad', name: 'Bad', network: 'x' }];
  const badKind = await importDir({ people, posts: [{ person: 'bad', url: 'u1', kind: 'reply' }] }, operatorUrl);
  assert.equal(badKind.code, 1);
  assert.match(badKind.stderr, /posts\.jsonl line 1.*reply/);
  const badCount = await importDir({ people, posts: [{ person: 'bad', url: 'u2', kind: 'post', reactions: -1 }] }, operatorUrl);
  assert.equal(badCount.code, 1);
  assert.match(badCount.stderr, /posts\.jsonl line 1.*reactions/);
  const noUrl = await importDir({ people, posts: [{ person: 'bad', kind: 'post' }] }, operatorUrl);
  assert.equal(noUrl.code, 1);
  assert.match(noUrl.stderr, /"url"/);
});

test('a file mixing a restore row (with an id) and an id-less row after it gives the new row a free id', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await adminClient.query(`drop database if exists mixed_${process.pid}`);
  await adminClient.query(`create database mixed_${process.pid}`);
  try {
    const url = dsnFor(`mixed_${process.pid}`);
    assert.equal((await run(socPath, ['migrate'], url)).code, 0);
    const r = await importDir({ people: [{ id: 'mx', name: 'Mx', network: 'x' }],
                                posts: [{ person: 'mx', url: 'mx/new', kind: 'post' },
                                        { id: 1, person: 'mx', url: 'mx/restored-1', kind: 'post' },
                                        { id: 2, person: 'mx', url: 'mx/restored-2', kind: 'comment' }] }, url);
    assert.equal(r.code, 0, r.output);
    const rows = Object.fromEntries((await sql('select url, id from posts', [], url)).map(x => [x.url, Number(x.id)]));
    assert.equal(rows['mx/restored-1'], 1);
    assert.equal(rows['mx/restored-2'], 2);
    assert.ok(rows['mx/new'] > 2, `the id-less post drew id ${rows['mx/new']}`);
  } finally {
    await adminClient.query(`drop database if exists mixed_${process.pid} with (force)`);
  }
});
