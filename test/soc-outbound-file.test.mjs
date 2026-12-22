// Pins `soc outbound --file <path|->` (bin/soc.mjs#outboundBatch): the JSONL door that files the
// hand-sent messages `scout_mail sent-sync --hand-out` writes, beside the one-message flag form
// (test/soc-outbound.test.mjs) and the inbound batch (test/soc-inbound-file.test.mjs).
//
// Properties pinned, every assertion on rows and exit codes:
//   * a valid file stores one out interaction per line (no draft, no campaign, no add-on, default kind
//     dm, a T stamp stored as a space) and answers {count, inserted, results};
//   * the same file again exits 0 with inserted 0 and the row count unchanged (on conflict (id));
//   * a line naming an address resolves it through contact_points; an address with no contact point,
//     a person that does not exist and a network that is not a channel are exit 3 naming the line and
//     store NOTHING, the lines before it included (all or nothing);
//   * a file that is malformed (bad JSON, an unknown key, a campaign or draft key, both or neither of
//     person|address, a bad kind, an approximate or impossible ts) is exit 2 naming the line, nothing stored;
//   * --file with a per-message flag is exit 2; `-` reads stdin; a blank file is {count: 0};
//   * the filed rows are the ones the existing readers serve: `soc funnel` counts the touch
//     (HAND_SENT_SINCE_STAGE) and `soc needs-reply` drops a person whose latest interaction it is;
//   * the flag form is unchanged, and contract_version stays 1.
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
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

