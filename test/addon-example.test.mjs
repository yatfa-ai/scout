// Pins examples/outbox-addon.mjs — the add-on authoring kit's teaching example — and the guide
// that walks through it, docs/writing-an-add-on.md.
//
// What they are for. Until this kit existed the add-on contract was a reference (docs/add-ons.md)
// and nothing else: a second person had to read another add-on's scripts to learn how an add-on is
// installed, configured and run. An example is the part of the kit that can go FALSE silently. A
// renamed flag, an exit code that changed meaning, a hand-out that stopped carrying `body`, and the
// file a newcomer copies still looks like an add-on while describing a contract that no longer
// exists — and every other suite stays green, because nothing runs it. So the example is RUN here,
// against a scratch database, through the whole cycle it teaches, and every assertion is on rows,
// files and exit codes rather than on its prose.
//
// Eleven properties are pinned:
//
//   * the cycle. Approved drafts are taken from the hand-out with `--addon`, written one file each
//     into OUTBOX_DIR, and reported `sent` — which puts the add-on's name on the ledger row AND on
//     the out-interaction (the two halves test/soc-report-attribution.test.mjs pins for `soc sent`
//     itself). The CSV's reply is brought back with `--addon`, so the in-interaction is attributed
//     too. One run, three reports, one name on all of them.
//   * the re-check. A draft that is no longer `approved` when the example reaches it is left alone:
//     no file, no report. The hand-out is a read and not a lease, and the race is staged here with a
//     stand-in checkout whose `soc` reports one draft sent the moment the example reads it.
//   * retry-safety. The same CSV read twice stores ONE reply: the example passes `--id`, its own key
//     derived from the row, which is what makes `soc inbound` idempotent for good.
//   * the file as another program writes it. A reply CSV with CRLF line endings and a leading UTF-8
//     byte-order mark — what a spreadsheet saves — is stored exactly: no `\r` in the text, no BOM in
//     the network, and the same reply saved again with LF endings is still one reply, because the
//     key is hashed from the line after both are dropped.
//   * the threaded reply. The CSV's `draft` column names a draft the example itself reported sent in the
//     same run; the stored reply's in_reply_to is the out-interaction `soc sent` minted, and a second
//     run stores nothing more. An empty column leaves the reply unthreaded.
//   * the refused batch. A `draft` that does not exist makes `soc inbound` exit 3 with nothing written;
//     the example exits non-zero, names the refusal on stderr, and no reply from the file is stored.
//   * the pause. A paused add-on is handed nothing, so the example writes nothing — no file, no
//     ledger row, no interaction of either direction — and still exits 0. Exit 3 on the hand-out is
//     "not now", not an error, and this is the reading the guide teaches.
//   * the failed attempt. An OUTBOX_DIR that cannot be written is reported `soc failed`: the draft
//     goes back to `waiting` with the approval cleared, the reason on it and the add-on's name in
//     `fail_addon`, and NOTHING goes out — no ledger row, no out-interaction. The replies are still
//     brought back in that same run, because reporting is never gated by a stop or a failure.
//   * the bound. The cap and the gap are checked once per hand-out, so Scout hands over more than the
//     operator allows; the example takes the add-on's cap less its sends in the last 24 hours
//     (`soc addons`, `soc pace --addon`) and, when a gap is set, one row per run. Rows it does not
//     take stay `approved`; a cap already reached is refused at the hand-out (exit 3, nothing written).
//   * it stays an example. Node built-ins only, and no network API anywhere in it: the file is the
//     proof that the whole contract needs no `http`, no `net` and no `fetch`.
//   * the guide names it. docs/writing-an-add-on.md points at `examples/outbox-addon.mjs` and that
//     path exists, so the walkthrough has a subject.
//
// Runner — built-in node:test, no extra dependency (the convention of
// test/soc-report-attribution.test.mjs, whose scratch-database harness this file copies). A real
// Postgres is needed for the DB-gated ones: the example talks to Scout through `soc` and every claim
// is about rows. This suite creates its own scratch database from schema.sql and drops it again.
// DSN search order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres those tests
// are skipped honestly, and the two that read files still run.
//
// Run: npm test   (or: node --test test/addon-example.test.mjs)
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
const examplePath = path.join(repoRoot, 'examples', 'outbox-addon.mjs');
const guidePath = path.join(repoRoot, 'docs', 'writing-an-add-on.md');

