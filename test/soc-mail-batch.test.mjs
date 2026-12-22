// Pins `soc mail-batch --from <address> --subject <subject>` (bin/soc.mjs, scout-453): the READ-ONLY
// builder that prints the batch `scout_mail send -` reads, from the approved `email` drafts the
// hand-out (`soc approved`) serves. Scout sends nothing here; the send stays in scout_mail.
//
// What it is for. Before it, the operator assembled the batch JSON by hand outside the repository
// and the items carried no `ledger`, so `scout_mail sync --replies-out` could not attach a reply to
// a person and replies were matched by hand. Every item now carries {network, person, draft}.
//
// Properties pinned, on ROWS, EXIT CODES and STREAMS (a refusal goes on stderr and never enters
// stdout):
//   * the item shape, key for key: id / thread / ledger.draft are STRINGS, `approved` is literal
//     JSON true, ledger is {network, person, draft}, spec is {from, to: [address], subject,
//     body_text}; --from and --subject and the body pass through verbatim (no placeholder rendered).
//   * the selection is the hand-out's: a campaign-less draft and a draft of an active campaign are
//     in; a draft of a paused campaign or of a campaign whose send window is shut is NOT; a draft of
//     another network (linkedin) is never in.
//   * a campaign's cap counts its sends of EVERY network, exactly as `soc approved` counts them: the
//     filter on network is applied after the windowed trim, so a linkedin draft older than the email
//     one consumes the one slot of a cap-1 campaign.
//   * the refusals, each its own reason on stderr naming the draft id, none in the batch: no
//     target_person; kind post; kind thread; zero active email contact points (a bounced one does
//     not count); several active email contact points. connect and dm are message-shaped and pass.
//   * exit codes: 0 when every handed-out email draft became an item (stderr empty), 3 when any was
//     refused while stdout still carries the complete items, 2 for a missing or blank --from or
//     --subject (nothing on stdout).
//   * read-only: nothing in drafts, ledger or interactions changes.
//   * the dry-run pipe: `soc mail-batch ... | python3 -m scout_mail send -` reports every item
//     dry_run and none refused (skipped when python3 is absent).
//
// Not pinned here: the hand-out itself (test/soc-campaign-lifecycle.test.mjs,
// test/soc-campaign-limits.test.mjs, test/soc-campaign-send-window.test.mjs) and the add-on
// contract (`soc contract` is unchanged: test/soc-contract.test.mjs).
//
// Runner — built-in node:test. A real Postgres is needed for every example; this suite creates its
// own scratch database from schema.sql and drops it again. DSN search order: TEST_DATABASE_URL, then
// the usual local ones; with no live Postgres every example is skipped with ONE reason (dbNeeded).
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const mailDir = path.join(repoRoot, 'mail');

const SCRATCH_DB = `scout_soc_mail_batch_test_${process.pid}`;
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — mail-batch checks skipped';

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

// An approved draft, filed by the console and moved with SQL (approving is the web surface's job).
async function approved({ network = 'email', kind = 'dm', body = 'Hello there', person = null, campaignId = null, approvedAgo = 0 } = {}) {
  const args = ['add', '--network', network, '--kind', kind, '--body', body, '--note', 'n', '--status', 'waiting'];
  if (person !== null) args.push('--person', person);
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const id = Number(JSON.parse((await socOk(args)).stdout).id);
  await sql(`update drafts set status = 'approved', approved_at = now() - make_interval(mins => $2) where id = $1`,
    [id, approvedAgo]);
  return id;
}

const batch = args => soc(['mail-batch', '--from', 'ops@example.test', '--subject', 'Hi', ...args]);

test('every item carries id/thread/ledger.draft as strings, a literal approved true, a complete spec and the one resolved address', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1', ['p1@example.test']);
  await person('p2', ['p2@example.test']);
  const cid = await campaign('Mail');
  const a = await approved({ person: 'p1', body: 'Body one {{not_a_placeholder}}\nsecond line', approvedAgo: 10 });
  const b = await approved({ person: 'p2', campaignId: cid, kind: 'connect', body: 'Body two', approvedAgo: 5 });
  const r = await soc(['mail-batch', '--from', 'Ops <ops@example.test>', '--subject', 'A subject, as given']);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stderr, '');
  assert.deepEqual(JSON.parse(r.stdout), [
    { id: String(a), approved: true, thread: String(a),
      ledger: { network: 'email', person: 'p1', draft: String(a) },
      spec: { from: 'Ops <ops@example.test>', to: ['p1@example.test'], subject: 'A subject, as given', body_text: 'Body one {{not_a_placeholder}}\nsecond line' } },
    { id: String(b), approved: true, thread: String(b),
      ledger: { network: 'email', person: 'p2', draft: String(b) },
      spec: { from: 'Ops <ops@example.test>', to: ['p2@example.test'], subject: 'A subject, as given', body_text: 'Body two' } },
  ]);
});

test('building the batch writes nothing: drafts, ledger and interactions are unchanged', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1');
  await approved({ person: 'p1' });
  const snap = async () => JSON.stringify([
    await sql('select * from drafts order by id'), await sql('select * from ledger'), await sql('select * from interactions')]);
  const before = await snap();
  await batch([]);
  assert.equal(await snap(), before);
});

test('a draft of another network is never in the batch', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1');
  await approved({ network: 'linkedin', kind: 'comment', person: 'p1' });
  const r = await batch([]);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stderr, '');
  assert.deepEqual(JSON.parse(r.stdout), []);
});

