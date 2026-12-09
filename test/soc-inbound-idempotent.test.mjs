// Pins the IDENTITY of the reply-received report (bin/soc.mjs#commands.inbound) — the add-on's third
// report beside `sent` (done) and `failed` (the attempt did not go out), and the only one of the three
// an add-on genuinely retries: a network read that saw the same reply twice, a crashed run resumed, an
// operator re-running the line by hand.
//
// What it used to do, measured at ca2669f: the default id carried a random suffix
// (`Math.floor(Math.random() * 900 + 100)` — the only nondeterministic write key in the non-test tree)
// and the INSERT carried no `on conflict`, so the same report twice stored TWO `direction = 'in'` rows
// with both calls exiting 0, while a caller that passed its own `--id` got exit 1 and a duplicate-key
// error indistinguishable from a real failure. Knowledge scout-2 calls `interactions` "every message
// in/out" — one row per message — and the operator panes are pure projections of those rows, so one
// reply reported twice read as two replies and the People pane's count read 2.
//
// Four properties are pinned here, none of them provable from stdout text alone — every assertion that
// matters is on rows:
//
//   * the default id is DETERMINISTIC. The same content yields the same id, so the unkeyed retry of a
//     report that already landed collides with itself instead of minting a new key.
//   * `on conflict (id) do nothing` makes the repeat a no-op rather than an error, for a defaulted id
//     and for the caller's own `--id` alike, and `inserted` tells the two apart so a retry can conclude
//     without parsing stderr.
//   * the id is not too COARSE. `ts` and the report's content are both part of the digest, so two
//     genuinely different replies — different text in the same minute, or the same text a minute apart —
//     still store two rows. That is the half that keeps the fix from losing a real reply; it is why the
//     default closes the unkeyed SAME-minute retry only, and why `--id` exists for the rest.
//   * the report's own payload survives: `--reply-to` (the thread link, an FK back into interactions)
//     and `--note` (the operator's note) are stored, and the usage refusals still fire before the first
//     SQL statement.
//
// One honest limit of the coarseness examples, measured by applying the mutants rather than assumed:
// the minute appears TWICE in a defaulted id — in the `-in-<12 digits>-` prefix and as an input to the
// digest — so removing `ts` from the digest ALONE changes no id and no example here fails. What the
// examples pin is that the minute is part of the id at all (removing it from both places fails the
// "same text a minute later" example) and that the report's CONTENT is part of the digest (a digest
// over network and ts alone fails both coarseness examples). The digest's `ts` input is redundant with
// the prefix for uniqueness; it is kept because the digest is meant to cover the whole report.
//
// `commands.sent`'s out-interaction is asserted untouched: that command already carried this
// convention — a deterministic, draft-derived id plus `on conflict (id) do nothing` — and this slice
// copies it into the inbound leg rather than changing it.
//
// Nothing in the database enforces any of this beyond the primary key: `interactions.id` is plain
// `text PRIMARY KEY`, and which id a report gets is decided entirely in commands.inbound.
//
// Runner — built-in node:test, no extra dependency (the convention of test/soc-failed-report.test.mjs
// and test/soc-sent-atomic.test.mjs). A real Postgres is needed: this suite creates its own scratch
// database from schema.sql and drops it again. DSN search order: TEST_DATABASE_URL, then the usual
// local ones; with no live Postgres these tests are skipped honestly.
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_inbound_idem_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

// An explicit --ts keeps every example deterministic: the default ts is UTC to the minute, so a pair of
// calls straddling a minute boundary would otherwise be two different reports by construction. The id
// is still the DEFAULTED one in every example that does not pass --id, which is what is under test.
const TS = '2026-03-04 09:15';
const TS_NEXT_MINUTE = '2026-03-04 09:16';
const POST = 'https://linkedin.example/posts/idempotent-reply';
const PERSON = 'p-inbound-idem';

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

// Run bin/soc.mjs against the scratch database. stdout and stderr are kept apart: which stream a
// message goes to is part of the contract (the refusal is on stderr, the report on stdout).
function soc(args, env = {}) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl, ...env },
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

// Every example scopes its rows by its own post_url, so the tests never see each other's replies.
const inRows = post => sql(
  `select id, ts, network, direction, kind, person, post_url, in_reply_to, text, note
     from interactions where direction = 'in' and post_url = $1 order by id`, [post]);

const countIn = async () => Number(
  (await sql(`select count(*)::int as n from interactions where direction = 'in'`))[0].n);