// Every example run gets its own folders, and none of them touches ./data.
const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-addon-example-'));

const SCRATCH_DB = `scout_addon_example_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database

const NAME = 'outbox-example';
const POST = 'https://linkedin.example/posts/example-reply';
const PERSON = 'p-addon-example';
// The reply's text carries a comma on purpose: it is the LAST field of the CSV, and the example
// must not lose everything after the fifth one.
const TEXT = 'thanks, that is exactly what we needed';
const TS = '2026-05-06 11:22';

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

// Run a script with this run's scratch database in the environment it inherits. The example needs
// nothing else: `soc` reads DATABASE_URL from the environment this process hands down to it.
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

// The example, the way an operator runs it: its four variables in the environment and nothing else.
// SCOUT_DIR is this checkout, which is the convention the guide names — unless a test hands it a
// stand-in checkout to stage something the real console cannot.
const example = (outbox, csv, addon = NAME, scoutDir = repoRoot) => run(examplePath, [],
  { SCOUT_DIR: scoutDir, ADDON_NAME: addon, OUTBOX_DIR: outbox, REPLIES_CSV: csv });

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
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// An approved draft: created the way the console can and then moved with SQL, because approving is
// the web surface's job (as test/soc-report-attribution.test.mjs seeds it). The note is the ledger
// row's topic, which is how a test finds its own rows.
async function approvedDraft(note) {
  const r = await socOk(['add', '--network', 'linkedin', '--kind', 'comment', '--note', note,
    '--body', note, '--status', 'waiting']);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  return id;
}

const draftStatus = async id => (await sql(`select status from drafts where id = $1`, [id]))[0].status;

// Every example test starts from an empty database, so what it asserts is exactly what it seeded —
// the hand-out returns every approved draft there is, and a leftover from an earlier test would be
// reported on by this one.
const reset = () => sql(
  'truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');

const counts = async () => (await sql(
  `select (select count(*)::int from ledger) l,
          (select count(*)::int from interactions where direction = 'out') o,
          (select count(*)::int from interactions where direction = 'in') i`))[0];

function writeCsv(csv, rows = [[ 'linkedin', PERSON, POST, TS, '', TEXT ]]) {
  fs.writeFileSync(csv, rows.map(row => row.join(',')).join('\n') + '\n');
  return csv;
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
  fs.rmSync(workDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — add-on example checks skipped';

test('the example takes the approved drafts, writes one file each and attributes every report to the add-on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    const first = await approvedDraft('first approved text for the example');
    const second = await approvedDraft('second approved text for the example');
    const outbox = path.join(workDir, 'outbox');
    const csv = writeCsv(path.join(workDir, 'replies.csv'));

    const r = await example(outbox, csv);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '', `a run with nothing refused prints nothing on stderr:\n${r.stderr}`);

    // The drafts are sent, each stamped with the file the example wrote for it.
    const drafts = await sql(`select id, status, sent_url from drafts where id = any($1) order by id`, [[first, second]]);
    assert.deepEqual(drafts.map(d => d.status), ['sent', 'sent'], 'every handed-out draft must be reported sent');
    assert.deepEqual(drafts.map(d => d.sent_url), [first, second].map(id => `file://${path.join(outbox, `${id}.txt`)}`),
      'the reported url must be the file the example wrote');

    // The channel itself: one file per draft, holding the text and nothing else.
    assert.deepEqual(fs.readdirSync(outbox).sort(), [`${first}.txt`, `${second}.txt`].sort(),
      'the outbox must hold exactly one file per approved draft');
    assert.equal(fs.readFileSync(path.join(outbox, `${first}.txt`), 'utf8'), 'first approved text for the example\n',
      'the file must hold the draft\'s text');

    // Both halves of the send report carry the add-on's name, and so does the reply it brought back.
    assert.deepEqual(await sql(`select topic, addon from ledger order by id`), [
      { topic: 'first approved text for the example', addon: NAME },
      { topic: 'second approved text for the example', addon: NAME },
    ], 'every ledger row must be attributed to the add-on');
    // `interactions.draft_id` is a bigint, which node-postgres hands back as a string.
    assert.deepEqual(await sql(`select draft_id, addon from interactions where direction = 'out' order by draft_id`),
      [{ draft_id: String(first), addon: NAME }, { draft_id: String(second), addon: NAME }],
      'every out-interaction must be attributed to the add-on');
    assert.deepEqual(await sql(
      `select network, direction, kind, person, post_url, text, addon from interactions where direction = 'in'`),
      [{ network: 'linkedin', direction: 'in', kind: 'reply', person: PERSON, post_url: POST, text: TEXT, addon: NAME }],
      'the reply must be stored once, whole, and attributed to the add-on');
  });

