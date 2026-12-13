// Pins the campaign console — `campaigns` and `campaign` in bin/soc.mjs — the two verbs through
// which an operator creates a campaign, reads one back and changes what it carries.
//
// What it is for. Until this pair existed a campaign could be neither created, listed nor limited
// from the console: `campaign` appeared only as the `--campaign <id>` flag of `soc add` (which
// needs a numeric id nobody could list or create), in the hand-out gate and in `soc export`'s
// table list, so `soc campaign list` exited 2 as an unknown command and `soc add ... --campaign
// Alpha` failed with a bigint syntax error. A QA fixture that needed an active, paused or done
// campaign had to insert the row by hand, and the operator had no lever at all over a campaign's
// lifecycle or limits. The pair is modelled line for line on `commands.addon` / `commands.addons`
// (test/soc-addon-registry.test.mjs), because a campaign carries the same two limit columns with
// the same three states.
//
// Six properties are pinned here, and the assertions are on ROWS and EXIT CODES, never on stdout
// prose, because every one of them is invisible in the output text:
//
//   * the register. A new name makes one row, `active` and unlimited; the same name again updates
//     that row and makes no second one (the upsert is on `campaigns_name_uniq`).
//   * the omitted flag. A purpose-only edit leaves the status and BOTH limits alone — the trap
//     commands.person still has (scout-41) and commands.addon avoids. A mutant that coalesces a
//     limit to NULL on an unrelated edit is caught by the second test, and by the fifth through
//     the listing.
//   * the three limit states. `0` is a measured zero and `none` is a real clear, so NULL (no limit
//     of this kind) and 0 (hand this campaign nothing) stay two different rows; a trailing flag or
//     a non-number is a usage refusal that writes nothing.
//   * the status lever. `--status paused` and `--status done` each withhold that campaign's
//     approved drafts at the hand-out — the same gate test/soc-campaign-lifecycle.test.mjs pins —
//     and an unknown status is a usage refusal (exit 2) with the row unchanged, never the raw SQL
//     error and exit 1 the CHECK constraint would otherwise answer with.
//   * the listing. `soc campaigns` is ordered by id, carries the eight columns the operator needs,
//     and the id it prints is the one `soc add --campaign` takes.
//   * the help. Both verbs are listed, with the status and limit flags named, because the help is
//     the only place an operator discovers the console.
//
// Runner — built-in node:test, no extra dependency, the same scratch-database harness as
// test/soc-addon-registry.test.mjs: a real Postgres is needed, every claim being about rows. This
// suite creates its own scratch database from schema.sql and drops it again. DSN search order:
// TEST_DATABASE_URL, then the usual local ones; with no live Postgres these tests are skipped
// honestly.
//
// Run: npm test   (or: node --test test/soc-campaign-command.test.mjs)
import test, { before, after } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');