test('each refusal names the draft id and its own reason on stderr, stays out of stdout and makes the exit 3 while complete items are still printed', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ok', ['ok@example.test']);
  await person('none', []);
  await person('many', ['m1@example.test', 'm2@example.test']);
  await person('bounced-only', ['gone@example.test']);
  await sql(`update contact_points set status = 'bounced' where lower(address) = 'gone@example.test'`);
  await person('pp', ['pp@example.test']);
  const good = await approved({ person: 'ok', approvedAgo: 60 });
  const noPerson = await approved({ approvedAgo: 50 });
  const post = await approved({ person: 'pp', kind: 'post', approvedAgo: 40 });
  const thread = await approved({ person: 'pp', kind: 'thread', approvedAgo: 39 });
  const zero = await approved({ person: 'none', approvedAgo: 30 });
  const several = await approved({ person: 'many', approvedAgo: 20 });
  const bounced = await approved({ person: 'bounced-only', approvedAgo: 10 });
  const dm = await approved({ person: 'pp', kind: 'dm', approvedAgo: 5 });

  const r = await batch([]);
  assert.equal(r.code, 3, r.output);
  assert.deepEqual(JSON.parse(r.stdout).map(i => Number(i.id)), [good, dm], 'only complete items, in hand-out order');
  const lines = r.stderr.trim().split('\n');
  assert.equal(lines.length, 6, `one stderr line per refusal:\n${r.stderr}`);
  const reasonOf = id => lines.find(l => l.startsWith(`refused draft ${id}:`));
  assert.match(reasonOf(noPerson), /no target_person/);
  assert.match(reasonOf(post), /kind "post"/);
  assert.match(reasonOf(thread), /kind "thread"/);
  assert.match(reasonOf(zero), /no active email contact point/);
  assert.match(reasonOf(several), /2 active email contact points/);
  assert.match(reasonOf(bounced), /no active email contact point/);
});

test('exit 2 and nothing on stdout when --from or --subject is missing or blank', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  for (const args of [
    ['mail-batch', '--subject', 's'],
    ['mail-batch', '--from', 'a@b.c'],
    ['mail-batch', '--from', 'a@b.c', '--subject'],
    ['mail-batch', '--from', '', '--subject', 's'],
    ['mail-batch', '--from', 'a@b.c', '--subject', '  '],
  ]) {
    const r = await soc(args);
    assert.equal(r.code, 2, `${args.join(' ')}:\n${r.output}`);
    assert.equal(r.stdout, '');
    assert.match(r.stderr, /required:/);
  }
});

test('an approved email draft of a paused campaign or of a campaign whose send window is shut is withheld exactly as soc approved withholds it', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1');
  await person('p2');
  await person('p3');
  await person('p4');
  const active = await campaign('Active');
  const paused = await campaign('Paused', 'paused');
  const shut = await campaign('Shut');
  const open = await campaign('Open');
  // Shut: a one-hour window in the campaign's own zone that is not the current hour; open: all day.
  const [{ h }] = await sql(`select extract(hour from now() at time zone 'UTC')::int as h`);
  const from = h < 12 ? 20 : 2;
  await sql(`update campaigns set send_tz = 'UTC', send_from_hour = $2, send_until_hour = $3 where id = $1`, [shut, from, from + 1]);
  await sql(`update campaigns set send_tz = 'UTC', send_from_hour = 0, send_until_hour = 24 where id = $1`, [open]);
  const dActive = await approved({ person: 'p1', campaignId: active, approvedAgo: 4 });
  await approved({ person: 'p2', campaignId: paused, approvedAgo: 3 });
  await approved({ person: 'p3', campaignId: shut, approvedAgo: 2 });
  const dOpen = await approved({ person: 'p4', campaignId: open, approvedAgo: 1 });

  const r = await batch([]);
  assert.equal(r.code, 0, r.output);
  assert.equal(r.stderr, '');
  const handed = JSON.parse((await socOk(['approved'])).stdout).map(x => Number(x.id));
  assert.deepEqual(handed, [dActive, dOpen]);
  assert.deepEqual(JSON.parse(r.stdout).map(i => Number(i.id)), [dActive, dOpen]);
});

test("a campaign's cap counts its drafts of every network: an older linkedin draft consumes the one slot of a cap-1 campaign", { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('p1');
  const cid = await campaign('Capped');
  await sql(`update campaigns set daily_cap = 1 where id = $1`, [cid]);
  await approved({ network: 'linkedin', kind: 'comment', campaignId: cid, approvedAgo: 10 });
  await approved({ person: 'p1', campaignId: cid, approvedAgo: 5 });
  assert.equal(JSON.parse((await socOk(['approved'])).stdout).length, 1, 'soc approved hands out only the older draft');
  const r = await batch([]);
  assert.equal(r.code, 0, r.output);
  assert.deepEqual(JSON.parse(r.stdout), [], 'the batch is the email subset of the hand-out, so it is empty');
});

test('the dry-run pipe into scout_mail send reports every item dry_run and none refused', { timeout: 120_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const py = spawnSync('python3', ['--version']);
  if (py.status !== 0) return t.skip('python3 is not installed — dry-run pipe skipped');
  await reset();
  await person('p1');
  await person('p2');
  await approved({ person: 'p1', approvedAgo: 2 });
  await approved({ person: 'p2', approvedAgo: 1 });
  const r = await batch([]);
  assert.equal(r.code, 0, r.output);
  const sent = spawnSync('python3', ['-m', 'scout_mail', 'send', '-'], {
    input: r.stdout, encoding: 'utf8',
    env: { ...process.env, PYTHONPATH: mailDir, SCOUT_SMTP_HOST: '', SCOUT_SMTP_USER: '', SCOUT_SMTP_PASSWORD: '' },
  });
  assert.equal(sent.status, 0, `${sent.stdout}\n${sent.stderr}`);
  const results = JSON.parse(sent.stdout);
  assert.equal(results.length, 2);
  assert.deepEqual(results.map(x => x.status), ['dry_run', 'dry_run']);
});
