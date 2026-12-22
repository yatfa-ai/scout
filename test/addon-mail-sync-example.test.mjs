// Pins examples/mail-sync-addon.mjs — the third teaching example, the mailbox half of the email
// channel run as one unattended pass — and the guide section that walks through it.
//
// What it is for. Both halves of the reply pipeline exist: `scout_mail sync --replies-out` writes the
// matched replies as `soc inbound --file` lines, and `soc inbound --file` files them. Nothing composed
// them. The example is that composition, one pass per invocation so an operator's cron is the
// schedule, and an example is the part of a kit that goes false silently, so it is RUN here: against
// a scratch database from schema.sql and a fake IMAP server (mail/tests/fake_imap.py, started as a
// python3 subprocess on loopback), and every assertion is on rows, files, exit codes and the calls
// the example made to `soc`.
//
// Properties pinned:
//
//   * the cycle. A reply to a message the send journal carries (with a ledger naming a draft Scout
//     reported sent) is filed as exactly one inbound interaction, attributed to ADDON_NAME and
//     threaded to the draft's out-interaction; a second pass stores nothing (`inserted: 0`, exit 0).
//   * its `soc` calls are `contract` and `inbound --file`, and nothing else: it never reads drafts,
//     never takes the hand-out and never calls `soc bounced` (reports are never gated by an add-on's
//     stops, so there is no pace or cap logic to owe).
//   * the first pass is the operator's. No cursor file: non-zero, the hand-run that creates it is
//     printed, and NOTHING is spawned — neither `soc` nor the interpreter.
//   * a failing sync is relayed. With SCOUT_IMAP_HOST unset scout_mail exits 3; the example prints
//     its stderr as it was, exits non-zero, never calls `soc inbound`, and stores nothing.
//   * a refused batch. A ledger naming a draft that does not exist makes `soc inbound` exit 3 with
//     nothing written; the example exits 1 with Scout's refusal on stderr and no row stored.
//   * bounces. With MAIL_SUPPRESS the permanent bounce lands in that file and the example prints the
//     `soc bounced --file` hint without calling it.
//   * it stays an example: Node built-ins only, no network API.
//   * the guide names it and docs/add-ons.md points at it.
//
// Runner — built-in node:test (the convention of test/addon-example.test.mjs, whose scratch-database
// harness this file copies; and of test/soc-mail-batch.test.mjs for the honest python3 skip). The
// database tests skip without a live Postgres (set TEST_DATABASE_URL to a TCP URL); the mail half
// skips without python3; the file-reading ones always run.
//
// Run: npm test   (or: node --test test/addon-mail-sync-example.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { builtinModules } from 'node:module';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const examplePath = path.join(repoRoot, 'examples', 'mail-sync-addon.mjs');
const guidePath = path.join(repoRoot, 'docs', 'writing-an-add-on.md');
const contractDocPath = path.join(repoRoot, 'docs', 'add-ons.md');

const workDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-mail-sync-example-'));

