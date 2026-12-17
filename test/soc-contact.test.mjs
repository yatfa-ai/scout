// Pins contact points -- `contact_points` in schema.sql, `soc contact` / `soc contacts` in
// bin/soc.mjs, and the contact_points leg of `soc export` / bin/import.mjs.
//
// STORAGE ONLY: nothing reads a contact point to render, approve or send. The assertions are about
// ROWS and EXIT CODES, never stdout prose, except where the prose is the contract (a refusal that
// names both people). Addresses are example.org / example.net only.
//
// Two groups, the convention of test/soc-person-attributes.test.mjs:
//
//   1. no database (dummy DATABASE_URL): every usage refusal fires before the first query.
//   2. a real Postgres (scratch databases built from schema.sql): constraints, upsert, the
//      duplicate-contact guard, and the export/import round trip. `soc export` is `select *` and the
//      import leg lists its columns, so a column left out of the leg is lost with exit 0 unless the
//      round trip compares every column (mutation: drop `status_reason` from the leg and it fails).
//
// Run: npm test   (or: node --test test/soc-contact.test.mjs)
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

const GOOD = ['contact', '--person', 'ann', '--channel', 'email', '--address', 'ann@example.org'];
const without = flagName => {
  const a = [...GOOD];
  const i = a.indexOf('--' + flagName);
  a.splice(i, 2);
  return a;
};

test('help documents contact and contacts, and neither is in the add-on contract', () => {
  const r = socDummy();
  assert.equal(r.status, 0);
  const lines = r.stdout.toString().split('\n').map(l => l.trim());
  const contact = lines.find(l => l.startsWith('contact '));
  const contacts = lines.find(l => l.startsWith('contacts '));
  assert.ok(contact && contacts, 'help should carry both lines');
  for (const f of ['--person', '--channel', '--address', '--label', '--status', '--reason']) assert.ok(contact.includes(f), `contact line names ${f}`);
  for (const f of ['--person', '--channel', '--status', '--address', '--limit']) assert.ok(contacts.includes(f), `contacts line names ${f}`);
  const c = JSON.parse(socDummy('contract').stdout.toString());
  assert.equal(c.contract_version, 1);
  assert.ok(!('contact' in c.commands) && !('contacts' in c.commands));
});

const REFUSALS = [
  ['no --person', without('person'), /--person/],
  ['no --channel', without('channel'), /--channel/],
  ['no --address', without('address'), /--address/],
  ['a trailing --address with no value', ['contact', '--person', 'ann', '--channel', 'email', '--address'], /--address/],
  ['a blank --address', [...without('address'), '--address', '   '], /address/],
  ['an upper-case channel', [...without('channel'), '--channel', 'Email'], /Email/],
  ['a channel starting with a digit', [...without('channel'), '--channel', '1x'], /1x/],
  ['a channel with a space', [...without('channel'), '--channel', 'e mail'], /e mail/],
  ['an unknown --status', [...GOOD, '--status', 'dead'], /dead/],
  ['--reason without --status', [...GOOD, '--reason', 'mailbox full'], /--status/],
  ['a trailing --label with no value', [...GOOD, '--label'], /--label/],
  ['contacts --limit 0', ['contacts', '--limit', '0'], /--limit/],
  ['contacts --limit 1001', ['contacts', '--limit', '1001'], /--limit/],
  ['contacts --limit abc', ['contacts', '--limit', 'abc'], /abc/],
  ['contacts --limit -1', ['contacts', '--limit', '-1'], /-1/],
  ['a trailing contacts --limit', ['contacts', '--limit'], /--limit/],
];
for (const [what, args, token] of REFUSALS) {
  test(`${what} is a usage refusal (exit 2) and never reaches the database`, () => {
    const r = socDummy(...args);
    assert.equal(r.status, 2, `got ${r.status}:\n${r.stdout}${r.stderr}`);
    assert.equal(r.stdout.toString(), '');
    assert.match(r.stderr.toString(), token);
  });
}

test('a good contact call gets past validation (it only fails at the dummy database, exit 1)', () => {
  const r = socDummy(...GOOD, '--label', 'work', '--status', 'bounced', '--reason', 'hard bounce');
  assert.equal(r.status, 1, `validation must pass and the database refuse:\n${r.stderr}`);
});

// --- real Postgres -----------------------------------------------------------