const SCRATCH_DB = `scout_soc_campaign_command_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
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

// Run soc against the scratch database. stdout and stderr are kept apart: which stream a message
// goes to is part of the contract (the refusal is on stderr, the row on stdout).
function runCli(args) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [socPath, ...args], {
      // The help example runs with no scratch database, so a dummy DSN is passed instead: env wins
      // over .env in lib/db.mjs#loadEnv, so no developer .env is read either way.
      env: { ...process.env, DATABASE_URL: dbUrl ?? 'postgres://dummy@127.0.0.1/dummy' },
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

const soc = args => runCli(args);

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

// The row `soc campaigns` prints and `soc campaign` returns, read straight from the table so a
// test compares what the console STORED and not only what it printed.
const campaignRow = async name => (await sql(
  `select id, name, purpose, status, daily_cap, min_gap_min, ramp_days, created_at,
       send_tz, send_from_hour, send_until_hour, send_days
     from campaigns where name = $1`, [name]))[0] ?? null;

// The twelve keys every campaign row carries, in the order both verbs print them: the eight that
// existed first, then the four send-window keys TRAILING (scout-286).
const CAMPAIGN_KEYS = ['id', 'name', 'purpose', 'status', 'daily_cap', 'min_gap_min', 'ramp_days', 'created_at',
  'send_tz', 'send_from_hour', 'send_until_hour', 'send_days'];

async function socOk(args) {
  const r = await soc(args);
  assert.equal(r.code, 0, `${args[0]} must exit 0, got ${r.code}:\n${r.output}`);
  assert.equal(r.stderr, '', `a successful ${args[0]} prints nothing on stderr:\n${r.stderr}`);
  return r;
}

// A draft filed under a campaign, then approved with SQL, because approving is the web surface's
// job (exactly as test/soc-campaign-lifecycle.test.mjs seeds it).
async function approvedDraftIn(campaignId, body) {
  const added = await socOk(['add', '--network', 'linkedin', '--kind', 'comment', '--note', body,
    '--body', body, '--campaign', String(campaignId)]);
  const draft = JSON.parse(added.stdout);
  assert.equal(String(draft.campaign_id), String(campaignId),
    'soc add must file the draft under the campaign it was given');
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [draft.id]);
  return Number(draft.id);
}

// The hand-out, as the list of draft ids `soc approved` prints.
async function handedOut() {
  const r = await socOk(['approved']);
  return JSON.parse(r.stdout).map(row => Number(row.id));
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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — campaign console checks skipped';

test('a new campaign is created active and unlimited, and the same name updates that row instead of adding one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const created = await socOk(['campaign', '--name', 'alpha', '--purpose', 'the first campaign']);
    const row = JSON.parse(created.stdout);
    assert.deepEqual(Object.keys(row), CAMPAIGN_KEYS,
      'the creating call must print the campaign row, in the order soc campaigns prints it');
    assert.equal(row.name, 'alpha');
    assert.equal(row.purpose, 'the first campaign', 'the purpose must land on the row');
    assert.equal(row.status, 'active', 'a new campaign starts active');
    assert.equal(row.daily_cap, null, 'a new campaign has no cap: no limit of that kind');
    assert.equal(row.min_gap_min, null, 'a new campaign has no gap either');
    assert.equal(row.ramp_days, null, 'a new campaign has no ramp either');
    assert.match(String(row.id), /^\d+$/, `the id is what soc add --campaign takes, got ${row.id}`);
    assert.ok(row.created_at, 'the row carries its creation stamp');

    const stored = await campaignRow('alpha');
    assert.equal(stored.name, 'alpha');
    assert.equal(stored.status, 'active');
    assert.equal(stored.daily_cap, null);
    assert.equal(stored.min_gap_min, null);
    assert.equal(String(stored.id), String(row.id), 'the printed id is the stored id');

    // The upsert: the same --name answers the SAME id, so a campaign is never doubled.
    const again = JSON.parse((await socOk(['campaign', '--name', 'alpha'])).stdout);
    assert.equal(again.id, row.id, 'a second call with the same name must update, not add');
    assert.equal(again.purpose, 'the first campaign',
      'an upsert that does not name --purpose must leave the purpose alone');
    assert.equal(await sql(`select count(*)::int as n from campaigns where name = 'alpha'`)
      .then(rows => rows[0].n), 1, 'exactly one row may carry the name');

    const noName = await soc(['campaign']);
    assert.equal(noName.code, 2, `a missing --name must exit 2, got ${noName.code}:\n${noName.output}`);
    assert.equal(noName.stderr, 'required: --name\n');
    assert.equal(noName.stdout, '');
  });

test('an upsert that changes only the purpose leaves the status and both limits alone',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The scout-41 trap, on the operator's own stop and ceiling: commands.person resets a field
    // that was not given, and here the fields that would reset are a paused campaign's status and
    // the limits it is held to. A mutant that coalesces a limit to NULL on an unrelated edit, or
    // that lets a purpose-only edit resume the campaign, fails here.
    const seeded = JSON.parse((await socOk(['campaign', '--name', 'bravo', '--purpose', 'first purpose',
      '--status', 'paused', '--daily-cap', '5', '--min-gap-min', '15'])).stdout);
    assert.equal(seeded.status, 'paused');
    assert.equal(seeded.daily_cap, 5);
    assert.equal(seeded.min_gap_min, 15);

    const edited = JSON.parse((await socOk(['campaign', '--name', 'bravo', '--purpose', 'a corrected purpose'])).stdout);
    assert.equal(edited.id, seeded.id, 'the same name is the same campaign');
    assert.equal(edited.purpose, 'a corrected purpose', 'the purpose must be updated');
    assert.equal(edited.status, 'paused', 'a purpose-only edit must not resume a paused campaign');
    assert.equal(edited.daily_cap, 5, 'a purpose-only edit must not lift the cap');
    assert.equal(edited.min_gap_min, 15, 'a purpose-only edit must not lift the gap');

    const row = await campaignRow('bravo');
    assert.equal(row.status, 'paused');
    assert.equal(row.daily_cap, 5);
    assert.equal(row.min_gap_min, 15);
    assert.equal(row.purpose, 'a corrected purpose');

    // The same three fields the other way round: a status-only edit leaves the purpose and the
    // limits alone, so resuming a campaign does not rewrite what it is for.
    const resumed = JSON.parse((await socOk(['campaign', '--name', 'bravo', '--status', 'active'])).stdout);
    assert.equal(resumed.status, 'active');
    assert.equal(resumed.purpose, 'a corrected purpose', 'a status-only edit must leave the purpose alone');
    assert.equal(resumed.daily_cap, 5, 'a status-only edit must leave the cap alone');
    assert.equal(resumed.min_gap_min, 15, 'a status-only edit must leave the gap alone');
  });

test('--daily-cap 0 is a measured zero, none clears it, and a trailing or non-numeric flag exits 2 with nothing written',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // Three states per column, all meant: 0 is "hand this campaign nothing" and NULL is "no limit
    // of this kind", so a clear must really clear and a refusal must really write nothing.
    await socOk(['campaign', '--name', 'charlie', '--daily-cap', '0', '--min-gap-min', '0']);
    const zero = await campaignRow('charlie');
    assert.equal(zero.daily_cap, 0, '--daily-cap 0 must store 0, not null');
    assert.equal(zero.min_gap_min, 0, '--min-gap-min 0 must store 0, not null');

    const cleared = JSON.parse((await socOk(['campaign', '--name', 'charlie', '--daily-cap', 'none'])).stdout);
    assert.equal(cleared.daily_cap, null, '--daily-cap none must clear the cap');
    assert.equal(cleared.min_gap_min, 0, 'and must leave the other limit standing');
    const after = await campaignRow('charlie');
    assert.equal(after.daily_cap, null);
    assert.equal(after.min_gap_min, 0);

    // The flag-binding class (scout-23): a flag given without its value must not read as "leave
    // the old value alone", which is what lib/cli.mjs#makeFlag would make it look like.
    for (const flagName of ['--daily-cap', '--min-gap-min']) {
      const r = await soc(['campaign', '--name', 'charlie', flagName]);
      assert.equal(r.code, 2, `${flagName} as the last token must exit 2, got ${r.code}:\n${r.output}`);
      assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
      assert.equal(r.stderr, `required: ${flagName} <n> or none\n`,
        'the refusal must name the missing value, like every other usage refusal in soc');
      assert.deepEqual(await campaignRow('charlie'), after, 'a refused upsert must change nothing');
    }

    for (const bad of ['abc', '-3', '1.5']) {
      const r = await soc(['campaign', '--name', 'charlie', '--daily-cap', bad]);
      assert.equal(r.code, 2, `--daily-cap ${bad} must exit 2, got ${r.code}:\n${r.output}`);
      assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
      assert.match(r.stderr, /--daily-cap ".*": expected a non-negative whole number, or none/);
      assert.deepEqual(await campaignRow('charlie'), after, 'a refused upsert must change nothing');
    }
  });

test('--status paused and --status done each withhold the campaign\'s approved drafts, and an unknown status exits 2 with the row unchanged',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The lever the lifecycle gate reads (bin/soc.mjs#commands.approved, pinned in
    // test/soc-campaign-lifecycle.test.mjs): pausing or finishing a campaign here must be the same
    // stop as writing its status by hand, and it must be reversible with no other write.
    const delta = JSON.parse((await socOk(['campaign', '--name', 'delta'])).stdout);
    const draftId = await approvedDraftIn(delta.id, 'a draft filed under delta');
    assert.ok((await handedOut()).includes(draftId), 'an active campaign hands its approved draft out');

    const paused = JSON.parse((await socOk(['campaign', '--name', 'delta', '--status', 'paused'])).stdout);
    assert.equal(paused.status, 'paused');
    assert.equal((await campaignRow('delta')).status, 'paused');
    assert.ok(!(await handedOut()).includes(draftId),
      'a paused campaign must hand out none of its approved drafts');

    await socOk(['campaign', '--name', 'delta', '--status', 'done']);
    assert.equal((await campaignRow('delta')).status, 'done');
    assert.ok(!(await handedOut()).includes(draftId),
      'a done campaign must hand out none of its approved drafts');

    // An unknown status is a usage refusal, not the CHECK constraint's raw SQL error at exit 1.
    const before = await campaignRow('delta');
    const bad = await soc(['campaign', '--name', 'delta', '--status', 'nope']);
    assert.equal(bad.code, 2, `--status nope must exit 2, got ${bad.code}:\n${bad.output}`);
    assert.equal(bad.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(bad.stderr, /--status "nope": expected active, paused or done/);
    assert.deepEqual(await campaignRow('delta'), before, 'a refused upsert must change nothing');

    const dangling = await soc(['campaign', '--name', 'delta', '--status']);
    assert.equal(dangling.code, 2, `a trailing --status must exit 2, got ${dangling.code}:\n${dangling.output}`);
    assert.equal(dangling.stderr, 'required: --status active|paused|done\n');
    assert.deepEqual(await campaignRow('delta'), before, 'a trailing --status must change nothing');

    // Reversible: resuming returns the approved drafts to the hand-out with no other write.
    await socOk(['campaign', '--name', 'delta', '--status', 'active']);
    assert.ok((await handedOut()).includes(draftId),
      'resuming the campaign must hand its approved draft out again');
  });

test('soc campaigns is ordered by id, carries the twelve columns, and soc add --campaign takes the id it prints',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `soc add --campaign` was the only place a campaign id appeared before this pair, and it
    // needs a number nobody could list — the listing is what turns the flag into something an
    // operator can use.
    // `aaa-late` sorts FIRST by name and LAST by id, so the ordering assertion below is about the
    // id and not an accident of the names happening to be alphabetical.
    await socOk(['campaign', '--name', 'echo', '--purpose', 'the fifth', '--daily-cap', '3']);
    await socOk(['campaign', '--name', 'aaa-late']);
    const r = await socOk(['campaigns']);
    const rows = JSON.parse(r.stdout);
    assert.ok(Array.isArray(rows), 'soc campaigns prints a JSON array');
    const ids = rows.map(x => Number(x.id));
    assert.deepEqual(ids, [...ids].sort((a, b) => a - b), 'the list must be ordered by id');
    assert.equal(rows[rows.length - 1].name, 'aaa-late',
      'the campaign created last must be listed last though its name sorts first: the order is by id, not by name');
    for (const row of rows) {
      assert.deepEqual(Object.keys(row), CAMPAIGN_KEYS,
        'the list must carry the status, the limits and the purpose, in the row\'s order');
    }
    const alpha = rows.find(x => x.name === 'alpha');
    assert.equal(alpha.status, 'active', 'the list must show an active campaign as active');
    assert.equal(alpha.daily_cap, null, 'and an unset limit as null, not as 0');
    const bravo = rows.find(x => x.name === 'bravo');
    assert.equal(bravo.daily_cap, 5, 'the list must show the cap the campaign is held to');
    assert.equal(bravo.min_gap_min, 15);
    const echo = rows.find(x => x.name === 'echo');
    assert.equal(echo.daily_cap, 3);

    const added = JSON.parse((await socOk(['add', '--network', 'linkedin', '--kind', 'comment',
      '--note', 'filed under the id soc campaigns printed', '--body', 'filed under the id soc campaigns printed',
      '--campaign', echo.id])).stdout);
    assert.equal(added.status, 'waiting', 'soc add files a draft as waiting');
    assert.equal(String(added.campaign_id), String(echo.id),
      'soc add --campaign must take the id soc campaigns prints');
  });

test('--ramp-days 5 stores the ramp, omitting it leaves it alone, none clears it, and 0 or a trailing flag exit 2 with the row unchanged',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const made = JSON.parse((await socOk(['campaign', '--name', 'ramped', '--daily-cap', '30', '--ramp-days', '5'])).stdout);
    assert.equal(made.ramp_days, 5, '--ramp-days 5 must store 5 and print it');
    assert.equal(made.daily_cap, 30);
    assert.equal((await campaignRow('ramped')).ramp_days, 5);

    const edited = JSON.parse((await socOk(['campaign', '--name', 'ramped', '--purpose', 'a purpose-only edit'])).stdout);
    assert.equal(edited.ramp_days, 5, 'omitting --ramp-days must leave the ramp alone');
    const listed = JSON.parse((await socOk(['campaigns'])).stdout).find(x => x.name === 'ramped');
    assert.equal(listed.ramp_days, 5, 'soc campaigns must print the ramp');

    const before = await campaignRow('ramped');
    const zero = await soc(['campaign', '--name', 'ramped', '--ramp-days', '0']);
    assert.equal(zero.code, 2, `--ramp-days 0 must exit 2, got ${zero.code}:\n${zero.output}`);
    assert.equal(zero.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(zero.stderr, /--ramp-days "0"/);
    assert.deepEqual(await campaignRow('ramped'), before, 'a refused upsert must change nothing');

    const trailing = await soc(['campaign', '--name', 'ramped', '--ramp-days']);
    assert.equal(trailing.code, 2, `a trailing --ramp-days must exit 2, got ${trailing.code}:\n${trailing.output}`);
    assert.equal(trailing.stderr, 'required: --ramp-days <n> or none\n');
    assert.deepEqual(await campaignRow('ramped'), before, 'a refused upsert must change nothing');

    const cleared = JSON.parse((await socOk(['campaign', '--name', 'ramped', '--ramp-days', 'none'])).stdout);
    assert.equal(cleared.ramp_days, null, '--ramp-days none must clear the ramp');
    assert.equal(cleared.daily_cap, 30, 'and must leave the cap standing');
  });

test('soc help lists campaigns and campaign with the status and the two limit flags', async () => {
  // The only place an operator discovers the console. Before this pair the help carried no
  // "campaign" line at all, so neither the campaign list nor the lever was discoverable from here.
  const r = await runCli(['help']);
  assert.equal(r.code, 0, `soc help failed:\n${r.output}`);
  const lines = r.stdout.split('\n');
  const campaigns = lines.find(l => l.trim().startsWith('campaigns'));
  assert.ok(campaigns, `the help must carry a "campaigns" line:\n${r.stdout}`);

  const campaign = lines.find(l => l.trim().startsWith('campaign '));
  assert.ok(campaign, `the help must carry a "campaign" line:\n${r.stdout}`);
  for (const f of ['--name', '--purpose', '--status', '--daily-cap', '--min-gap-min', '--ramp-days',
    '--send-tz', '--send-hours', '--send-days']) {
    assert.ok(campaign.includes(f), `the campaign line must name ${f}:\n${campaign}`);
  }
  assert.ok(campaign.includes('none'), `the campaign line must say how a limit is cleared:\n${campaign}`);
  assert.ok(campaign.includes('active'), `the campaign line must name the status values:\n${campaign}`);
});

// ---- the send window (scout-286): `--send-tz`, `--send-hours`, `--send-days` -------------------
// What the window DOES at the hand-out is pinned in test/soc-campaign-send-window.test.mjs; here it
// is the console's half: the three answers per flag, the stored shapes and every usage refusal.

test('--send-tz, --send-hours and --send-days store the window and print it as the four trailing keys; a new campaign has none', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const plain = JSON.parse((await socOk(['campaign', '--name', 'sw-none'])).stdout);
  assert.deepEqual([plain.send_tz, plain.send_from_hour, plain.send_until_hour, plain.send_days], [null, null, null, null],
    'a new campaign has no window: no default zone is invented');

  const made = JSON.parse((await socOk(['campaign', '--name', 'sw-set',
    '--send-tz', 'Europe/Berlin', '--send-hours', '9-17', '--send-days', 'mon-fri'])).stdout);
  assert.deepEqual(Object.keys(made), CAMPAIGN_KEYS);
  assert.equal(made.send_tz, 'Europe/Berlin');
  assert.equal(made.send_from_hour, 9);
  assert.equal(made.send_until_hour, 17);
  assert.deepEqual(made.send_days, ['mon', 'tue', 'wed', 'thu', 'fri']);
  assert.deepEqual(await campaignRow('sw-set'), { ...(await campaignRow('sw-set')), send_tz: 'Europe/Berlin',
    send_from_hour: 9, send_until_hour: 17, send_days: ['mon', 'tue', 'wed', 'thu', 'fri'] },
    'the stored row carries what was printed');
  const listed = JSON.parse((await socOk(['campaigns'])).stdout).find(x => x.name === 'sw-set');
  assert.deepEqual(listed, made, 'soc campaigns prints the same row the campaign command did');
});

test('--send-days takes a list, a range, a wrapping range and a mix, stored once each in week order', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const days = async v => JSON.parse((await socOk(['campaign', '--name', 'sw-days', '--send-tz', 'UTC', '--send-days', v])).stdout).send_days;
  assert.deepEqual(await days('fri,mon,wed'), ['mon', 'wed', 'fri'], 'a list is stored in week order');
  assert.deepEqual(await days('sat-sun'), ['sat', 'sun']);
  assert.deepEqual(await days('fri-mon'), ['mon', 'fri', 'sat', 'sun'], 'a range may wrap through the weekend');
  assert.deepEqual(await days('mon-wed,tue,sat'), ['mon', 'tue', 'wed', 'sat'], 'a mix is deduplicated');
  assert.deepEqual(await days('MON,Tue'), ['mon', 'tue'], 'day names are case-insensitive');
  assert.deepEqual(await days('wed'), ['wed'], 'a single day');
});

test('an omitted send flag leaves the stored value alone and none clears just that part', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await socOk(['campaign', '--name', 'sw-keep', '--send-tz', 'Asia/Tokyo', '--send-hours', '8-20', '--send-days', 'tue,thu']);
  const edited = JSON.parse((await socOk(['campaign', '--name', 'sw-keep', '--purpose', 'only the purpose'])).stdout);
  assert.deepEqual([edited.send_tz, edited.send_from_hour, edited.send_until_hour, edited.send_days],
    ['Asia/Tokyo', 8, 20, ['tue', 'thu']], 'a purpose-only edit must not lift or change the window');
  const noHours = JSON.parse((await socOk(['campaign', '--name', 'sw-keep', '--send-hours', 'none'])).stdout);
  assert.deepEqual([noHours.send_tz, noHours.send_from_hour, noHours.send_until_hour, noHours.send_days],
    ['Asia/Tokyo', null, null, ['tue', 'thu']], '--send-hours none clears both hour columns and nothing else');
  const noDays = JSON.parse((await socOk(['campaign', '--name', 'sw-keep', '--send-days', 'none'])).stdout);
  assert.equal(noDays.send_days, null);
  assert.equal(noDays.send_tz, 'Asia/Tokyo', 'the zone stands: a zone alone is a window with no hour or day rule');
  const gone = JSON.parse((await socOk(['campaign', '--name', 'sw-keep', '--send-tz', 'none'])).stdout);
  assert.equal(gone.send_tz, null, '--send-tz none clears the zone once nothing else needs it');
});

test('send-window refusals exit 2 with the row unchanged: no zone, unknown zone, bad hours, bad days, a trailing flag, and a zone cleared under hours', { timeout: 90_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  await socOk(['campaign', '--name', 'sw-ref']);
  await socOk(['campaign', '--name', 'sw-ref-set', '--send-tz', 'UTC', '--send-hours', '9-17', '--send-days', 'mon']);
  const refuse = async (args, re, name = 'sw-ref') => {
    const before = await campaignRow(name);
    const r = await soc(['campaign', '--name', name, ...args]);
    assert.equal(r.code, 2, `${args.join(' ')} must exit 2, got ${r.code}:\n${r.output}`);
    assert.equal(r.stdout, '', 'a refusal prints nothing on stdout');
    assert.match(r.stderr, re, `${args.join(' ')} must say why`);
    assert.deepEqual(await campaignRow(name), before, `${args.join(' ')} must change nothing`);
  };
  await refuse(['--send-hours', '9-17'], /no zone/);
  await refuse(['--send-days', 'mon-fri'], /no zone/);
  await refuse(['--send-tz', 'none', '--send-hours', '9-17'], /no zone/);
  await refuse(['--send-tz', 'Mars/Olympus'], /--send-tz "Mars\/Olympus"/);
  await refuse(['--send-tz'], /required: --send-tz/);
  for (const bad of ['17-9', '9-9', '9-25', '24-25', '-5', '9', 'a-b', '0-0', '9-17-20', '']) {
    await refuse(['--send-tz', 'UTC', '--send-hours', bad], /--send-hours/);
  }
  await refuse(['--send-hours'], /required: --send-hours/);
  for (const bad of ['funday', 'mon-', 'mon-fri-sun', 'mon,,tue']) {
    await refuse(['--send-tz', 'UTC', '--send-days', bad], /--send-days/);
  }
  await refuse(['--send-days'], /required: --send-days/);
  await refuse(['--send-tz', 'none'], /clear them in the same call/, 'sw-ref-set');
  await refuse(['--send-tz', 'none', '--send-hours', 'none'], /clear them in the same call/, 'sw-ref-set');
  // Clearing all three at once is the one legal way out.
  const cleared = JSON.parse((await socOk(['campaign', '--name', 'sw-ref-set', '--send-tz', 'none', '--send-hours', 'none', '--send-days', 'none'])).stdout);
  assert.deepEqual([cleared.send_tz, cleared.send_from_hour, cleared.send_until_hour, cleared.send_days], [null, null, null, null]);
});

test('--send-hours accepts the edges 0-1, 23-24 and 0-24', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  for (const [v, from, until] of [['0-1', 0, 1], ['23-24', 23, 24], ['0-24', 0, 24]]) {
    const r = JSON.parse((await socOk(['campaign', '--name', 'sw-edge', '--send-tz', 'UTC', '--send-hours', v])).stdout);
    assert.deepEqual([r.send_from_hour, r.send_until_hour], [from, until], v);
  }
});