const SCRATCH_DB = `scout_mail_sync_example_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres',
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let adminClient = null;
let python = false;     // python3 is on PATH
let imap = null;        // { port, child } of the fake IMAP server

const NAME = 'mail-sync-example';
const PERSON = 'p-mail-sync';
const POST = 'https://linkedin.example/posts/mail-sync';
const SENT_MESSAGE_ID = '<s1@scout.example>';

const crlf = text => text.replace(/\n/g, '\r\n');
const REPLY = crlf(
  'From: Alice <alice@example.net>\nSubject: Re: Hello\nDate: Sun, 13 Dec 2026 12:30:00 +0200\n' +
  `Message-ID: <r1@example.net>\nIn-Reply-To: ${SENT_MESSAGE_ID}\n\nThanks, sounds good.\n`);
const BOUNCE = crlf(
  'From: MAILER-DAEMON@mx.y.example\nTo: scout@example.org\nSubject: Undelivered Mail Returned to Sender\n' +
  'MIME-Version: 1.0\nContent-Type: multipart/report; report-type=delivery-status; boundary="B"\n\n' +
  '--B\nContent-Type: text/plain\n\nCould not deliver.\n\n' +
  '--B\nContent-Type: message/delivery-status\n\nReporting-MTA: dns; mx.y.example\n\n' +
  'Final-Recipient: rfc822; bob@y.example\nAction: failed\nStatus: 5.1.1\n\n' +
  '--B\nContent-Type: text/rfc822-headers\n\nMessage-ID: <orig@scout.example>\nSubject: Hello\n\n--B--\n');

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

function run(script, args, env = {}, command = process.execPath) {
  return new Promise((resolve, reject) => {
    const c = spawn(command, [script, ...args].filter(a => a !== undefined), {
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
  'truncate addons, people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');

// A draft Scout has been told was sent (what `soc mail-sent` does for a real journal), so a reply can
// name it: `soc inbound` refuses a draft that was never reported sent.
async function sentDraft(note) {
  const r = await socOk(['add', '--network', 'linkedin', '--kind', 'comment', '--note', note,
    '--body', note, '--status', 'waiting']);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [id]);
  await socOk(['sent', String(id), '--url', `mid:${SENT_MESSAGE_ID.slice(1, -1)}`]);
  return id;
}

// A fresh folder of the example's files for one scenario. The cursor is the file a person creates
// with the first, hand-run pass: written here as the cursor-file format documents it.
function scenario(label, { cursor = true, ledgerDraft } = {}) {
  const dir = path.join(workDir, label);
  fs.mkdirSync(dir, { recursive: true });
  const files = {
    dir,
    sent: path.join(dir, 'sent.json'),
    cursor: path.join(dir, 'cursor.json'),
    replies: path.join(dir, 'replies.jsonl'),
    suppress: path.join(dir, 'suppress.txt'),
    calls: path.join(dir, 'soc-calls.log'),
    pyCalls: path.join(dir, 'python-calls.log'),
  };
  fs.writeFileSync(files.sent, JSON.stringify([{
    thread: 't1', message_id: SENT_MESSAGE_ID, to: ['alice@example.net'],
    ledger: { network: 'linkedin', person: PERSON, ...(ledgerDraft === undefined ? {} : { draft: String(ledgerDraft) }), url: POST },
  }]));
  if (cursor) fs.writeFileSync(files.cursor, JSON.stringify({ uidvalidity: 7, after_uid: 0 }));
  return files;
}

// A stand-in checkout: the real `soc` behind a wrapper that logs the first argument of every call
// (which is how the tests read "the example's total soc calls"), and the real mail/ package.
function standInCheckout(label, calls) {
  const dir = path.join(workDir, `checkout-${label}`);
  fs.mkdirSync(path.join(dir, 'bin'), { recursive: true });
  fs.symlinkSync(path.join(repoRoot, 'mail'), path.join(dir, 'mail'));
  fs.writeFileSync(path.join(dir, 'bin', 'soc.mjs'), [
    "import { spawnSync } from 'node:child_process';",
    "import fs from 'node:fs';",
    'const args = process.argv.slice(2);',
    `fs.appendFileSync(${JSON.stringify(calls)}, args.join(' ') + '\\n');`,
    `const r = spawnSync(process.execPath, [${JSON.stringify(socPath)}, ...args], { encoding: 'utf8' });`,
    "process.stdout.write(r.stdout ?? '');",
    "process.stderr.write(r.stderr ?? '');",
    'process.exit(r.status ?? 1);',
    '',
  ].join('\n'));
  return dir;
}

const callsOf = file => (fs.existsSync(file) ? fs.readFileSync(file, 'utf8').split('\n').filter(Boolean) : []);

const imapEnv = () => ({
  SCOUT_IMAP_HOST: '127.0.0.1', SCOUT_IMAP_PORT: String(imap.port), SCOUT_IMAP_SECURITY: 'none',
  SCOUT_IMAP_USER: 'scout', SCOUT_IMAP_PASSWORD: 'secret',
});

// The example, the way an operator runs it: its variables in the environment, and nothing else.
function example(files, extra = {}) {
  return run(examplePath, [], {
    SCOUT_DIR: repoRoot, ADDON_NAME: NAME, MAIL_SENT: files.sent, MAIL_CURSOR: files.cursor,
    MAIL_REPLIES: files.replies, ...extra,
  });
}

async function startImap(messages) {
  const portFile = path.join(workDir, 'imap-port');
  const script = path.join(workDir, 'fake-imap.py');
  fs.writeFileSync(script, [
    'import sys, time, json',
    `sys.path.insert(0, ${JSON.stringify(path.join(repoRoot, 'mail'))})`,
    'from tests.fake_imap import FakeImapServer',
    `messages = {int(k): v.encode('utf-8') for k, v in json.loads(${JSON.stringify(JSON.stringify(messages))}).items()}`,
    'with FakeImapServer(messages=messages) as server:',
    `    open(${JSON.stringify(portFile)}, 'w').write(str(server.port))`,
    '    while True:',
    '        time.sleep(1)',
    '',
  ].join('\n'));
  const child = spawn('python3', [script], { stdio: ['ignore', 'ignore', 'pipe'] });
  let err = '';
  child.stderr.on('data', d => { err += d; });
  for (let i = 0; i < 200 && !fs.existsSync(portFile); i++) await new Promise(r => setTimeout(r, 50));
  assert.ok(fs.existsSync(portFile), `the fake IMAP server did not start:\n${err}`);
  return { port: Number(fs.readFileSync(portFile, 'utf8')), child };
}

before(async () => {
  python = spawnSync('python3', ['--version']).status === 0;
  adminUrl = await probeDsn();
  if (adminUrl) {
    adminClient = await connectOnce(adminUrl);
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.query(`create database ${SCRATCH_DB}`);
    const u = new URL(adminUrl);
    u.pathname = `/${SCRATCH_DB}`;
    dbUrl = u.toString();
    const migrated = await soc(['migrate']);
    assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
  }
  if (python && dbUrl) imap = await startImap({ 1: REPLY, 2: BOUNCE });
});

after(async () => {
  if (imap) imap.child.kill();
  fs.rmSync(workDir, { recursive: true, force: true });
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const skipUnlessReady = t => {
  if (!dbUrl) { t.skip('no live local Postgres (set TEST_DATABASE_URL) — mail sync example checks skipped'); return true; }
  if (!python) { t.skip('python3 is not available — mail sync example checks skipped'); return true; }
  return false;
};

test('a reply to a journaled send is filed once, attributed to the add-on and threaded; the second pass stores nothing',
  { timeout: 90_000 }, async t => {
    if (skipUnlessReady(t)) return;
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the mail sync example']);
    const draft = await sentDraft('a draft whose reply arrives by mail');
    const files = scenario('cycle', { ledgerDraft: draft });
    const checkout = standInCheckout('cycle', files.calls);
    const env = { ...imapEnv(), SCOUT_DIR: checkout };

    // Only the reply is wanted here: the mailbox also holds a bounce, which needs MAIL_SUPPRESS to matter.
    const first = await example(files, env);
    assert.equal(first.code, 0, `the first pass must exit 0, got ${first.code}:\n${first.output}`);
    assert.match(first.stdout, /inserted: 1 of 1/, 'the summary says what was filed');

    const out = await sql(`select id from interactions where direction = 'out' and draft_id = $1`, [draft]);
    assert.deepEqual(await sql(`select network, person, direction, kind, text, addon, in_reply_to from interactions where direction = 'in'`),
      [{ network: 'linkedin', person: PERSON, direction: 'in', kind: 'reply', text: 'Thanks, sounds good.', addon: NAME, in_reply_to: out[0].id }],
      'exactly one inbound interaction, attributed to the add-on and threaded to the draft\'s out-interaction');
    assert.match((await sql(`select id from interactions where direction = 'in'`))[0].id, /^mail-[0-9a-f]{16}$/,
      'stored under the id scout_mail derived from the Message-ID');

    // The second pass: the cursor has moved past both messages, the replies file still holds the
    // reply, and `soc inbound` answers inserted: 0 for it. Exit 0 — a replay is success.
    const second = await example(files, env);
    assert.equal(second.code, 0, `the second pass must exit 0, got ${second.code}:\n${second.output}`);
    assert.match(second.stdout, /inserted: 0 of 1/, 'a replay stores nothing and says so');
    assert.equal((await sql(`select count(*)::int n from interactions where direction = 'in'`))[0].n, 1);

    // Its whole conversation with Scout, over both passes: the contract check and the batch.
    assert.deepEqual(callsOf(files.calls).map(c => c.split(' ').slice(0, 2).join(' ')),
      ['contract', 'inbound --file', 'contract', 'inbound --file'],
      'the add-on calls soc contract and soc inbound --file and nothing else');
    assert.ok(callsOf(files.calls).every(c => !c.startsWith('inbound') || c.endsWith(`--addon ${NAME}`)),
      'and names itself on the batch');
  });

test('no cursor file: the add-on stops non-zero, prints the hand-run that creates it and spawns nothing',
  { timeout: 60_000 }, async t => {
    if (skipUnlessReady(t)) return;
    await reset();
    const files = scenario('no-cursor', { cursor: false });
    const checkout = standInCheckout('no-cursor', files.calls);
    // An interpreter that records that it was started: it must not be.
    const stub = path.join(files.dir, 'python-stub.sh');
    fs.writeFileSync(stub, `#!/bin/sh\necho "$@" >> ${JSON.stringify(files.pyCalls)}\nexit 0\n`, { mode: 0o755 });

    const r = await example(files, { ...imapEnv(), SCOUT_DIR: checkout, MAIL_PYTHON: stub });
    assert.equal(r.code, 1, `a missing cursor is a refusal, got ${r.code}:\n${r.output}`);
    assert.match(r.stderr, new RegExp(`no cursor at ${files.cursor.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`));
    assert.match(r.stderr, /scout_mail sync --sent .*sent\.json --cursor-file .*cursor\.json --since YYYY-MM-DD/,
      'the one hand-run that creates the cursor is printed');
    assert.deepEqual(callsOf(files.calls), [], 'soc was not spawned');
    assert.deepEqual(callsOf(files.pyCalls), [], 'the interpreter was not spawned');
    assert.equal(fs.existsSync(files.cursor), false, 'and no cursor was made up');
    assert.equal(fs.existsSync(files.replies), false, 'nor a replies file');
  });

