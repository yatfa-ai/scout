// Pins the `channels` table (schema.sql) — the vocabulary the `network` column of people, drafts,
// interactions and templates takes — and both backup halves it needs.
//
// What it is for. The vocabulary used to be a CHECK over three literals copied into four CREATE
// TABLE statements, so adding a channel was a schema edit — the one change schema.sql makes hard
// to do twice. The table turns the vocabulary into rows: the four seed rows carry the CHECK's
// networks, so a migrated database reads exactly as before, and an operator adds a channel with
// one INSERT and no migrate. Nothing sends anything on any channel: the table is vocabulary
// storage, and the clients read it — `soc template` and bin/import.mjs, both through
// lib/channels.mjs#channelNames. questions.network / ledger.network carry no constraint here at
// all — they are older free-text
// columns, and this slice widens only the four enforced ones.
//
// Six properties are pinned here, on rows and constraint catalogs, never on stdout prose:
//
//   * the seed. Exactly four rows, labels included (`soc export` is `select *`, so an absent label
//     would ride out as NULL). The seed is `on conflict (name) do nothing`, so the second migrate
//     is a no-op — pinned by running it and comparing rows.
//   * the swap. The four CHECKs the CREATE TABLE text still writes are dropped and named foreign
//     keys (`<table>_network_fkey`) take their place: exactly four FKs target channels across the
//     whole database and no `*_network_check` survives on the four tables. pg_constraint is the
//     evidence, the same catalog test/soc-failed-report.test.mjs reads for drafts.fail_addon.
//   * the upgrade path. A database the OLD schema built (inline CHECKs, no channels table) and a
//     fresh one must end with IDENTICAL constraint sets — that is what makes the swap safe to run
//     on a production database. The old file is simulated by cutting this diff's block out of
//     schema.sql, building a database from it (with a person row inside, so the FK add validates
//     against real data), then applying the file as it ships.
//   * the vocabulary works. A channel that exists only as a row (`mastodon`) is accepted on all
//     four tables; the seed vocabulary is accepted too — the positive control, so a refusal can
//     only ever be about the name; a name no row holds (`myspace`) is refused with a foreign-key
//     error naming that table's constraint, not the CHECK error the old shape would have raised.
//   * the name CHECK. A channel row is still a lowercase token (`^[a-z][a-z0-9_-]*$`, the same
//     shape `contact_points.channel` takes): an uppercase or blank name is refused, so a label's
//     capitalisation or a slip cannot mint an alias the four columns could take.
//   * the restore half. `soc export` is `select *`, so channels.jsonl rides out for free;
//     bin/import.mjs restores an explicit column list per table, so the channels leg is the half
//     that has to exist — the project's recurring defect (scout-20/34 ledger, scout-57/62 drafts,
//     scout-14/61 leads, the addons registry). The round trip is asserted here with two extra
//     facts that make it bite: the data tables are truncated but `channels` is NOT (a truncate of
//     the data must never wipe the vocabulary — the seed has to survive it), and the custom
//     channel is deleted outright first, so only the restore leg can bring it back — ahead of the
//     people leg whose rows name it, or the person on it would roll the whole import back.
//
// Runner — built-in node:test, no extra dependency (the convention of
// test/soc-failed-report.test.mjs). A real Postgres is needed: every claim is about rows. This
// suite creates its own scratch database from schema.sql and drops it again (plus a second pair
// for the fresh-vs-upgraded comparison, dropped by the test that built them). DSN search order:
// TEST_DATABASE_URL, then the usual local ones; with no live Postgres these tests are skipped
// honestly.
//
// Run: npm test   (or: node --test test/)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const importPath = path.join(repoRoot, 'bin', 'import.mjs');
const schemaPath = path.join(repoRoot, 'schema.sql');

// The export directory is temporary: the round-trip test never touches ./data.
const seedDir = fs.mkdtempSync(path.join(os.tmpdir(), 'scout-channels-'));