test('a draft that is no longer approved when the example reaches it is left alone: the hand-out is a read, not a lease',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The re-check with `soc show` is the only thing standing between the hand-out and a second
    // send of a message that is already out. Nothing is reserved between the two calls, so this is
    // the ordinary shape: two instances, or an operator, and one of them gets there first. The race
    // is staged with a stand-in checkout whose `soc` reports a draft sent the moment the example
    // reads it — the send landing between the hand-out and the re-check — and what is asserted is
    // that the example writes NO file for that draft: with the re-check removed it writes one.
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    const taken = await approvedDraft('a draft another instance sends first');
    const kept = await approvedDraft('a draft this instance still has time for');
    const standIn = path.join(workDir, 'stand-in-checkout');
    fs.mkdirSync(path.join(standIn, 'bin'), { recursive: true });
    fs.writeFileSync(path.join(standIn, 'bin', 'soc.mjs'), [
      "import { spawnSync } from 'node:child_process';",
      `const real = ${JSON.stringify(socPath)};`,
      'const args = process.argv.slice(2);',
      `if (args[0] === 'show' && args[1] === ${JSON.stringify(String(taken))}) spawnSync(process.execPath,`,
      "  [real, 'sent', args[1], '--url', 'file:///tmp/another-instance'], { stdio: 'ignore' });",
      "const r = spawnSync(process.execPath, [real, ...args], { encoding: 'utf8' });",
      "process.stdout.write(r.stdout ?? '');",
      "process.stderr.write(r.stderr ?? '');",
      'process.exit(r.status ?? 1);',
      '',
    ].join('\n'));
    const outbox = path.join(workDir, 'outbox-race');
    const csv = writeCsv(path.join(workDir, 'replies-race.csv'), []);

    const r = await example(outbox, csv, NAME, standIn);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);

    assert.deepEqual(fs.readdirSync(outbox), [`${kept}.txt`],
      'only the draft that was still approved may be written out: the other one was sent by someone else');
    assert.equal(await draftStatus(taken), 'sent', 'the draft the other instance sent stays sent');
    assert.equal(await draftStatus(kept), 'sent', 'and the draft this run took is reported sent');
    assert.equal((await sql(`select addon from ledger where topic = 'a draft this instance still has time for'`))[0].addon,
      NAME, 'by this add-on');
  });

test('a second run with the same CSV stores no second reply', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // `soc inbound` is the only retry-safe report, and a caller that passes `--id` makes it safe for
  // good: the example derives its key from the row, so a re-run — a crashed run resumed, the same
  // file read again — is the same report and not a second reply.
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
  const id = await approvedDraft('a draft whose reply is reported twice');
  const outbox = path.join(workDir, 'outbox-retry');
  const csv = writeCsv(path.join(workDir, 'replies-retry.csv'));

  const firstRun = await example(outbox, csv);
  assert.equal(firstRun.code, 0, `the first run must exit 0:\n${firstRun.output}`);
  const secondRun = await example(outbox, csv);
  assert.equal(secondRun.code, 0, `the second run must exit 0:\n${secondRun.output}`);

  assert.deepEqual(await counts(), { l: 1, o: 1, i: 1 },
    'the second run must add nothing: one send, one out-interaction, one reply');
  assert.equal(await draftStatus(id), 'sent', 'and must not touch the draft the first run sent');

  // And it is ONE row because the example's own key says so: `--id` is the add-on's, not Scout's
  // derived one, so the retry is safe for good rather than until the minute changes.
  const reply = (await sql(`select id from interactions where direction = 'in'`))[0];
  assert.match(reply.id, new RegExp(`^${NAME}-[0-9a-f]{12}\$`),
    'the reply must be stored under the key the example derived from the row');
});

