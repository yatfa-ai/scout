// Pins `soc outbound` (bin/soc.mjs#commands.outbound): the console door that files a message the
// operator wrote and sent THEMSELVES -- an `out` interaction with no draft, which `soc sent` never
// writes (it always carries a draft_id).
//
//   - inserts one row (direction out, draft_id NULL, addon NULL, default kind dm, a campaign when
//     named) and answers {id, inserted}; the same report twice is one row (inserted:false); --id is the
//     caller's key; a `T` stamp and a space stamp are one row
//   - the person by --address (case-insensitive, through contact_points), same row as --person
//   - exit 3, nothing written: unknown person, unknown address, unknown campaign
//   - exit 2, nothing written: both or neither of --person/--address, a bad channel, a bad or
//     approximate --ts, a bad kind, a missing --text
//   - no lead stage change, no draft, no ledger row
//   - the readers: `soc funnel` moves the lead to waiting_on_them, `soc leads --untouched` drops it, and
//     `soc needs-reply` drops a person who was answered by hand
//
// Runner: node:test with a scratch database; skipped honestly with no live Postgres.
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn, spawnSync } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_outbound_test_${process.pid}`;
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

function soc(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // env wins over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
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


const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) -- outbound checks skipped';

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
const counts = async () => (await sql(
  `select (select count(*)::int from interactions) as interactions, (select count(*)::int from drafts) as drafts,
          (select count(*)::int from ledger) as ledger`))[0];

async function refused(args, code) {
  const before = await counts();
  const r = await soc(args);
  assert.equal(r.code, code, `soc ${args.join(' ')} must exit ${code}, got ${r.code}:\n${r.output}`);
  assert.equal(r.stdout, '', `a refusal prints nothing on stdout, got:\n${r.stdout}`);
  assert.equal(r.stderr.trim().split('\n').length, 1, `a refusal is one line on stderr, got:\n${r.stderr}`);
  assert.deepEqual(await counts(), before, 'a refusal writes nothing');
}

const OUT = ['outbound', '--network', 'linkedin', '--text', 'hand written hello'];

test('outbound writes one out interaction with no draft, default kind dm and no campaign or add-on, and prints {id, inserted}', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const r = JSON.parse((await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:30', '--url', 'https://x/1', '--note', 'n1'])).stdout);
  assert.equal(r.inserted, true);
  assert.match(r.id, /^li-out-202612010930-[0-9a-f]{12}$/);
  const rows = await interactions();
  assert.equal(rows.length, 1);
  const row = rows[0];
  assert.equal(row.id, r.id);
  assert.deepEqual(
    [row.direction, row.kind, row.person, row.network, row.ts, row.post_url, row.text, row.note, row.draft_id, row.addon, row.campaign_id, row.in_reply_to],
    ['out', 'dm', 'ann', 'linkedin', '2026-12-01 09:30', 'https://x/1', 'hand written hello', 'n1', null, null, null, null]);
  assert.deepEqual(await counts(), { interactions: 1, drafts: 0, ledger: 0 });
});

test('outbound: the same report twice is one row (inserted:false); --id is the caller key; a T stamp is the same minute as a space stamp', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const a = JSON.parse((await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:30'])).stdout);
  const b = JSON.parse((await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:30'])).stdout);
  const c = JSON.parse((await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01T09:30'])).stdout);
  assert.equal(a.inserted, true);
  assert.deepEqual([b.inserted, c.inserted], [false, false]);
  assert.equal(a.id, b.id);
  assert.equal(a.id, c.id);
  assert.equal((await interactions()).length, 1);
  const k1 = JSON.parse((await socOk([...OUT, '--person', 'ann', '--id', 'my-key'])).stdout);
  const k2 = JSON.parse((await socOk([...OUT, '--person', 'ann', '--id', 'my-key', '--text', 'different text'])).stdout);
  assert.deepEqual([k1.id, k1.inserted, k2.id, k2.inserted], ['my-key', true, 'my-key', false]);
  assert.equal((await interactions()).length, 2);
});

test('outbound --address resolves the person through contact_points, case-insensitively, and is the same row as --person', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await sql(`insert into contact_points (person, channel, address, status) values ('ann', 'email', 'Ann@Example.com', 'bounced')`);
  const args = ['outbound', '--network', 'email', '--text', 'by mail', '--kind', 'reply', '--ts', '2026-12-02 10:00'];
  const a = JSON.parse((await socOk([...args, '--address', 'ann@example.COM'])).stdout);
  const b = JSON.parse((await socOk([...args, '--person', 'ann'])).stdout);
  assert.equal(a.inserted, true);
  assert.deepEqual([b.id, b.inserted], [a.id, false], 'a bounced contact point still resolves; the --person form is the same row');
  const rows = await interactions();
  assert.deepEqual([rows.length, rows[0].person, rows[0].network, rows[0].kind], [1, 'ann', 'email', 'reply']);
});

test('outbound --campaign names a campaign by id or by name; it is stored on the row', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  const cid = (await sql(`insert into campaigns (name, purpose, status) values ('Spring', 'p', 'active') returning id`))[0].id;
  await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:30', '--campaign', 'Spring']);
  await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:31', '--campaign', String(cid)]);
  const rows = await interactions();
  assert.equal(rows.length, 2);
  assert.deepEqual(rows.map(r => String(r.campaign_id)), [String(cid), String(cid)]);
});

test('outbound: an unknown person, address or campaign is exit 3 and writes nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await refused([...OUT, '--person', 'nobody'], 3);
  await refused([...OUT, '--address', 'nobody@example.com'], 3);
  await refused([...OUT, '--person', 'ann', '--campaign', 'No Such Campaign'], 3);
});

test('outbound: both or neither of --person/--address, a bad channel, a bad --ts, a bad --kind and a missing --text are exit 2 and write nothing', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await sql(`insert into contact_points (person, channel, address) values ('ann', 'email', 'ann@example.com')`);
  await refused([...OUT, '--person', 'ann', '--address', 'ann@example.com'], 2);
  await refused([...OUT], 2);
  await refused(['outbound', '--network', 'emial', '--person', 'ann', '--text', 'x'], 2);
  await refused([...OUT, '--person', 'ann', '--kind', 'tweet'], 2);
  for (const ts of ['~2026-12', '2026-12-01', '2026-12-01 09:30:15', '2026-13-01 09:30', '2026-02-30 09:30', '2026-12-01 24:00', '2026-12-01 09:60', 'yesterday', '']) {
    await refused([...OUT, '--person', 'ann', '--ts', ts], 2);
  }
  await refused(['outbound', '--network', 'linkedin', '--person', 'ann'], 2);
  await refused([...OUT, '--person', 'ann', '--ts'], 2);
});

test('outbound writes no lead stage change', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected');
  const before = await sql(`select id, stage, stage_at from leads`);
  await socOk([...OUT, '--person', 'ann', '--ts', '2026-11-02 09:30']);
  assert.deepEqual(await sql(`select id, stage, stage_at from leads`), before);
});

test('outbound moves the funnel blocker to waiting_on_them and takes a lead out of leads --untouched', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await lead('ann', 'connected');
  const blockerOf = async () => JSON.parse((await socOk(['funnel'])).stdout).people.find(p => p.person === 'ann');
  assert.equal((await blockerOf()).blocker, 'no_text');
  const untouched = async () => JSON.parse((await socOk(['leads', '--untouched'])).stdout).map(l => l.person);
  assert.deepEqual(await untouched(), ['ann']);
  await socOk([...OUT, '--person', 'ann', '--ts', '2026-11-02 09:30']);
  const row = await blockerOf();
  assert.equal(row.blocker, 'waiting_on_them');
  assert.equal(row.hand_sent_since_stage, 1);
  assert.deepEqual(await untouched(), []);
});

test('outbound: a person answered by hand drops out of needs-reply, and a reply after it lists them again', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await reset();
  await person('ann');
  await person('bob');
  for (const who of ['ann', 'bob']) {
    await socOk(['inbound', '--network', 'linkedin', '--person', who, '--text', 'question?', '--ts', '2026-12-01 09:00']);
  }
  const listed = async () => JSON.parse((await socOk(['needs-reply'])).stdout).map(r => r.id).sort();
  assert.deepEqual(await listed(), ['ann', 'bob']);
  await socOk([...OUT, '--person', 'ann', '--ts', '2026-12-01 09:30']);
  assert.deepEqual(await listed(), ['bob']);
  await socOk(['inbound', '--network', 'linkedin', '--person', 'ann', '--text', 'thanks, one more', '--ts', '2026-12-01 10:00']);
  assert.deepEqual(await listed(), ['ann', 'bob']);
});

test('outbound is a console command: it is not in the add-on contract and help documents it', () => {
  const help = spawnSync(process.execPath, [socPath, 'help'], { env: { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' } });
  const line = help.stdout.toString().split('\n').map(l => l.trim()).find(l => l.startsWith('outbound '));
  assert.ok(line, 'help carries an outbound line');
  for (const f of ['--network', '--person', '--address', '--text', '--kind', '--ts', '--url', '--note', '--campaign', '--id']) {
    assert.ok(line.includes(f), `outbound help names ${f}`);
  }
  assert.match(line, /not part of the add-on contract/);
  const contract = JSON.parse(spawnSync(process.execPath, [socPath, 'contract'], { env: { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1:1/dummy' } }).stdout.toString());
  assert.equal(contract.contract_version, 1);
  assert.ok(!('outbound' in contract.commands));
});