const SCRATCH_DB = `scout_soc_outbound_file_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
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

function soc(args, { input = '' } = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // env wins over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
      env: { ...process.env, DATABASE_URL: dbUrl },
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

async function socOk(args, opts) {
  const r = await soc(args, opts);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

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
});


const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- outbound --file checks skipped';

async function reset() {
  await sql('delete from contact_points');
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from leads');
  await sql('delete from people');
  await sql('delete from campaigns');
}
async function person(id) {
  await sql(`insert into people (id, name, network, first_seen, status, researched_at, timezone)
             values ($1, $2, 'linkedin', current_date, 'watching', '2026-10-15T00:00:00Z', 'Europe/Berlin')`,
    [id, `Name of ${id}`]);
}
const lead = async (id, stage, stageAt = '2026-11-01T10:00:00Z') => {
  await person(id);
  await sql(`insert into leads (person, stage, stage_at) values ($1, $2, $3)`, [id, stage, stageAt]);
};
const interactions = () => sql(`select * from interactions order by id`);
const countRows = async () => (await sql(`select count(*)::int as n from interactions`))[0].n;

const jsonl = lines => lines.map(l => (typeof l === 'string' ? l : JSON.stringify(l))).join('\n') + '\n';
const tmp = [];
function fileOf(text) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'soc-outbound-file-'));
  tmp.push(dir);
  const p = path.join(dir, 'hand.jsonl');
  fs.writeFileSync(p, text);
  return p;
}
after(() => { for (const d of tmp) fs.rmSync(d, { recursive: true, force: true }); });

const mail = (extra = {}) => ({ network: 'email', person: 'ann', text: 'Thursday works for me.', ts: '2026-12-01 08:15', id: 'mailout-0123456789abcdef', ...extra });

async function refused(args, code, opts) {
  const before = await countRows();
  const r = await soc(args, opts);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
  assert.equal(await countRows(), before, 'a refusal writes nothing');
  return r.stderr;
}

test('a file stores one out interaction per line: no draft, no campaign, no add-on, kind dm, a T stamp as a space, the caller id', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await person('bob');
  const file = fileOf(jsonl([
    mail(),
    mail({ person: 'bob', id: 'mailout-fedcba9876543210', ts: '2026-12-02T09:00', kind: 'reply', url: 'https://x/1', note: 'n1' }),
  ]));
  const r = JSON.parse((await socOk(['outbound', '--file', file])).stdout);
  assert.deepEqual([r.count, r.inserted], [2, 2]);
  assert.deepEqual(r.results, [{ id: 'mailout-0123456789abcdef', inserted: true }, { id: 'mailout-fedcba9876543210', inserted: true }]);
  const rows = await interactions();
  assert.deepEqual(rows.map(x => [x.id, x.direction, x.kind, x.person, x.network, x.ts, x.post_url, x.text, x.note, x.draft_id, x.addon, x.campaign_id, x.in_reply_to]), [
    ['mailout-0123456789abcdef', 'out', 'dm', 'ann', 'email', '2026-12-01 08:15', null, 'Thursday works for me.', null, null, null, null, null],
    ['mailout-fedcba9876543210', 'out', 'reply', 'bob', 'email', '2026-12-02 09:00', 'https://x/1', 'Thursday works for me.', 'n1', null, null, null, null],
  ]);
});

test('the same file again is exit 0 with inserted 0 and the same rows', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const file = fileOf(jsonl([mail(), mail({ id: 'mailout-1111111111111111', text: 'second' })]));
  await socOk(['outbound', '--file', file]);
  const before = await interactions();
  const again = JSON.parse((await socOk(['outbound', '--file', file])).stdout);
  assert.deepEqual([again.count, again.inserted], [2, 0]);
  assert.deepEqual(again.results.map(x => x.inserted), [false, false]);
  assert.deepEqual(await interactions(), before);
});

test('a line without an id gets the id `soc outbound` derives: the same message by flags and by file is one row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const flagForm = JSON.parse((await socOk(['outbound', '--network', 'email', '--person', 'ann', '--text', 'hello',
    '--ts', '2026-12-01 09:30'])).stdout);
  const file = fileOf(jsonl([{ network: 'email', person: 'ann', text: 'hello', ts: '2026-12-01T09:30' }]));
  const batch = JSON.parse((await socOk(['outbound', '--file', file])).stdout);
  assert.deepEqual([batch.results[0].id, batch.results[0].inserted], [flagForm.id, false]);
  assert.equal(await countRows(), 1);
});

test('a line without a ts takes the current UTC minute, the same for every line of the run', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await socOk(['outbound', '--file', fileOf(jsonl([{ network: 'email', person: 'ann', text: 'a' }, { network: 'email', person: 'ann', text: 'b' }]))]);
  const stamps = (await interactions()).map(x => x.ts);
  assert.equal(stamps.length, 2);
  assert.equal(stamps[0], stamps[1]);
  assert.match(stamps[0], /^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$/);
});

test('a line naming an address resolves the person through contact_points, case-insensitively, and is the same row as person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await sql(`insert into contact_points (person, channel, address, status) values ('ann', 'email', 'Ann@Example.com', 'bounced')`);
  const base = { network: 'email', text: 'by mail', ts: '2026-12-02 10:00' };
  const a = JSON.parse((await socOk(['outbound', '--file', fileOf(jsonl([{ ...base, address: 'ann@example.COM' }]))])).stdout);
  const b = JSON.parse((await socOk(['outbound', '--file', fileOf(jsonl([{ ...base, person: 'ann' }]))])).stdout);
  assert.equal(a.inserted, 1);
  assert.deepEqual([b.inserted, b.results[0].id], [0, a.results[0].id], 'a bounced contact point still resolves; the person form is the same row');
  const rows = await interactions();
  assert.deepEqual([rows.length, rows[0].person, rows[0].network], [1, 'ann', 'email']);
});

test('an address with no contact point makes the whole file exit 3 naming its line and stores nothing, the lines before it included', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await sql(`insert into contact_points (person, channel, address) values ('ann', 'email', 'ann@example.com')`);
  const file = fileOf(jsonl([mail(), mail({ person: undefined, address: 'nobody@example.org', id: 'mailout-2222222222222222' })]));
  const err = await refused(['outbound', '--file', file], 3);
  assert.match(err, /--file line 2: no contact point for email address "nobody@example\.org" \(nothing was written\)/);
});

test('a person that does not exist and a network that is not a channel are exit 3 naming the line, nothing stored', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  assert.match(await refused(['outbound', '--file', fileOf(jsonl([mail(), mail({ person: 'ghost', id: 'mailout-3' })]))], 3),
    /--file line 2: no such person ghost/);
  assert.match(await refused(['outbound', '--file', fileOf(jsonl([mail(), mail({ network: 'myspace', id: 'mailout-4' })]))], 3),
    /--file line 2: network "myspace"/);
});

test('a malformed file is exit 2 naming the line and stores nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const cases = [
    [[mail(), 'not json'], /line 2: not valid JSON/],
    [[mail(), '[1]'], /line 2: expected a JSON object/],
    [[mail(), mail({ bogus: 'x' })], /line 2: unknown key "bogus"/],
    [[mail(), mail({ campaign: '3' })], /line 2: "campaign" is not accepted/],
    [[mail(), mail({ draft: '3' })], /line 2: "draft" is not accepted/],
    [[mail(), mail({ addon: 'x' })], /line 2: "addon" is not accepted/],
    [[mail(), mail({ text: 5 })], /line 2: "text" must be a string/],
    [[mail(), mail({ text: undefined })], /line 2: "text" is required/],
    [[mail(), mail({ text: '' })], /line 2: "text" must not be empty/],
    [[mail(), mail({ network: undefined })], /line 2: "network" is required/],
    [[mail(), mail({ person: undefined })], /line 2: give "person" or "address"/],
    [[mail(), mail({ address: 'a@b.c' })], /line 2: "person" and "address" both name/],
    [[mail(), mail({ kind: 'carrier-pigeon' })], /line 2: "kind" "carrier-pigeon": expected post, comment, reply, thread, connect, dm/],
    [[mail(), mail({ ts: '~2026-12' })], /line 2: "ts" "~2026-12": expected a real minute stamp/],
    [[mail(), mail({ ts: '2026-02-30 10:00' })], /line 2: "ts" "2026-02-30 10:00": expected a real minute stamp/],
  ];
  for (const [lines, pattern] of cases) {
    assert.match(await refused(['outbound', '--file', fileOf(jsonl(lines))], 2), pattern);
  }
});

test('a missing --file path, an unreadable file and a per-message flag beside --file are exit 2', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const file = fileOf(jsonl([mail()]));
  await refused(['outbound', '--file', path.join(path.dirname(file), 'nope.jsonl')], 2);
  for (const extra of [['--text', 'x'], ['--person', 'ann'], ['--campaign', '1'], ['--id', 'k']]) {
    assert.match(await refused(['outbound', '--file', file, ...extra], 2), /--file cannot be combined with/);
  }
});

test('--file - reads the batch from stdin, and a blank file is {count: 0}', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const r = JSON.parse((await socOk(['outbound', '--file', '-'], { input: jsonl([mail()]) })).stdout);
  assert.deepEqual([r.count, r.inserted], [1, 1]);
  const blank = JSON.parse((await socOk(['outbound', '--file', '-'], { input: '\n\n' })).stdout);
  assert.deepEqual(blank, { count: 0, inserted: 0, results: [] });
  assert.equal(await countRows(), 1);
});

test('a database refusal rolls back the lines before it (one transaction)', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  // A text beyond what an index or column accepts is not a portable way to fail; a NUL byte is refused by Postgres on every version.
  const file = fileOf(jsonl([mail(), mail({ id: 'mailout-5555555555555555', text: 'bad \u0000 byte' })]));
  const r = await soc(['outbound', '--file', file]);
  assert.equal(r.code, 1, r.output);
  assert.match(r.stderr, /--file line 2: .*\(nothing was written\)/);
  assert.equal(await countRows(), 0, 'line 1 was rolled back');
});

test('a filed message is counted by soc funnel (HAND_SENT_SINCE_STAGE) and drops the person from soc needs-reply', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected');
  await socOk(['inbound', '--network', 'email', '--person', 'ann', '--text', 'question?', '--ts', '2026-12-01 07:00']);
  const blockerOf = async () => JSON.parse((await socOk(['funnel'])).stdout).people.find(p => p.person === 'ann');
  const listed = async () => JSON.parse((await socOk(['needs-reply'])).stdout).map(r => r.id);
  assert.equal((await blockerOf()).hand_sent_since_stage, 0);
  assert.deepEqual(await listed(), ['ann']);
  await socOk(['outbound', '--file', fileOf(jsonl([mail()]))]);
  const row = await blockerOf();
  assert.equal(row.hand_sent_since_stage, 1);
  assert.deepEqual(await listed(), []);
});

test('the flag form is unchanged beside --file, and --file does not touch the add-on contract', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const one = JSON.parse((await socOk(['outbound', '--network', 'email', '--person', 'ann', '--text', 'hi', '--ts', '2026-12-01 09:00'])).stdout);
  assert.equal(one.inserted, true);
  const contract = JSON.parse(spawnSync(process.execPath, [socPath, 'contract'], { env: { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' } }).stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.ok(!('outbound' in contract.commands));
});

test('help documents --file on the outbound line', () => {
  const help = spawnSync(process.execPath, [socPath, 'help'], { env: { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' } });
  const line = help.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('outbound '));
  assert.ok(line.includes('--file'), 'outbound help names --file');
  assert.match(line, /mailout-/);
});