test('a CSV of several replies is brought back in one batch: every row stored once, the same file again stores nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // Step 3 sends the whole CSV to one `soc inbound --file -` call (one transaction), so the rows are
    // checked here, not the call count: all three replies stored, attributed, and a second run adds none.
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    const outbox = path.join(workDir, 'outbox-batch');
    const csv = writeCsv(path.join(workDir, 'replies-batch.csv'), [
      ['linkedin', PERSON, POST, TS, '', TEXT],
      ['x', PERSON, POST, TS, '', 'and a second, longer reply, with commas'],
      ['reddit', PERSON, POST, '2026-05-06 11:23', '', 'a third'],
    ]);

    const first = await example(outbox, csv);
    assert.equal(first.code, 0, `the example must exit 0, got ${first.code}:\n${first.output}`);
    assert.deepEqual(await sql(`select network, text, addon from interactions where direction = 'in' order by network`), [
      { network: 'linkedin', text: TEXT, addon: NAME },
      { network: 'reddit', text: 'a third', addon: NAME },
      { network: 'x', text: 'and a second, longer reply, with commas', addon: NAME },
    ], 'every CSV row must be stored once, whole, and attributed to the add-on');

    const second = await example(outbox, csv);
    assert.equal(second.code, 0, `the second run must exit 0, got ${second.code}:\n${second.output}`);
    assert.equal((await counts()).i, 3, 'the same CSV again must store no reply');
  });

test('a reply file with CRLF line endings and a byte-order mark is stored exactly, and is still one reply',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // A reply CSV is written by whatever the operator reads replies in, and a spreadsheet saves it
    // with CRLF line endings and a leading UTF-8 byte-order mark. Read naively, the `\r` ends up as
    // the last character of every text — stored, refused by nothing, invisible on most screens — and
    // the BOM becomes part of the first line's network, which `soc inbound` refuses, so the run dies
    // with a stack trace. Both are also inside the line the key is hashed from, so the same reply
    // saved again with LF endings was a second reply. The file is written here byte for byte as
    // that program writes it: a BOM, then one line ending in \r\n.
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    await approvedDraft('a draft whose reply comes from a spreadsheet');
    const outbox = path.join(workDir, 'outbox-crlf');
    const crlf = path.join(workDir, 'replies-crlf.csv');
    fs.writeFileSync(crlf, `\uFEFF${['linkedin', PERSON, POST, TS, '', TEXT].join(',')}\r\n`);

    const r = await example(outbox, crlf);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '', `a file a spreadsheet wrote is not an error:\n${r.stderr}`);

    const stored = (await sql(
      `select network, text, position($1 in text) as cr_at from interactions where direction = 'in'`, ['\r']))[0];
    assert.equal(stored.network, 'linkedin', 'the byte-order mark must not reach the network');
    assert.equal(stored.text, TEXT, 'the text must be stored exactly as written, with no carriage return');
    assert.equal(stored.cr_at, 0, 'no carriage return anywhere in the stored text');

    // Saved again with LF line endings, it is the same reply: the key is taken from the line after
    // both are dropped, so it no longer moves with the program that wrote the file.
    const again = await example(outbox, writeCsv(path.join(workDir, 'replies-crlf-then-lf.csv')));
    assert.equal(again.code, 0, `the second run must exit 0, got ${again.code}:\n${again.output}`);
    assert.deepEqual(await counts(), { l: 1, o: 1, i: 1 },
      'the same reply in a file saved with other line endings must not be a second reply');
  });