test('scout_mail exiting non-zero (no IMAP host) is relayed: its stderr, a non-zero exit, soc inbound never called, nothing stored',
  { timeout: 60_000 }, async t => {
    if (skipUnlessReady(t)) return;
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the mail sync example']);
    const draft = await sentDraft('a draft whose mailbox is not configured');
    const files = scenario('no-imap', { ledgerDraft: draft });
    const checkout = standInCheckout('no-imap', files.calls);

    const r = await example(files, { SCOUT_DIR: checkout, SCOUT_IMAP_HOST: '' });
    assert.equal(r.code, 3, `scout_mail's exit 3 is relayed, got ${r.code}:\n${r.output}`);
    assert.match(r.stderr, /scout_mail sync refused: SCOUT_IMAP_HOST is not set/, 'scout_mail\'s own message, as it wrote it');
    assert.deepEqual(callsOf(files.calls), ['contract'], 'only the contract check reached soc: soc inbound was never called');
    assert.equal((await sql(`select count(*)::int n from interactions where direction = 'in'`))[0].n, 0, 'nothing stored');
    assert.equal(fs.existsSync(files.replies), false, 'no replies file written');
  });

test('a ledger naming a draft that does not exist: soc inbound refuses the file whole, the add-on exits 1 with Scout\'s message and stores nothing',
  { timeout: 60_000 }, async t => {
    if (skipUnlessReady(t)) return;
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the mail sync example']);
    const files = scenario('refused', { ledgerDraft: 999999 });

    const r = await example(files, imapEnv());
    assert.equal(r.code, 1, `a refused batch must not end the run at 0, got ${r.code}:\n${r.output}`);
    assert.match(r.stderr, /no such draft 999999/, 'stderr names the refusal Scout gave');
    assert.match(r.stderr, /replies were refused/, 'and the example says what it means');
    assert.equal((await sql(`select count(*)::int n from interactions`))[0].n, 0, 'all or nothing: no row stored');
    // The replies file holds the reply, so the next pass (after the operator fixes the journal) retries it.
    assert.equal(fs.readFileSync(files.replies, 'utf8').trim().split('\n').length, 1);
  });

