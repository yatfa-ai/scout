// Pins `soc mail-sent --file <journal>` (bin/soc.mjs, scout-455): the way back from
// `scout_mail send --sent-out`. Before it nothing recorded a real send in the base, so the draft stayed
// `approved`, `soc mail-batch` offered it again (the same message could go out twice) and the pacing
// clocks read whenever someone ran `soc sent`, not when the message left.
//
// Properties pinned, on ROWS, EXIT CODES and STREAMS:
//   * an entry records its draft through the same write `soc sent` makes: status sent, sent_at = the
//     journal's time, sent_url = `mid:` + the Message-ID without angle brackets, one ledger row, one out
//     interaction whose minute stamp and id date are the journal's UTC time; `soc approved` and
//     `soc mail-batch` no longer return the draft.
//   * a re-run of the same file writes nothing and reports `already`.
//   * every refusal class is listed with its Message-ID and recipients, writes nothing for that entry
//     and does not stop the others, which are still recorded (exit 3, the complete result on stdout):
//     no ledger.draft, no message_id, unparseable sent_at, no such draft, a draft that is not approved
//     (never forced to sent), a sent draft with another sent_url, a ledger.network / ledger.person that
//     disagrees with the draft.
//   * exit 2 and nothing written for a missing or unreadable --file or a journal that is not a list of
//     objects.
//
// Not pinned here: `soc sent` itself (test/soc-sent-atomic.test.mjs, test/soc-sent-retry.test.mjs, run
// unchanged against the shared helper).
//
// Runner — built-in node:test. A real Postgres is needed for every example; this suite creates its
// own scratch database from schema.sql and drops it again (DSN search order: TEST_DATABASE_URL, then
// the usual local ones; with no live Postgres every example is skipped with ONE reason).
//
// Run: npm test   (or: node --test test/)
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
const mailDir = path.join(repoRoot, 'mail');

const SCRATCH_DB = `scout_soc_mail_sent_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;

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

// stdout and stderr stay apart: a refusal on stderr must never be readable as part of the batch.
function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl },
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

async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from contact_points');
  await sql('delete from people');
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — mail-sent checks skipped';

// A person with N active email contact points (their addresses), filed through the real writers.
async function person(id, addresses = [`${id}@example.test`]) {
  await socOk(['person', '--id', id, '--name', `Person ${id}`, '--network', 'linkedin']);
  for (const a of addresses) {
    await socOk(['contact', '--person', id, '--channel', 'email', '--address', a]);
  }
  return id;
}

const campaign = async (name, status = 'active') => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, 'mail batch', $2) returning id`,
  [name, status]))[0].id;

const draftPerson = new Map();