// A report, with the shared content every example starts from. Overrides win.
function report({ text = 'thanks, this is exactly what we needed', post = POST, ts = TS, extra = [] } = {}) {
  return ['inbound', '--network', 'linkedin', '--person', PERSON, '--url', post,
    '--text', text, '--ts', ts, ...extra];
}

async function reportOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `the report must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful report prints nothing on stderr:\n${r.stderr}`);
  return JSON.parse(r.stdout);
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — inbound idempotency checks skipped';

test('the same unkeyed report twice stores ONE reply: the same deterministic id, both calls exit 0, the second says inserted: false',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The retry an add-on actually makes. At ca2669f the random suffix made the second call a new key
    // and the missing `on conflict` let it through: two rows for one reply, both exits 0.
    const post = POST + '-unkeyed';
    const args = report({ post });

    const first = await reportOk(args);
    assert.equal(first.inserted, true, 'the first report of a reply lands');
    assert.match(first.id, /^li-in-\d{12}-[0-9a-f]{12}$/,
      `the default id must be the network/minute prefix plus a sha256 digest, got ${first.id}`);

    const second = await reportOk(args);
    assert.equal(second.id, first.id,
      'the default id must be derived from the report, not minted at random: the retry must collide with itself');
    assert.equal(second.inserted, false,
      'the repeat must report that the reply was already in, so a retry concludes without parsing an error');

    const rows = await inRows(post);
    assert.equal(rows.length, 1, `one reply reported twice must be ONE row, got ${rows.length}`);
    assert.equal(rows[0].id, first.id);
    assert.equal(rows[0].text, 'thanks, this is exactly what we needed');
  });

test('the same report twice under the caller\'s own --id stores ONE reply and exits 0 both times',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `--id` is the add-on's own idempotency key — the only thing that closes the retry window for
    // good, since the default id contains the minute. At ca2669f the second call exited 1 with
    // `duplicate key value violates unique constraint "interactions_pkey"`: an already-recorded report
    // was indistinguishable from a real failure.
    const post = POST + '-keyed';
    const key = 'li-in-addon-key-0001';
    const args = report({ post, extra: ['--id', key] });

    const first = await reportOk(args);
    assert.deepEqual(first, { id: key, inserted: true }, 'an explicit --id is used verbatim');

    const second = await reportOk(args);
    assert.deepEqual(second, { id: key, inserted: false },
      'the repeat of a keyed report must be a no-op reported as such, not an error');

    const rows = await inRows(post);
    assert.equal(rows.length, 1, `the keyed report twice must be ONE row, got ${rows.length}`);
    assert.equal(rows[0].id, key);
  });

test('two genuinely different replies from the same person on the same post in the same minute store TWO rows',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The control that keeps the id from becoming too coarse: the report's CONTENT is part of the
    // digest, so a second, different reply in the same minute is a second row. An id derived from the
    // network and the minute alone would swallow it, and a lost reply is the one failure this slice
    // must not trade for idempotency.
    const post = POST + '-two-replies';
    const a = await reportOk(report({ post, text: 'does it work with reddit too?' }));
    const b = await reportOk(report({ post, text: 'and what does it cost?' }));

    assert.notEqual(a.id, b.id, 'two different replies must not share an id');
    assert.equal(a.inserted, true);
    assert.equal(b.inserted, true, 'the second, different reply must be stored, not swallowed');

    const rows = await inRows(post);
    assert.equal(rows.length, 2, `two different replies must be TWO rows, got ${rows.length}`);
    assert.deepEqual(rows.map(r => r.text).sort(),
      ['and what does it cost?', 'does it work with reddit too?']);
  });

test('the same text from the same person on the same post a minute later stores TWO rows',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The other half of the coarseness control, and the reason `ts` is in the digest. Scout cannot tell
    // a repeated report from a repeated message without a platform id, so the default is conservative
    // in the direction that never loses a real reply: a time-free digest would collapse these two.
    const post = POST + '-same-text-later';
    const text = 'ping';
    const a = await reportOk(report({ post, text, ts: TS }));
    const b = await reportOk(report({ post, text, ts: TS_NEXT_MINUTE }));

    assert.notEqual(a.id, b.id, 'the minute is part of the id: a report a minute later is a new key');
    assert.equal(b.inserted, true);

    const rows = await inRows(post);
    assert.equal(rows.length, 2, `the same text a minute apart must be TWO rows, got ${rows.length}`);
    assert.deepEqual(rows.map(r => r.ts).sort(), [TS, TS_NEXT_MINUTE]);
  });