test('a paused add-on is handed nothing, so the example writes nothing and exits 0', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  // Exit 3 on the hand-out is the state saying no — paused here, at the daily cap or inside the
  // minimum gap elsewhere — and the example reads it as "not now": the message is printed, the run
  // ends at 0 and NOTHING is written, not even the outbox folder. A non-zero exit here would teach
  // an author to treat the operator's own pause as a crash.
  await reset();
  await socOk(['addon', '--name', NAME, '--enabled', 'false', '--reason', 'paused while the example is checked']);
  const id = await approvedDraft('a draft a paused add-on must not be handed');
  const outbox = path.join(workDir, 'outbox-paused');
  const csv = writeCsv(path.join(workDir, 'replies-paused.csv'));

  const r = await example(outbox, csv);
  assert.equal(r.code, 0, `a refused hand-out is "not now", not an error; got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', 'nothing is reported on stdout');
  assert.match(r.stderr, /not now/, 'the refusal is printed, so the operator sees why nothing happened');
  assert.match(r.stderr, /paused/, 'and it is Scout\'s own reason, passed through');

  assert.equal(fs.existsSync(outbox), false, 'the outbox must not even be created');
  assert.equal(await draftStatus(id), 'approved', 'the draft must stay approved: nothing was taken');
  assert.deepEqual(await counts(), { l: 0, o: 0, i: 0 }, 'no ledger row and no interaction in either direction');
});

test('an outbox that cannot be written is reported failed: the draft goes back to waiting with the reason and the add-on',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The attempt did not go out, so this is `soc failed` and never `soc sent`: the draft returns to
    // the approver with the reason on it and the approval cleared, and nothing is written to the
    // send log. The replies are still brought back in the same run — a failure to act is not a
    // stop, and a reply that arrived is not made unrecorded by it.
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    const id = await approvedDraft('a draft whose outbox cannot be written');
    const blocker = path.join(workDir, 'not-a-directory');
    fs.writeFileSync(blocker, 'a regular file: nothing can exist under it');
    const csv = writeCsv(path.join(workDir, 'replies-failed.csv'));

    const r = await example(path.join(blocker, 'outbox'), csv);
    assert.equal(r.code, 0, `a failed attempt is reported, not raised; got ${r.code}:\n${r.output}`);

    const draft = (await sql(`select status, approved_at, fail_reason, fail_addon from drafts where id = $1`, [id]))[0];
    assert.equal(draft.status, 'waiting', 'the draft must go back to the approver');
    assert.equal(draft.approved_at, null, 'with its approval cleared');
    assert.equal(draft.fail_addon, NAME, 'and the add-on that reported the failure stored beside the reason');
    assert.match(draft.fail_reason, /ENOTDIR/, 'the reason must be the error the write raised');

    assert.deepEqual(await counts(), { l: 0, o: 0, i: 1 },
      'nothing went out — no ledger row, no out-interaction — and the reply was still brought back');
  });

// Three approved drafts and an outbox that holds what the example wrote: the shape every bound test
// below starts from. Returns what each one needs to assert on.
async function boundScenario(label, limits = []) {
  await reset();
  await socOk(['addon', '--name', NAME, '--note', 'the teaching example', ...limits]);
  const ids = [];
  for (const n of ['one', 'two', 'three']) ids.push(await approvedDraft(`${label} ${n}`));
  return { ids, outbox: path.join(workDir, `outbox-${label}`), csv: writeCsv(path.join(workDir, `replies-${label}.csv`), []) };
}

const written = outbox => (fs.existsSync(outbox) ? fs.readdirSync(outbox).sort() : []);
const statuses = ids => Promise.all(ids.map(draftStatus));

test('a daily cap of 2 with three approved drafts: the example takes two, leaves the third approved, and the next run is refused',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The cap is checked once per hand-out call, so Scout hands all three over at sent 0 against a
    // cap of 2. The example does the arithmetic itself: without it, three files are written.
    const { ids, outbox, csv } = await boundScenario('cap-two', ['--daily-cap', '2']);

    const r = await example(outbox, csv);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.deepEqual(written(outbox), [`${ids[0]}.txt`, `${ids[1]}.txt`],
      'exactly the two oldest approvals may be written out');
    assert.deepEqual(await statuses(ids), ['sent', 'sent', 'approved'],
      'two are reported sent and the third stays approved, untouched');
    assert.deepEqual(await counts(), { l: 2, o: 2, i: 0 }, 'two sends reported, none for the one not taken');

    // The cap is now reached: the hand-out itself is refused (exit 3 = "not now"), nothing is written.
    const again = await example(outbox, csv);
    assert.equal(again.code, 0, `a refused hand-out is "not now", not an error; got ${again.code}:\n${again.output}`);
    assert.match(again.stderr, /not now/, 'the refusal is printed');
    assert.deepEqual(written(outbox), [`${ids[0]}.txt`, `${ids[1]}.txt`], 'the second run writes nothing');
    assert.deepEqual(await statuses(ids), ['sent', 'sent', 'approved'], 'and the third is still approved');
  });

test('a daily cap of 3 with one send already attributed to the add-on: the example takes two',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { ids, outbox, csv } = await boundScenario('cap-balance', ['--daily-cap', '3']);
    const earlier = await approvedDraft('cap-balance earlier send');
    await socOk(['sent', String(earlier), '--url', 'file:///tmp/earlier', '--addon', NAME]);
    // The earlier one is sent, so the hand-out is the three above and the balance is all that bounds them.

    const r = await example(outbox, csv);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.deepEqual(written(outbox), [`${ids[0]}.txt`, `${ids[1]}.txt`],
      'a cap of 3 less one send in 24 hours leaves a balance of 2');
    assert.deepEqual(await statuses(ids), ['sent', 'sent', 'approved'], 'the third stays approved');
  });

test('a minimum gap of 60 minutes with nothing sent yet: the example takes one, because a loop cannot honour a gap between its own sends',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const { ids, outbox, csv } = await boundScenario('gap', ['--min-gap-min', '60']);

    const r = await example(outbox, csv);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.deepEqual(written(outbox), [`${ids[0]}.txt`], 'exactly one draft is taken per run when a gap is set');
    assert.deepEqual(await statuses(ids), ['sent', 'approved', 'approved'], 'the other two stay approved for a later run');
  });

test('an add-on with no limits is not bounded: the example takes all three', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const { ids, outbox, csv } = await boundScenario('unbounded');

  const r = await example(outbox, csv);
  assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
  assert.deepEqual(written(outbox), ids.map(id => `${id}.txt`), 'every approved draft is taken');
  assert.deepEqual(await statuses(ids), ['sent', 'sent', 'sent'], 'and reported sent');
});

test('a minimum gap of 0 withholds nothing: the example takes all three', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const { ids, outbox, csv } = await boundScenario('gap-zero', ['--min-gap-min', '0']);

  const r = await example(outbox, csv);
  assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
  assert.deepEqual(await statuses(ids), ['sent', 'sent', 'sent'], 'a gap of 0 is no gap: all three are taken');
});

test('the example stops with a clear message, before reading the queue, when soc contract reports another version', { timeout: 30_000 }, async () => {
  // A stand-in checkout whose `soc` answers only `contract`, with version 2: any other command would
  // exit non-zero, so a run that went on to the hand-out would not print the version message.
  const standIn = path.join(workDir, 'stand-in-other-version');
  fs.mkdirSync(path.join(standIn, 'bin'), { recursive: true });
  fs.writeFileSync(path.join(standIn, 'bin', 'soc.mjs'),
    "if (process.argv[2] !== 'contract') process.exit(9);\nconsole.log(JSON.stringify({ contract_version: 2 }));\n");
  const r = await example(path.join(workDir, 'outbox-version'), path.join(workDir, 'no-such.csv'), NAME, standIn);
  assert.equal(r.code, 1, `got ${r.code}:\n${r.output}`);
  assert.match(r.stderr, /written for add-on contract version 1, but Scout at .* reports 2/);
});

test('the example imports nothing outside node built-ins and uses no network API', () => {
  const src = fs.readFileSync(examplePath, 'utf8');

  // Every import statement's specifier, so the check cannot pass by reading nothing.
  const specifiers = [...src.matchAll(/^\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]/gm)].map(m => m[1]);
  assert.ok(specifiers.length > 0, 'the example should import something, or this check reads no specifier at all');
  for (const s of specifiers) {
    const bare = s.startsWith('node:') ? s.slice('node:'.length) : s;
    assert.ok(builtinModules.includes(bare), `"${s}" is not a node built-in: the example must run on a bare Node`);
    assert.ok(!/^(node:)?(http|https|net|tls|dgram|dns)$/.test(s), `"${s}" can open a network connection`);
  }

  // And no global or module that reaches the network without an import.
  assert.doesNotMatch(src, /\bfetch\s*\(/, 'the example must make no network call');
  assert.doesNotMatch(src, /\bhttp\b/, 'the example must name no http module or scheme');
  assert.doesNotMatch(src, /\bnet\b/, 'the example must name no net module');
});

test('the guide names the example, and that file exists', () => {
  assert.ok(fs.existsSync(guidePath), 'docs/writing-an-add-on.md should exist: it is the add-on authoring guide');
  const guide = fs.readFileSync(guidePath, 'utf8');
  assert.match(guide, /examples\/outbox-addon\.mjs/,
    'docs/writing-an-add-on.md should name the example it walks through');
  assert.ok(fs.existsSync(examplePath), 'examples/outbox-addon.mjs should exist: the guide walks through it');
});

test('a reply row naming a sent draft is threaded to the out-interaction the example minted, and a second run stores nothing more',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    const id = await approvedDraft('a draft whose reply names it');
    const outbox = path.join(workDir, 'outbox-thread');
    const csv = writeCsv(path.join(workDir, 'replies-thread.csv'), [
      ['linkedin', PERSON, POST, TS, String(id), TEXT],
      ['x', PERSON, POST, TS, '', 'a reply that answers none'],
    ]);

    const r = await example(outbox, csv);
    assert.equal(r.code, 0, `the example must exit 0, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '', `nothing is refused:\n${r.stderr}`);

    const out = await sql(`select id from interactions where direction = 'out' and draft_id = $1`, [id]);
    assert.equal(out.length, 1, 'the example\'s own `soc sent` minted one out-interaction for the draft');
    assert.deepEqual(await sql(`select network, in_reply_to from interactions where direction = 'in' order by network`), [
      { network: 'linkedin', in_reply_to: out[0].id },
      { network: 'x', in_reply_to: null },
    ], 'the reply naming the draft is threaded to that out-interaction; the one naming none is not');

    const again = await example(outbox, csv);
    assert.equal(again.code, 0, `the second run must exit 0, got ${again.code}:\n${again.output}`);
    assert.deepEqual(await counts(), { l: 1, o: 1, i: 2 }, 'the same CSV again stores nothing more');
  });

test('a reply row naming a draft that does not exist stops the run non-zero, names the refusal and stores no reply from the file',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the teaching example']);
    await approvedDraft('a draft sent alongside a bad reply batch');
    const outbox = path.join(workDir, 'outbox-refused');
    const csv = writeCsv(path.join(workDir, 'replies-refused.csv'), [
      ['linkedin', PERSON, POST, TS, '', TEXT],
      ['x', PERSON, POST, TS, '999999', 'answers a draft that is not there'],
    ]);

    const r = await example(outbox, csv);
    assert.notEqual(r.code, 0, `a refused reply batch must not end the run at 0:\n${r.output}`);
    assert.match(r.stderr, /no such draft 999999/, 'stderr names the refusal Scout gave');
    assert.match(r.stderr, /replies were refused/, 'and the example says what it means');
    assert.equal((await counts()).i, 0, 'all-or-nothing: not even the valid row of the file is stored');
    assert.equal((await counts()).o, 1, 'the send half is unchanged: the draft was reported sent');
  });