const SCRATCH_DB = `scout_soc_contact_test_${process.pid}`;
const RESTORE_DB = `scout_soc_contact_restore_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;
let dbUrl = null;
let restoreUrl = null;
let adminClient = null;
const exportDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-export-'));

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
const person = async (id, url = dbUrl) => (await sql('select * from people where id = $1', [id], url))[0];

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;
  adminClient = await connectOnce(adminUrl);
  for (const db of [SCRATCH_DB, RESTORE_DB]) {
    await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.query(`create database ${db}`);
  }
  dbUrl = dsnFor(SCRATCH_DB);
  restoreUrl = dsnFor(RESTORE_DB);
  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
  // `phone` and `sms` are not seed channels; a contact point on either needs its `channels` row first (contact_points_channel_fkey).
  await sql(`insert into channels (name, label) values ('phone', 'Phone'), ('sms', 'SMS') on conflict (name) do nothing`);
});

after(async () => {
  fs.rmSync(exportDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    for (const db of [SCRATCH_DB, RESTORE_DB]) await adminClient.query(`drop database if exists ${db} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — row checks skipped';
const T = { timeout: 60_000 };
const mkPerson = id => soc(['person', '--id', id, '--name', id.toUpperCase(), '--network', 'linkedin']);
const contact = (person, channel, address, ...extra) =>
  soc(['contact', '--person', person, '--channel', channel, '--address', address, ...extra]);
const points = async (url = dbUrl) => sql('select * from contact_points order by id', [], url);
const json = r => JSON.parse(r.stdout);

test('migrate creates contact_points, applying the schema twice is harmless, and the CHECKs and the unique index refuse bad rows', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await soc(['migrate'])).code, 0);
  assert.equal((await soc(['migrate'])).code, 0);
  assert.equal((await mkPerson('ann')).code, 0);
  assert.equal((await mkPerson('bob')).code, 0);
  const ins = (person, channel, address, status = 'active') =>
    sql(`insert into contact_points (person, channel, address, status) values ($1,$2,$3,$4)`, [person, channel, address, status]);
  await ins('ann', 'email', 'raw@example.org');
  const row = (await points())[0];
  assert.equal(row.status, 'active', 'status defaults to active');
  assert.ok(row.created_at instanceof Date, 'created_at defaults to now');
  await assert.rejects(ins('ghost', 'email', 'a@example.org'), /foreign key|violates/i, 'an unknown person is refused');
  await assert.rejects(ins('ann', 'Email', 'a@example.org'), /check/i, 'an upper-case channel is refused');
  await assert.rejects(ins('ann', '1x', 'a@example.org'), /check/i, 'a channel starting with a digit is refused');
  await assert.rejects(ins('ann', 'email', '   '), /check/i, 'a blank address is refused');
  await assert.rejects(ins('ann', 'email', 'a@example.org', 'dead'), /check/i, 'an unknown status is refused');
  await assert.rejects(ins('bob', 'email', 'RAW@example.org'), /unique|duplicate/i, 'the same address under another person is refused, whatever its case');
  await ins('bob', 'phone', 'raw@example.org');   // another channel: a different address space
});

test('soc contact inserts, then a re-run refreshes only what is given and answers inserted:false', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const first = await contact('ann', 'email', '  ann@example.org  ', '--label', 'work');
  assert.equal(first.code, 0, first.output);
  assert.equal(json(first).inserted, true);
  let p = (await sql(`select * from contact_points where person = 'ann' and channel = 'email' and lower(address) = 'ann@example.org'`))[0];
  assert.equal(p.address, 'ann@example.org', 'the address is stored trimmed');
  assert.equal(p.label, 'work');
  assert.equal(p.status, 'active');
  assert.equal(p.status_reason, null);

  const bare = await contact('ann', 'email', 'ann@example.org');
  assert.equal(bare.code, 0, bare.output);
  assert.equal(json(bare).inserted, false);
  assert.equal(String(json(bare).id), String(p.id), 'same row');
  p = (await sql('select * from contact_points where id = $1', [p.id]))[0];
  assert.equal(p.label, 'work', 'no flag, no change');

  const bounced = await contact('ann', 'email', 'ann@example.org', '--status', 'bounced', '--reason', 'hard bounce');
  assert.equal(json(bounced).inserted, false);
  p = (await sql('select * from contact_points where id = $1', [p.id]))[0];
  assert.deepEqual([p.label, p.status, p.status_reason], ['work', 'bounced', 'hard bounce']);

  assert.equal((await contact('ann', 'email', 'ann@example.org', '--label', 'home')).code, 0);
  p = (await sql('select * from contact_points where id = $1', [p.id]))[0];
  assert.deepEqual([p.label, p.status, p.status_reason], ['home', 'bounced', 'hard bounce'], 'a label refresh keeps status and reason');
  assert.equal(p.person, 'ann');
});

test('the same address under another person, even differing only in case, exits 3 naming both and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await mkPerson('cy')).code, 0);
  assert.equal((await contact('ann', 'email', 'shared@example.net', '--label', 'orig')).code, 0);
  const before = await points();
  const r = await contact('cy', 'email', 'SHARED@Example.NET', '--label', 'hijack', '--status', 'opted_out', '--reason', 'x');
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /ann/);
  assert.match(r.stderr, /cy/);
  assert.deepEqual(await points(), before, 'nothing changed');
});