test('--reply-to and --note survive the report, and the retry does not disturb them',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The thread link and the operator note are part of the report. `in_reply_to` is an FK back into
    // interactions, so the parent here is a real earlier reply reported by the same command.
    const post = POST + '-thread';
    const parent = await reportOk(report({ post, text: 'the first message in the thread' }));

    const args = report({ post, text: 'answering the first message', extra: ['--reply-to', parent.id, '--note', 'seen by the operator', '--kind', 'dm'] });
    const child = await reportOk(args);
    const repeat = await reportOk(args);
    assert.deepEqual(repeat, { id: child.id, inserted: false });

    const rows = await inRows(post);
    assert.equal(rows.length, 2, `the parent and the one reply to it, got ${rows.length}`);
    const stored = rows.find(r => r.id === child.id);
    assert.equal(stored.in_reply_to, parent.id, 'the thread link must be stored');
    assert.equal(stored.note, 'seen by the operator', 'the operator note must be stored');
    assert.equal(stored.kind, 'dm', '--kind must override the default "reply"');
    assert.equal(stored.person, PERSON);
    assert.equal(stored.network, 'linkedin');
    assert.equal(stored.direction, 'in');
  });

test('the usage refusals still fire before the first SQL statement: no --network and no --text each exit 2 and write nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await countIn();

    const noNetwork = await soc(['inbound', '--text', 'a reply with no network']);
    assert.equal(noNetwork.code, 2, `a missing --network must exit 2:\n${noNetwork.output}`);
    assert.equal(noNetwork.stderr, 'required: --network\n');
    assert.equal(noNetwork.stdout, '');

    const noText = await soc(['inbound', '--network', 'linkedin', '--person', PERSON]);
    assert.equal(noText.code, 2, `a missing --text must exit 2:\n${noText.output}`);
    assert.equal(noText.stderr, 'required: --text\n');
    assert.equal(noText.stdout, '');

    assert.equal(await countIn(), before, 'a refused report must not write a row');
  });

test('the out-interaction of soc sent is untouched: the deterministic d-id convention this slice copied',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `commands.sent` already had the convention (deterministic id plus `on conflict (id) do nothing`);
    // slice 3 mirrors it in `inbound` rather than changing it. Approving is the web surface's job, so
    // the draft is created by the console and moved with SQL, as test/soc-sent-atomic.test.mjs seeds it.
    const body = 'an out-interaction keeps its own id scheme';
    const added = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--note', body,
      '--body', body, '--status', 'waiting']);
    assert.equal(added.code, 0, `soc add failed:\n${added.output}`);
    const id = Number(JSON.parse(added.stdout).id);
    await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);

    const sentUrl = 'https://linkedin.example/posts/sent-by-the-add-on';
    const r = await soc(['sent', String(id), '--url', sentUrl]);
    assert.equal(r.code, 0, `soc sent failed:\n${r.output}`);
    const reported = JSON.parse(r.stdout);
    assert.equal(reported.status, 'sent');
    assert.match(reported.interaction, new RegExp(`^li-\\d{8}-d${id}$`),
      `the out-interaction keeps its draft-derived id, got ${reported.interaction}`);

    const rows = await sql(
      `select id, direction, kind, person, post_url, parent_url, in_reply_to, draft_id
         from interactions where draft_id = $1`, [id]);
    assert.equal(rows.length, 1, 'one send is one out-interaction');
    assert.equal(rows[0].id, reported.interaction);
    assert.equal(rows[0].direction, 'out');
    assert.equal(rows[0].post_url, sentUrl);
    assert.equal(rows[0].in_reply_to, null,
      'the out leg links the thread through parent_url; in_reply_to is the inbound leg\'s column');
  });

test('soc help documents --id and --note and says the report is repeatable', { timeout: 60_000 }, async t => {
  // The two flags commands.inbound has always read were absent from the one place an add-on author
  // looks, so the only key that could make the report idempotent was undiscoverable.
  const r = await soc(['help'], { DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' });
  assert.equal(r.code, 0, `soc help failed:\n${r.output}`);
  const line = r.stdout.split('\n').find(l => l.trim().startsWith('inbound '));
  assert.ok(line, `the help must still carry an "inbound" line:\n${r.stdout}`);
  assert.ok(line.includes('--id'), `the help line must name --id:\n${line}`);
  assert.ok(line.includes('--note'), `the help line must name --note:\n${line}`);
  assert.match(line, /repeatable/,
    `the help line must say the report is repeatable:\n${line}`);
});