test('MAIL_SUPPRESS: a permanent bounce lands in that file and the add-on prints the soc bounced hint without calling it',
  { timeout: 60_000 }, async t => {
    if (skipUnlessReady(t)) return;
    await reset();
    await socOk(['addon', '--name', NAME, '--note', 'the mail sync example']);
    const draft = await sentDraft('a draft whose recipient bounces');
    const files = scenario('suppress', { ledgerDraft: draft });
    const checkout = standInCheckout('suppress', files.calls);
    fs.writeFileSync(files.suppress, ''); // the file `send --suppress-file` reads: `soc suppressed > file` makes it

    const r = await example(files, { ...imapEnv(), SCOUT_DIR: checkout, MAIL_SUPPRESS: files.suppress });
    assert.equal(r.code, 0, `got ${r.code}:\n${r.output}`);
    assert.equal(fs.readFileSync(files.suppress, 'utf8'), 'bob@y.example\n', 'the bounced address is in the suppress file');
    assert.match(r.stdout, new RegExp(`soc bounced --file ${files.suppress.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`),
      'the console hint is printed');
    assert.ok(callsOf(files.calls).every(c => !c.startsWith('bounced')), 'but soc bounced is never called');
  });

test('the example imports nothing outside node built-ins, uses no network API and no loop or sleep', () => {
  const src = fs.readFileSync(examplePath, 'utf8');
  const specifiers = [...src.matchAll(/^\s*import\s+(?:[^'"]*?\s+from\s+)?['"]([^'"]+)['"]/gm)].map(m => m[1]);
  assert.ok(specifiers.length > 0, 'the example should import something, or this check reads no specifier at all');
  for (const s of specifiers) {
    const bare = s.startsWith('node:') ? s.slice('node:'.length) : s;
    assert.ok(builtinModules.includes(bare), `"${s}" is not a node built-in: the example must run on a bare Node`);
    assert.ok(!/^(node:)?(http|https|net|tls|dgram|dns)$/.test(s), `"${s}" can open a network connection`);
  }
  assert.doesNotMatch(src, /\bfetch\s*\(/, 'the example must make no network call');
  assert.doesNotMatch(src, /\b(setTimeout|setInterval|while\s*\()/, 'one pass per invocation: the operator\'s cron is the schedule');
  assert.doesNotMatch(src, /DATABASE_URL\s*[=:]/, 'the database is soc\'s business, not the add-on\'s');
});

test('the add-on contract stays at version 1 and the example names the commands it uses', () => {
  const src = fs.readFileSync(examplePath, 'utf8');
  assert.match(src, /CONTRACT_VERSION = 1;/, 'written against contract version 1');
  const calls = [...src.matchAll(/\bsoc\(\[\s*'([a-z-]+)'/g)].map(m => m[1]);
  assert.deepEqual([...new Set(calls)].sort(), ['contract', 'inbound'], 'the only soc commands the example calls');
});

test('the guide and the contract reference name the example, and that file exists', () => {
  assert.ok(fs.existsSync(examplePath), 'examples/mail-sync-addon.mjs should exist');
  const guide = fs.readFileSync(guidePath, 'utf8');
  assert.match(guide, /examples\/mail-sync-addon\.mjs/, 'docs/writing-an-add-on.md walks through the example');
  const contract = fs.readFileSync(contractDocPath, 'utf8');
  assert.match(contract, /examples\/mail-sync-addon\.mjs/, 'docs/add-ons.md names it where it names the sync/inbound pair');
});