test('an unknown person exits 3 and writes nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await points();
  const r = await contact('nobody', 'email', 'nobody@example.org');
  assert.equal(r.code, 3, r.output);
  assert.match(r.stderr, /nobody/);
  assert.deepEqual(await points(), before);
});

test('soc contacts lists as a JSON array with the documented keys, filters, orders and limits', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await contact('ann', 'phone', '+10000000000')).code, 0);
  const all = json(await soc(['contacts']));
  assert.deepEqual(Object.keys(all[0]), ['id', 'person', 'channel', 'address', 'label', 'status', 'status_reason', 'created_at', 'addon']);
  const keys = all.map(r => [r.person, r.channel, r.id]);
  assert.deepEqual(keys, [...keys].sort((a, b) => a[0].localeCompare(b[0], 'en') || a[1].localeCompare(b[1], 'en') || a[2] - b[2]));
  const byAddr = json(await soc(['contacts', '--address', 'ANN@EXAMPLE.ORG']));
  assert.equal(byAddr.length, 1, '--address matches regardless of case');
  assert.equal(byAddr[0].address, 'ann@example.org');
  assert.ok(json(await soc(['contacts', '--person', 'ann'])).every(r => r.person === 'ann'));
  assert.ok(json(await soc(['contacts', '--channel', 'phone'])).every(r => r.channel === 'phone'));
  assert.ok(json(await soc(['contacts', '--status', 'bounced'])).every(r => r.status === 'bounced'));
  assert.equal(json(await soc(['contacts', '--status', 'bounced'])).length, 1);
  assert.equal(json(await soc(['contacts', '--limit', '1'])).length, 1);
  assert.deepEqual(json(await soc(['contacts', '--person', 'nobody'])), []);
});

test('export then import into a fresh database returns every column of every contact point identical', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  assert.equal((await contact('cy', 'email', 'cy@example.org', '--label', 'x', '--status', 'opted_out', '--reason', 'asked to stop')).code, 0);
  assert.equal((await soc(['export'])).code, 0);
  const source = await points();
  assert.ok(source.length >= 4);
  assert.ok(source.some(r => r.status_reason !== null) && source.some(r => r.label !== null), 'fixture: reason and label present');
  assert.equal((await run(socPath, ['migrate'], restoreUrl)).code, 0);
  const restored = await run(importPath, [], restoreUrl);
  assert.equal(restored.code, 0, `import failed:\n${restored.output}`);
  assert.deepEqual(await points(restoreUrl), source, 'every column of every contact point must come back as it was');
  const again = await run(importPath, [], restoreUrl);
  assert.equal(again.code, 0, again.output);
  assert.deepEqual(await points(restoreUrl), source);
  // the sequence moved past the restored ids: the next contact does not collide
  const next = await run(socPath, ['contact', '--person', 'ann', '--channel', 'email', '--address', 'next@example.org'], restoreUrl);
  assert.equal(next.code, 0, next.output);
});

const importDir = async (records, url = restoreUrl, people = null) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-import-'));
  try {
    if (people) fs.writeFileSync(path.join(dir, 'people.jsonl'), people.map(r => JSON.stringify(r)).join('\n') + '\n');
    fs.writeFileSync(path.join(dir, 'contact_points.jsonl'), records.map(r => JSON.stringify(r)).join('\n') + '\n');
    return await run(importPath, ['--dir', dir], url);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }
};

test('an id-less operator record imports (status defaults to active), and a re-run inserts nothing', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const rec = { person: 'ann', channel: 'email', address: 'op1@example.org' };
  const r = await importDir([rec, { ...rec, address: 'op2@example.net', label: 'l', status: 'bounced', status_reason: 'why' }]);
  assert.equal(r.code, 0, r.output);
  const rows = await sql(`select * from contact_points where address like 'op%' order by address`, [], restoreUrl);
  assert.deepEqual(rows.map(x => [x.address, x.label, x.status, x.status_reason]), [
    ['op1@example.org', null, 'active', null], ['op2@example.net', 'l', 'bounced', 'why']]);
  const count = async () => (await sql('select count(*)::int n from contact_points', [], restoreUrl))[0].n;
  const n = await count();
  const again = await importDir([rec]);
  assert.equal(again.code, 0, again.output);
  assert.equal(await count(), n, 'a re-run inserts nothing');
  assert.match(again.stdout, /skipped 1 contact point/);
});