// An approved draft, filed by the console and moved with SQL (approving is the web surface's job).
async function approved({ network = 'email', kind = 'dm', body = 'Hello there', person = null, campaignId = null, approvedAgo = 0 } = {}) {
  const args = ['add', '--network', network, '--kind', kind, '--body', body, '--note', 'n', '--status', 'waiting'];
  if (person !== null) args.push('--person', person);
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const id = Number(JSON.parse((await socOk(args)).stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() - make_interval(mins => $2) where id = $1`,
    [id, approvedAgo]);
  draftPerson.set(id, person);
  return id;
}


const batch = () => soc(['mail-batch', '--from', 'ops@example.test', '--subject', 'Hi']);

let fileSeq = 0;
function journalFile(entries) {
  const f = path.join(os.tmpdir(), `scout-mail-sent-${process.pid}-${fileSeq++}.json`);
  fs.writeFileSync(f, typeof entries === 'string' ? entries : JSON.stringify(entries));
  return f;
}
const mailSent = entries => soc(['mail-sent', '--file', journalFile(entries)]);
const entry = (draft, o = {}) => ({
  thread: String(draft), message_id: `<m${draft}@scout.test>`, to: [`${draftPerson.get(draft)}@example.test`],
  ledger: { network: 'email', person: draftPerson.get(draft), draft: String(draft) }, sent_at: '2026-12-20T09:07:42Z', ...o });
const snap = async () => JSON.stringify([
  await sql('select * from drafts order by id'), await sql('select * from ledger order by id'), await sql('select * from interactions order by id')]);

async function twoDrafts() {
  await reset();
  await person('p1');
  await person('p2');
  return [await approved({ person: 'p1', body: 'Body one', approvedAgo: 10 }), await approved({ person: 'p2', body: 'Body two', approvedAgo: 5 })];
}

test('an entry records its draft with the journal time and a mid: url, and the hand-out stops offering it', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1');
  const d = await approved({ person: 'p1', body: 'Hello there' });
  assert.equal(JSON.parse((await batch()).stdout).length, 1);
  const r = await mailSent([{ ...entry(d, { ledger: { network: 'email', person: 'p1', draft: String(d) } }), thread: 'ignored', message_id: '<abc.123@scout.test>' }]);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout), { count: 1, recorded: 1, already: 0, refused: [] });
  const [row] = await sql(`select status, to_char(sent_at at time zone 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"') as sent_at, sent_url from drafts where id = $1`, [d]);
  assert.deepEqual(row, { status: 'sent', sent_at: '2026-12-20T09:07:42Z', sent_url: 'mid:abc.123@scout.test' });
  const ledger = await sql('select at, network, topic, url, outcome, addon from ledger');
  assert.deepEqual(ledger, [{ at: '2026-12-20 09:07', network: 'email', topic: 'n', url: 'mid:abc.123@scout.test', outcome: null, addon: null }]);
  const inter = await sql('select id, ts, network, direction, person, post_url, draft_id from interactions');
  assert.deepEqual(inter, [{ id: `em-20261220-d${d}`, ts: '2026-12-20 09:07', network: 'email', direction: 'out', person: 'p1', post_url: 'mid:abc.123@scout.test', draft_id: String(d) }]);
  assert.deepEqual(JSON.parse((await socOk(['approved'])).stdout), []);
  assert.deepEqual(JSON.parse((await batch()).stdout), []);
});

test('re-running the same file writes nothing and reports already for every entry', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a, b] = await twoDrafts();
  const file = journalFile([entry(a), entry(b)]);
  assert.equal((await soc(['mail-sent', '--file', file])).code, 0);
  const before = await snap();
  const r = await soc(['mail-sent', '--file', file]);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout), { count: 2, recorded: 0, already: 2, refused: [] });
  assert.equal(await snap(), before);
});

test('a draft already sent with a different sent_url, or not approved, or missing, is refused and left alone; the rest is recorded', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a, b] = await twoDrafts();
  await person('p3');
  const sentOther = await approved({ person: 'p3' });
  await socOk(['sent', String(sentOther), '--url', 'https://example.test/hand-sent']);
  await person('p4');
  const skipped = await approved({ person: 'p4' });
  await sql(`update drafts set status = 'skipped', skip_reason = 'no' where id = $1`, [skipped]);
  const before = JSON.stringify([await sql('select * from drafts where id = any($1) order by id', [[sentOther, skipped]])]);
  const r = await mailSent([
    entry(a), entry(sentOther), entry(skipped), entry(999999), entry(b)]);
  assert.equal(r.code, 3, r.output);
  const res = JSON.parse(r.stdout);
  assert.deepEqual([res.count, res.recorded, res.already], [5, 2, 0]);
  assert.deepEqual(res.refused.map(x => [x.message_id, x.draft]), [
    [`<m${sentOther}@scout.test>`, String(sentOther)], [`<m${skipped}@scout.test>`, String(skipped)], ['<m999999@scout.test>', '999999']]);
  assert.match(res.refused[0].reason, /already sent with a different sent_url/);
  assert.match(res.refused[1].reason, /status "skipped", not approved/);
  assert.match(res.refused[2].reason, /no such draft/);
  assert.deepEqual(res.refused[0].to, ['p3@example.test']);
  assert.equal(JSON.stringify([await sql('select * from drafts where id = any($1) order by id', [[sentOther, skipped]])]), before);
  assert.deepEqual((await sql(`select id from drafts where status = 'sent' order by id`)).map(x => Number(x.id)), [a, b, sentOther]);
});

test('an entry with no ledger.draft is listed with its Message-ID and recipients, nothing is filed on its thread, and the other entries are still recorded', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a, b] = await twoDrafts();
  const noLedger = { thread: String(a), message_id: '<orphan@scout.test>', to: ['x@example.test', 'y@example.test'], sent_at: '2026-12-20T10:00:00Z' };
  const r = await mailSent([noLedger, entry(b)]);
  assert.equal(r.code, 3, r.output);
  const res = JSON.parse(r.stdout);
  assert.deepEqual([res.count, res.recorded, res.already], [2, 1, 0]);
  assert.equal(res.refused.length, 1);
  assert.equal(res.refused[0].message_id, '<orphan@scout.test>');
  assert.deepEqual(res.refused[0].to, ['x@example.test', 'y@example.test']);
  assert.match(res.refused[0].reason, /no ledger\.draft/);
  assert.equal((await sql('select status from drafts where id = $1', [a]))[0].status, 'approved');
  assert.equal((await sql('select status from drafts where id = $1', [b]))[0].status, 'sent');
});