const SCRATCH_DB = `scout_channels_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the scratch databases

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

// Run a CLI (soc/import) against the scratch database. stdout and stderr are kept apart: which
// stream a message goes to is part of the contract (a refusal is on stderr, a report on stdout).
function runCli(script, args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [script, ...args], {
      env: { ...process.env, DATABASE_URL: dbUrl ?? 'postgres://dummy@127.0.0.1/dummy', SCOUT_DATA_DIR: seedDir },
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

const soc = args => runCli(socPath, args);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

// Apply schema text to a database by name, the way `soc migrate` does (one multi-statement query,
// no parameters). Used by the fresh-vs-upgraded comparison, whose databases are not `dbUrl`.
async function applyTo(dbName, text) {
  const u = new URL(adminUrl);
  u.pathname = `/${dbName}`;
  const c = new pg.Client({ connectionString: u.toString() });
  try {
    await c.connect();
    await c.query(text);
  } finally {
    await c.end();
  }
}

const dropDb = name => adminClient.query(`drop database if exists ${name} with (force)`);

before(async () => {
  adminUrl = await probeDsn();
  if (!adminUrl) return;

  adminClient = await connectOnce(adminUrl);
  await dropDb(SCRATCH_DB);
  await adminClient.query(`create database ${SCRATCH_DB}`);
  const u = new URL(adminUrl);
  u.pathname = `/${SCRATCH_DB}`;
  dbUrl = u.toString();

  const migrated = await soc(['migrate']);
  assert.equal(migrated.code, 0, `soc migrate failed:\n${migrated.output}`);
});

after(async () => {
  fs.rmSync(seedDir, { recursive: true, force: true });
  if (!adminUrl) return;
  if (adminClient) {
    await dropDb(SCRATCH_DB);
    await adminClient.end();
  }
});

const dbNeeded = 'no live Postgres (set TEST_DATABASE_URL) — channels checks skipped';

test('soc migrate seeds exactly the four channels with labels, and a second migrate changes nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const rows = () => sql('select name, label from channels order by name');
    const before = await rows();
    assert.deepEqual(before, [
      { name: 'email', label: 'Email' },
      { name: 'linkedin', label: 'LinkedIn' },
      { name: 'reddit', label: 'Reddit' },
      { name: 'x', label: 'X' },
    ], 'the seed must carry exactly the networks the CHECK used to hold, labels included');

    // `soc migrate` runs the whole file again: the seed is on conflict do nothing, so it must not
    // duplicate a row and must not fail on a database that already holds one.
    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);
    assert.equal(again.stderr, '', `a successful migrate prints nothing on stderr:\n${again.stderr}`);
    assert.deepEqual(await rows(), before, 'the second migrate must leave the vocabulary unchanged');
  });

test('the four network columns and contact_points.channel carry exactly five named foreign keys to channels and no *_network_check',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The named constraint is part of the contract: an operator reading pg_constraint must be able
    // to tell the vocabulary key from every other foreign key in the database.
    const fks = await sql(`select conname, conrelid::regclass::text as tbl
                             from pg_constraint
                            where contype = 'f' and confrelid = 'channels'::regclass
                            order by conname`);
    assert.deepEqual(fks, [
      { conname: 'contact_points_channel_fkey', tbl: 'contact_points' },
      { conname: 'drafts_network_fkey', tbl: 'drafts' },
      { conname: 'interactions_network_fkey', tbl: 'interactions' },
      { conname: 'people_network_fkey', tbl: 'people' },
      { conname: 'templates_network_fkey', tbl: 'templates' },
    ], 'exactly the four enforced tables and contact_points must reference channels, each by its named key');

    const checks = await sql(`select conrelid::regclass::text as tbl, conname
                                from pg_constraint
                               where conname like '%\\_network\\_check'
                                 and conrelid in ('people'::regclass, 'drafts'::regclass,
                                                  'interactions'::regclass, 'templates'::regclass)`);
    assert.deepEqual(checks, [], 'the inline CHECKs must be gone from all four tables');
  });

test('a fresh database and an upgraded one end with identical constraint sets',
  { timeout: 120_000 }, async t => {
    if (!adminUrl) return t.skip(dbNeeded);
    // The swap runs on a production database that holds the old shape: four inline CHECKs, no
    // channels table. Simulate exactly that — the channels block cut out of schema.sql, which is
    // this file's behaviour before the slice (the comment edits ride along and change nothing) —
    // put a person in it so the FK add validates against real rows, then apply the file as it
    // ships. Whatever the two paths produce in pg_constraint must be the same set.
    const schema = fs.readFileSync(schemaPath, 'utf8');
    const blockStart = schema.indexOf('CREATE TABLE IF NOT EXISTS channels');
    const blockEndMarker = 'ALTER TABLE templates ADD CONSTRAINT templates_network_fkey FOREIGN KEY (network) REFERENCES channels(name);';
    const blockEnd = schema.indexOf(blockEndMarker);
    assert.ok(blockStart >= 0 && blockEnd > blockStart, 'could not locate the channels block in schema.sql');
    // The contact_points foreign key block is the last thing in the file and needs the channels table, so
    // the old file lacks it too.
    const contactFkStart = schema.indexOf('-- CHANNEL FOREIGN KEY:');
    assert.ok(contactFkStart > blockEnd, 'could not locate the contact_points channel block in schema.sql');
    const oldSchema = schema.slice(0, blockStart) + schema.slice(blockEnd + blockEndMarker.length, contactFkStart);

    const freshDb = `scout_channels_fresh_${process.pid}`;
    const upgradedDb = `scout_channels_upgraded_${process.pid}`;
    await dropDb(freshDb);
    await dropDb(upgradedDb);
    try {
      await adminClient.query(`create database ${freshDb}`);
      await adminClient.query(`create database ${upgradedDb}`);
      await applyTo(freshDb, schema);
      await applyTo(upgradedDb, oldSchema);
      // A row from before the slice: the upgrade must keep it, and the FK add must accept it.
      await applyTo(upgradedDb,
        `insert into people (id, name, network) values ('upgrade-survivor', 'Upgrade Survivor', 'linkedin')`);
      // A contact point on a channel the old schema allowed freely (and the seed lacks): the upgrade must
      // register it, so the new foreign key validates and the row survives.
      await applyTo(upgradedDb,
        `insert into contact_points (person, channel, address) values ('upgrade-survivor', 'phone', '+10000000000')`);
      await applyTo(upgradedDb, schema);

      // Both sides read their own database (dbUrl stays the main scratch database); the fingerprint
      // is the constraint name, type and full definition over the four enforced tables.
      const constraintRows = async dbName => {
        const u = new URL(adminUrl);
        u.pathname = `/${dbName}`;
        const c = new pg.Client({ connectionString: u.toString() });
        try {
          await c.connect();
          return (await c.query(`select conname, contype, pg_get_constraintdef(oid) as def
                                   from pg_constraint
                                  where conrelid in ('people'::regclass, 'drafts'::regclass,
                                                     'interactions'::regclass, 'templates'::regclass,
                                                     'contact_points'::regclass)
                                  order by conname`)).rows;
        } finally {
          await c.end();
        }
      };

      assert.deepEqual(await constraintRows(freshDb), await constraintRows(upgradedDb),
        'the fresh and upgraded constraint sets differ: the swap is not idempotent across the old shape');
      const u = new URL(adminUrl); u.pathname = `/${upgradedDb}`;
      const upgraded = new pg.Client({ connectionString: u.toString() });
      await upgraded.connect();
      const survivor = (await upgraded.query(`select id, network from people order by id`)).rows;
      const channels = (await upgraded.query('select name, label from channels order by name')).rows;
      await upgraded.end();
      assert.deepEqual(survivor, [{ id: 'upgrade-survivor', network: 'linkedin' }],
        'the upgraded database must keep the row it was upgraded around');
      // And the upgraded database got the seed too, since the seed statement runs on the upgrade.
      assert.deepEqual(channels, [
        { name: 'email', label: 'Email' },
        { name: 'linkedin', label: 'LinkedIn' },
        { name: 'phone', label: 'phone' },
        { name: 'reddit', label: 'Reddit' },
        { name: 'x', label: 'X' },
      ], 'the upgrade path must seed the vocabulary too, and register a channel a stored contact point already used');
    } finally {
      await dropDb(freshDb);
      await dropDb(upgradedDb);
    }
  });

test('a channel added as a row is accepted on all four tables; a name the table does not hold is refused with a foreign-key error',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await sql(`insert into channels (name, label) values ('mastodon', 'Mastodon')`);

    // The positive control runs first on every table, so a refusal below can only be about the
    // name — never about the insert shape. drafts on 'linkedin' exists from the seed; the fourth
    // table (templates) needs a campaign, created through the console like any operator would.
    await sql(`insert into people (id, name, network) values ('channels-fan', 'Channels Fan', 'linkedin')`);
    await sql(`insert into drafts (network, kind, body) values ('linkedin', 'comment', 'control')`);
    await sql(`insert into interactions (id, ts, network, direction, kind)
              values ('channels-control-1', '2026-12-15 09:00', 'linkedin', 'out', 'comment')`);
    const campaign = await soc(['campaign', '--name', 'Channels']);
    assert.equal(campaign.code, 0, `soc campaign failed:\n${campaign.output}`);
    const [{ id: campaignId }] = await sql(`select id from campaigns where name = 'Channels'`);
    await sql(`insert into templates (campaign_id, name, network, kind, body)
              values ($1, 'control', 'linkedin', 'comment', 'control {{first_name}}')`, [campaignId]);

    // The custom channel, accepted on the same four shapes.
    await sql(`insert into people (id, name, network) values ('mastodon-fan', 'Mastodon Fan', 'mastodon')`);
    await sql(`insert into drafts (network, kind, body) values ('mastodon', 'comment', 'toot toot')`);
    await sql(`insert into interactions (id, ts, network, direction, kind)
              values ('channels-mastodon-1', '2026-12-15 09:01', 'mastodon', 'out', 'comment')`);
    await sql(`insert into templates (campaign_id, name, network, kind, body)
              values ($1, 'mastodon-template', 'mastodon', 'comment', 'toot {{first_name}}')`, [campaignId]);

    // A name the table does not hold: refused per table, by the named key — the old shape would
    // have refused the same insert with a CHECK error instead, which is exactly the difference
    // test/soc-template.test.mjs now pins on templates.
    for (const [table, stmt, params] of [
      ['people', `insert into people (id, name, network) values ('myspace-fan', 'MySpace Fan', $1)`, ['myspace']],
      ['drafts', `insert into drafts (network, kind, body) values ($1, 'comment', 'nope')`, ['myspace']],
      ['interactions', `insert into interactions (id, ts, network, direction, kind)
                        values ('channels-myspace-1', '2026-12-15 09:02', $1, 'out', 'comment')`, ['myspace']],
      ['templates', `insert into templates (campaign_id, name, network, kind, body)
                     values ($2, 'myspace-template', $1, 'comment', 'nope')`, ['myspace', campaignId]],
    ]) {
      await assert.rejects(
        sql(stmt, params),
        new RegExp(`violates foreign key constraint "${table}_network_fkey"`),
        `${table} must refuse a network the channels table does not hold by its named key`);
    }
  });

test('the channels name CHECK refuses an uppercase or blank name',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `^[a-z][a-z0-9_-]*$`: the label carries the capitalisation, so a row named 'LinkedIn' would
    // be an alias the four columns could take and the export would carry out as a second channel.
    for (const name of ['LinkedIn', '']) {
      await assert.rejects(
        sql(`insert into channels (name, label) values ($1, 'X')`, [name]),
        /check constraint/,
        `the name ${JSON.stringify(name)} must be refused by the name CHECK`);
    }
  });

test('export -> truncate -> import keeps a custom channel and the person on it, and stays re-runnable',
  { timeout: 120_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `soc export` is `select *`, so channels.jsonl rides out for free; bin/import.mjs restores an
    // explicit column list per table, so the channels leg is the half that has to exist. Deleting
    // the custom channel before the restore is what makes this assert bite: with the leg missing
    // (measured) the restore answered exit 0 with the channel gone and the person on it rolled the
    // whole import back, exit 1.
    const ann = await soc(['person', '--id', 'mastodon-ann', '--name', 'Ann of Mastodon', '--network', 'mastodon']);
    assert.equal(ann.code, 0, `soc person on a custom channel failed:\n${ann.output}`);

    const exported = await soc(['export', '--dir', seedDir]);
    assert.equal(exported.code, 0, `soc export failed:\n${exported.output}`);
    assert.ok(fs.existsSync(path.join(seedDir, 'channels.jsonl')), 'soc export did not write channels.jsonl');
    const dumped = fs.readFileSync(path.join(seedDir, 'channels.jsonl'), 'utf8')
      .trim().split('\n').map(l => JSON.parse(l));
    assert.ok(dumped.some(r => r.name === 'mastodon' && r.label === 'Mastodon'),
      'the custom channel did not ride out of soc export');
    assert.ok(dumped.some(r => r.name === 'email' && r.label === 'Email'),
      'a seed channel did not ride out of soc export');

    // The data tables go; channels itself is deliberately NOT in the truncate list — the
    // vocabulary must survive a data wipe, so only the restore can bring the deleted name back.
    await sql('truncate people, campaigns, drafts, interactions, questions, ledger, leads restart identity cascade');
    await sql(`delete from channels where name = 'mastodon'`);

    const imported = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(imported.code, 0, `import failed:\n${imported.output}`);
    const restored = await sql(`select name, label from channels order by name`);
    assert.deepEqual(restored, [
      { name: 'email', label: 'Email' },
      { name: 'linkedin', label: 'LinkedIn' },
      { name: 'mastodon', label: 'Mastodon' },
      { name: 'reddit', label: 'Reddit' },
      { name: 'x', label: 'X' },
    ], 'the custom channel must come back from channels.jsonl beside the four seeds');
    assert.deepEqual(
      await sql(`select id, network from people where id = 'mastodon-ann'`),
      [{ id: 'mastodon-ann', network: 'mastodon' }],
      'the person on the custom channel must come back with it');

    const rerun = await runCli(importPath, ['--dir', seedDir]);
    assert.equal(rerun.code, 0, `the restore must stay re-runnable:\n${rerun.output}`);
    assert.deepEqual(await sql(`select name, label from channels order by name`), restored,
      'a re-run must leave the vocabulary exactly as the first restore left it');
  });

test('contact_points.channel is a foreign key to channels: an unknown channel is refused by name, a channel row is accepted',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await sql(`insert into people (id, name, network) values ('cp-fk-person', 'CP FK', 'linkedin')`);
    const file = channel => sql(
      `insert into contact_points (person, channel, address) values ('cp-fk-person', $1, $2)`,
      [channel, `${channel}-addr@example.org`]);
    await assert.rejects(file('emial'), /contact_points_channel_fkey/, 'a typo of email must be refused by the foreign key');
    assert.deepEqual(await sql(`select 1 from contact_points where channel = 'emial'`), [], 'nothing was written');
    await file('email'); // the positive control: only the name differs
    await sql(`insert into channels (name, label) values ('matrix', 'Matrix') on conflict (name) do nothing`);
    await file('matrix');
    const [def] = await sql(`select pg_get_constraintdef(oid) as def from pg_constraint where conname = 'contact_points_channel_fkey'`);
    assert.match(def.def, /FOREIGN KEY \(channel\) REFERENCES channels\(name\)/);
    // The lowercase-token CHECK is kept beside the key.
    await assert.rejects(file('Email'), /check|fkey/i);
  });

test('a stored contact point on a channel the table lacks survives the migrate: it is registered as a row, and a second migrate is a no-op',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The pre-slice shape: no key, so a free token can be stored.
    await sql(`insert into people (id, name, network) values ('cp-old-person', 'CP Old', 'linkedin')`);
    await sql(`alter table contact_points drop constraint contact_points_channel_fkey`);
    await sql(`insert into contact_points (person, channel, address) values ('cp-old-person', 'phone', '+10000000001')`);
    await sql(`delete from channels where name = 'phone'`);

    const first = await soc(['migrate']);
    assert.equal(first.code, 0, `soc migrate failed:\n${first.output}`);
    assert.deepEqual(await sql(`select name, label from channels where name = 'phone'`), [{ name: 'phone', label: 'phone' }],
      'the stored channel must become a channels row, label = name');
    assert.deepEqual(await sql(`select address from contact_points where channel = 'phone'`), [{ address: '+10000000001' }],
      'the stored contact point must survive');
    const catalog = () => sql(`select conname, pg_get_constraintdef(oid) as def from pg_constraint
                                where conrelid = 'contact_points'::regclass order by conname`);
    const afterFirst = await catalog();
    assert.ok(afterFirst.some(c => c.conname === 'contact_points_channel_fkey'), 'the key is back');
    const channelsFirst = await sql('select name, label from channels order by name');

    const second = await soc(['migrate']);
    assert.equal(second.code, 0, `the second soc migrate failed:\n${second.output}`);
    assert.deepEqual(await catalog(), afterFirst, 'the second migrate must leave the constraint set unchanged');
    assert.deepEqual(await sql('select name, label from channels order by name'), channelsFirst, 'and the vocabulary unchanged');
  });