test('a record naming an unknown person rolls the whole import back, naming the line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = (await sql('select count(*)::int n from contact_points', [], restoreUrl))[0].n;
  const r = await importDir([
    { person: 'ann', channel: 'email', address: 'fine@example.org' },
    { person: 'ghost', channel: 'email', address: 'ghost@example.org' },
  ]);
  assert.equal(r.code, 1, r.output);
  assert.match(r.stderr, /contact_points\.jsonl line 2/);
  assert.match(r.stderr, /ghost/);
  assert.equal((await sql('select count(*)::int n from contact_points', [], restoreUrl))[0].n, before, 'the earlier good record is rolled back too');
});

test('an address already owned by another person rolls the whole import back naming both', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await points(restoreUrl);
  const r = await importDir([
    { person: 'cy', channel: 'email', address: 'before@example.org' },
    { person: 'cy', channel: 'email', address: 'OP1@example.org' },
  ]);
  assert.equal(r.code, 1, r.output);
  assert.match(r.stderr, /line 2/);
  assert.match(r.stderr, /ann/);
  assert.match(r.stderr, /cy/);
  assert.deepEqual(await points(restoreUrl), before);
});

test('bad operator records (a bad status, a blank address) roll back naming the line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const bad = await importDir([{ person: 'ann', channel: 'email', address: 'a@example.org', status: 'dead' }]);
  assert.equal(bad.code, 1, bad.output);
  assert.match(bad.stderr, /line 1/);
  const blank = await importDir([{ person: 'ann', channel: 'email', address: '  ' }]);
  assert.equal(blank.code, 1, blank.output);
  assert.match(blank.stderr, /address/);
});

// --- the channel is a row of `channels` (contact_points_channel_fkey) ---------

test('soc contact refuses a channel the channels table lacks (exit 2, naming its rows, nothing written); a channel inserted as a row is accepted', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await points();
  const typo = await contact('ann', 'emial', 'typo@example.org');
  assert.equal(typo.code, 2, typo.output);
  assert.equal(typo.stdout, '');
  assert.match(typo.stderr, /--channel "emial": expected .*\bemail\b.*\blinkedin\b/, 'the refusal names the table rows');
  assert.deepEqual(await points(), before, 'nothing was written');
  assert.deepEqual(await sql(`select 1 from channels where name = 'emial'`), [], 'a typo did not mint a channel');

  await sql(`insert into channels (name, label) values ('signal', 'Signal') on conflict (name) do nothing`);
  const ok = await contact('ann', 'signal', '+10000000099');
  assert.equal(ok.code, 0, ok.output);
  assert.equal(json(ok).inserted, true);
  assert.equal((await sql(`select count(*)::int n from contact_points where channel = 'signal'`))[0].n, 1);
});

test('a dump row carrying an id restores a channel its channels.jsonl lacks (an old backup holding phone); an id-less record naming an unknown channel is refused naming its line', T, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-contact-oldbackup-'));
  try {
    const write = (name, rows) => fs.writeFileSync(path.join(dir, `${name}.jsonl`), rows.map(r => JSON.stringify(r)).join('\n') + '\n');
    // channels.jsonl: only the seeds, as a backup written before the foreign key would carry them.
    write('channels', [{ name: 'email', label: 'Email', created_at: '2026-01-01T00:00:00Z' }]);
    write('contact_points', [{ id: 9001, person: 'ann', channel: 'fax', address: '+1-fax', label: null, status: 'active',
      status_reason: null, created_at: '2026-01-02T00:00:00Z', addon: null }]);
    const restored = await run(importPath, ['--dir', dir], restoreUrl);
    assert.equal(restored.code, 0, `an old backup must restore whole:\n${restored.output}`);
    assert.deepEqual(await sql(`select channel, address from contact_points where id = 9001`, [], restoreUrl), [{ channel: 'fax', address: '+1-fax' }]);
    assert.deepEqual(await sql(`select name, label from channels where name = 'fax'`, [], restoreUrl), [{ name: 'fax', label: 'fax' }],
      'the channel was registered, label = name');
    const again = await run(importPath, ['--dir', dir], restoreUrl);
    assert.equal(again.code, 0, `a re-run stays harmless:\n${again.output}`);
  } finally {
    fs.rmSync(dir, { recursive: true, force: true });
  }

  const before = await points(restoreUrl);
  const bad = await importDir([
    { person: 'ann', channel: 'email', address: 'fine-too@example.org' },
    { person: 'ann', channel: 'telepathy', address: 'mind' },
  ]);
  assert.equal(bad.code, 1, bad.output);
  assert.match(bad.stderr, /contact_points\.jsonl line 2/);
  assert.match(bad.stderr, /channel "telepathy": expected .*\bemail\b/);
  assert.deepEqual(await points(restoreUrl), before, 'the whole import rolled back');
  assert.deepEqual(await sql(`select 1 from channels where name = 'telepathy'`, [], restoreUrl), []);
});