test('a ledger.network or ledger.person that disagrees with the draft, a missing message_id and an unparseable sent_at are each refused', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a, b] = await twoDrafts();
  await person('p3');
  const c = await approved({ person: 'p3' });
  await person('p4');
  const d = await approved({ person: 'p4' });
  const before = await snap();
  const r = await mailSent([
    entry(a, { ledger: { network: 'linkedin', person: 'p1', draft: String(a) } }),
    entry(b, { ledger: { network: 'email', person: 'someone-else', draft: String(b) } }),
    entry(c, { message_id: undefined }),
    entry(d, { sent_at: '2026-12-20 09:07:42' }),
    entry(d, { sent_at: '2026-02-30T09:07:42Z' }),
  ]);
  assert.equal(r.code, 3, r.output);
  const res = JSON.parse(r.stdout);
  assert.deepEqual([res.count, res.recorded, res.already, res.refused.length], [5, 0, 0, 5]);
  assert.match(res.refused[0].reason, /ledger\.network "linkedin" disagrees/);
  assert.match(res.refused[1].reason, /ledger\.person "someone-else" disagrees/);
  assert.match(res.refused[2].reason, /no message_id/);
  assert.match(res.refused[3].reason, /unparseable sent_at/);
  assert.match(res.refused[4].reason, /unparseable sent_at/);
  assert.equal(await snap(), before);
});

test('two entries for one draft: the first records it, the second with the same Message-ID is already and with another is refused', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a] = await twoDrafts();
  const r = await mailSent([entry(a), entry(a), entry(a, { message_id: '<other@scout.test>' })]);
  assert.equal(r.code, 3, r.output);
  const res = JSON.parse(r.stdout);
  assert.deepEqual([res.recorded, res.already, res.refused.length], [1, 1, 1]);
  assert.equal((await sql('select count(*)::int as n from ledger'))[0].n, 1);
});

test('stdin works, an empty journal is a no-op, and an unusable --file is exit 2 with nothing written', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a] = await twoDrafts();
  const before = await snap();
  assert.deepEqual(JSON.parse((await mailSent([])).stdout), { count: 0, recorded: 0, already: 0, refused: [] });
  for (const bad of ['{"a":1}', '[1]', '[[]]', '[null]', 'not json']) {
    const r = await mailSent(bad);
    assert.equal(r.code, 2, `${bad}: ${r.output}`);
    assert.equal(r.stdout, '');
  }
  assert.equal((await soc(['mail-sent'])).code, 2);
  assert.equal((await soc(['mail-sent', '--file', '/nonexistent/journal.json'])).code, 2);
  assert.equal(await snap(), before);
  const r = await new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, 'mail-sent', '--file', '-'], { env: { ...process.env, DATABASE_URL: dbUrl }, stdio: ['pipe', 'pipe', 'pipe'] });
    let stdout = '';
    c.stdout.on('data', x => { stdout += x; });
    c.on('exit', code => resolve({ code, stdout }));
    c.on('error', reject);
    c.stdin.end(JSON.stringify([entry(a)]));
  });
  assert.equal(r.code, 0);
  assert.deepEqual(JSON.parse(r.stdout), { count: 1, recorded: 1, already: 0, refused: [] });
});

test('a database failure on a later entry rolls the whole file back, and the re-run records everything', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const [a, b] = await twoDrafts();
  const before = await snap();
  await sql(`create function fail_b() returns trigger language plpgsql as $$ begin if new.draft_id = ${b} then raise exception 'injected'; end if; return new; end $$`);
  await sql('create trigger fail_b before insert on interactions for each row execute function fail_b()');
  try {
    const r = await mailSent([entry(a), entry(b)]);
    assert.equal(r.code, 1, r.output);
    assert.equal(await snap(), before);
  } finally {
    await sql('drop trigger fail_b on interactions');
    await sql('drop function fail_b()');
  }
  const r = await mailSent([entry(a), entry(b)]);
  assert.deepEqual(JSON.parse(r.stdout), { count: 2, recorded: 2, already: 0, refused: [] });
});
