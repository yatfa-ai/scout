// Pins the campaign's own sending policy (`campaigns.daily_cap` / `campaigns.min_gap_min` in
// schema.sql) at the one place it is enforced: `bin/soc.mjs#commands.approved`, the only path that
// hands approved work to an add-on.
//
// What it is for. A campaign could not be rate-limited at all: the table carried id, name, purpose,
// status and created_at, so "Alpha may send 7 a day" was a sentence with nowhere to live, and a
// campaign with 5 sends in 24 hours and 3 more approved handed all 3 out at exit 0. The roadmap's
// third deliverable is "sending policy configuration per campaign", and slices 1-7 built everything
// around it — the record, three display surfaces, the queue filter, the lifecycle gate — without
// giving a campaign a limit. These are the first examples of that policy being DATA and being
// ENFORCED.
//
// The limits mirror `addons.daily_cap` / `addons.min_gap_min` one table over (three states: NULL is
// no limit of that kind, 0 is a measured zero, n is the ceiling), with ONE deliberate difference in
// how they are enforced: the add-on gate refuses the WHOLE call once an add-on is at its cap,
// because it knows nothing about how many handed-out rows an add-on intends to send, while a
// campaign's cap hands out the BALANCE oldest approved first, because its rows are explicit. So the
// campaign gate is a windowed trim inside the one statement rather than a second `process.exit(3)`.
//
// Eleven properties are pinned, the assertions on ROWS and EXIT CODES rather than on prose — the
// withholding is silent to the caller by design, and a row is the only thing an add-on reads. The
// row's eight-key contract is pinned once, in test/soc-campaign-lifecycle.test.mjs, and is not
// restated here.
//
//   * the schema. `soc migrate` applied twice adds both columns once, nullable, with no default and
//     one non-negative CHECK each, and leaves existing rows byte-identical. A default would
//     silently cap every campaign written before this slice; a doubled CHECK would make the second
//     migrate of the day the one that breaks.
//   * the balance. A cap hands out the OLDEST `cap - sends_in_24h` approved drafts, not the whole
//     queue and not nothing: at 5 sends against a cap of 7, the two oldest of three.
//   * the window. A send 25 hours old is not counted, so the same cap releases again the next day;
//     the control is a send 23 hours old, which still spends the cap.
//   * the measured zero. `daily_cap = 0` hands out nothing while NULL hands out everything: reading
//     one as the other would either stop every pre-existing campaign or lift a deliberate stop.
//   * the gap. A campaign that has NEVER sent is not refused (its `max(sent_at)` is NULL and the
//     check is skipped, not read as "0 minutes ago"), a send inside the gap withholds, and a gap
//     EQUAL to the elapsed minutes is allowed — `>=`, not `>`.
//   * the lifecycle still wins. A paused campaign under its cap hands out nothing: the limit is a
//     ceiling on outreach that is running, not a licence for outreach that is not.
//   * per campaign. Another campaign's sends never count against this one: the grouped subquery is
//     keyed by `campaign_id`.
//   * the adoption arm. A campaign-less draft is never limited, exactly as it is never withheld for
//     its (absent) campaign's lifecycle — every draft in the operator's own data is this shape.
//   * `partition by`. The row numbers are per campaign, so one campaign's approved drafts cannot
//     consume another campaign's balance. Only an INTERLEAVED approval order catches its removal:
//     with a1,b1,a2,a3 approved in that order and caps of 3 and 1, a global numbering reads b1 as
//     number 2 and withholds it, and a3 as number 4 and withholds it too.
//   * composition. A registered, unpaused, unlimited add-on is handed the SAME trimmed rows through
//     `--addon`, because that gate either refuses the whole call or falls through to this statement.
//   * the database's own refusal. A hand-written `-1` is refused by the CHECK, so a nonsense limit
//     cannot be stored even where no form validates it.
//
// Not pinned here: the add-on gate itself (test/soc-addon-registry.test.mjs), the lifecycle clause
// and the row's eight-key contract (test/soc-campaign-lifecycle.test.mjs), and the export/import
// round trip (test/import-ledger.test.mjs, whose campaigns example carries both limits).
//
// Runner — built-in node:test, no extra dependency. A real Postgres is needed for every example:
// each is a claim about rows. This suite creates its own scratch database from schema.sql and drops
// it again. DSN search order: TEST_DATABASE_URL, then the usual local ones; with no live Postgres
// the examples are skipped honestly.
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

const SCRATCH_DB = `scout_soc_campaign_limits_test_${process.pid}`;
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

// stdout and stderr are kept apart: which stream a message goes to is part of the contract (the
// hand-out is on stdout, a refusal on stderr), and an empty queue must not look like a refusal.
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

// Every example starts from an empty ledger so the hand-out can be compared as a WHOLE SET rather
// than by membership: "these rows and no others" is what catches a row that should have been
// withheld. interactions references drafts(id) with no ON DELETE, so it goes first.
async function reset() {
  await sql('delete from interactions');
  await sql('delete from ledger');
  await sql('delete from drafts');
  await sql('delete from campaigns');
  await sql('delete from addons');
  // After drafts, because `drafts.target_person` references people(id). Nothing in this suite
  // writes questions or leads, the two other tables that reference people.
  await sql('delete from people');
}

// A campaign with its two limits, which have no `soc` setter by decision (the Django admin is the
// campaign ops surface): the row is written the way that surface writes it.
const campaign = async (name, status = 'active', dailyCap = null, minGapMin = null) => (await sql(
  `insert into campaigns (name, purpose, status, daily_cap, min_gap_min)
   values ($1, $2, $3, $4, $5) returning id`,
  [name, 'pinning the campaign limits', status, dailyCap, minGapMin]))[0].id;

const limits = (campaignId, dailyCap, minGapMin) => sql(
  `update campaigns set daily_cap = $2, min_gap_min = $3 where id = $1`,
  [campaignId, dailyCap, minGapMin]);

// An approved draft, optionally in a campaign: filed the way the console can and then moved with
// SQL, because approving is the web surface's job (exactly as test/soc-campaign-lifecycle.test.mjs
// seeds it). `approvedAgo` backdates `approved_at`, the column the hand-out orders by and the
// column the balance trim ranks by.
async function approvedDraft(body, campaignId = null, approvedAgo = 0) {
  const args = ['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', body, '--note', body, '--status', 'waiting'];
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const r = await socOk(args);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(
    `update drafts set status = 'approved', approved_at = now() - make_interval(mins => $2) where id = $1`,
    [id, approvedAgo]);
  return id;
}

// A send REPORTED for the campaign — the only thing that moves either limit's figure. It goes
// through `soc sent`, the real reporting path, because that is what stamps `drafts.sent_at`, the one
// clock both limits read. `minutesAgo` backdates it, which is how a 24-hour window and a gap are
// exercised without sleeping for either.
async function sendIn(campaignId, body, minutesAgo = 0) {
  const id = await approvedDraft(body, campaignId);
  await socOk(['sent', String(id), '--url', `https://example.test/campaign-limits/${id}`]);
  if (minutesAgo > 0) {
    await sql(`update drafts set sent_at = now() - make_interval(mins => $2) where id = $1`, [id, minutesAgo]);
  }
  return id;
}

// The hand-out, as the add-on reads it: exit 0, nothing on stderr, stdout parsed as JSON.
async function handedOut(args = ['approved']) {
  const r = await socOk(args);
  const rows = JSON.parse(r.stdout);
  assert.ok(Array.isArray(rows), `soc ${args.join(' ')} must print a JSON array, got:\n${r.stdout}`);
  return rows;
}

// `drafts.id` is a bigserial, which node-postgres hands back as a STRING rather than a number, so
// the hand-out's `id` is a JSON string. The examples compare identities, not representations.
const ids = rows => rows.map(r => Number(r.id));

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — campaign limit checks skipped';

test('running the schema twice adds both campaign limits once, nullable, with no default and a non-negative CHECK, and leaves existing rows byte-identical',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `schema.sql` is the only way the schema changes and `soc migrate` applies the whole file, so
    // the two ALTERs must be safe on a database that already holds campaigns — the only guard
    // against the second migrate of the day being the one that breaks production.
    const id = await campaign('Migrate twice', 'active', 7, 15);
    const draftId = await approvedDraft('a draft that must survive a repeated migrate', id);
    const sentId = await sendIn(id, 'a send that must survive a repeated migrate');
    const before = {
      campaigns: await sql('select * from campaigns order by id'),
      drafts: await sql('select * from drafts where id in ($1,$2) order by id', [draftId, sentId]),
    };

    const again = await soc(['migrate']);
    assert.equal(again.code, 0, `the second soc migrate failed:\n${again.output}`);

    assert.deepEqual(await sql('select * from campaigns order by id'), before.campaigns,
      'a repeated migrate must leave every campaign exactly as it was, limits included');
    assert.deepEqual(await sql('select * from drafts where id in ($1,$2) order by id', [draftId, sentId]),
      before.drafts, 'a repeated migrate must leave every draft exactly as it was');

    // Both columns must be NULLABLE and carry NO default: that is what makes "no limit of this
    // kind" the reading for every campaign written before this slice, and what keeps the
    // operator's own numbers out of Scout until they type them.
    assert.deepEqual(await sql(`select column_name, is_nullable, data_type, column_default
                                  from information_schema.columns
                                 where table_name = 'campaigns' and column_name in ('daily_cap','min_gap_min')
                                 order by column_name`),
      [{ column_name: 'daily_cap', is_nullable: 'YES', data_type: 'integer', column_default: null },
       { column_name: 'min_gap_min', is_nullable: 'YES', data_type: 'integer', column_default: null }],
      'both limits must be nullable integers with no default');

    // The two CHECKs, once each: `ADD COLUMN IF NOT EXISTS` skips the whole clause on a repeated
    // migrate, so neither is added twice.
    const checks = (await sql(`select conname from pg_constraint
                                where conrelid = 'campaigns'::regclass and contype = 'c'
                                order by conname`)).map(r => r.conname);
    assert.deepEqual(checks.filter(n => n.includes('daily_cap')), ['campaigns_daily_cap_check'],
      'the cap must carry exactly one non-negative CHECK after two migrates');
    assert.deepEqual(checks.filter(n => n.includes('min_gap_min')), ['campaigns_min_gap_min_check'],
      'the gap must carry exactly one non-negative CHECK after two migrates');

    // The database's own refusal: a hand-written negative cannot be stored even where no form
    // validates it. This is the last line of defence behind `MinValueValidator(0)` in the admin.
    await assert.rejects(() => sql(`update campaigns set daily_cap = -1 where id = $1`, [id]),
      /campaigns_daily_cap_check/, 'a negative cap must be refused by the database');
    await assert.rejects(() => sql(`update campaigns set min_gap_min = -1 where id = $1`, [id]),
      /campaigns_min_gap_min_check/, 'a negative gap must be refused by the database');
  });

test('a cap hands out the BALANCE oldest approved first: 5 sends in 24 hours against a cap of 7 hand out the 2 oldest of 3',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The deliberate difference from the add-on gate, which withholds the whole queue once its cap
    // is spent. A campaign's rows are explicit, so Scout can hand out exactly what is left of the
    // day's allowance without guessing how many of them the add-on intends to send.
    await reset();
    const id = await campaign('Seven a day', 'active', 7);
    for (let n = 1; n <= 5; n++) await sendIn(id, `send ${n} of the day's allowance`);
    const oldest = await approvedDraft('approved first', id, 30);
    const middle = await approvedDraft('approved second', id, 20);
    const newest = await approvedDraft('approved third', id, 10);

    const out = await handedOut();
    assert.deepEqual(ids(out), [oldest, middle],
      '5 sends against a cap of 7 leave a balance of 2: the two OLDEST approved drafts, and no others');
    for (const row of out) {
      assert.equal(row.campaign_id, String(id), 'the handed-out row still names its campaign');
    }
    assert.ok(!ids(out).includes(newest), 'the newest approved draft is the one over the balance');
    assert.deepEqual((await sql(
      `select id::int as id, status from drafts where id in ($1,$2,$3) order by id`,
      [oldest, middle, newest])).map(r => r.status),
      ['approved', 'approved', 'approved'],
      'the trim is a hand-out decision only: all three drafts stay approved');
  });

test('a send 25 hours old is not counted against the cap, while one 23 hours old still is',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The window is ROLLING 24 hours on `drafts.sent_at`, the same clock as the add-on gate and bare
    // `soc pace`, so a cap releases again the next day without anyone editing the campaign. The
    // control is the same shape one hour nearer: 23 hours is inside the window and spends the cap.
    await reset();
    const stale = await campaign('Yesterday\'s sends', 'active', 1);
    const fresh = await campaign('Today\'s sends', 'active', 1);
    await sendIn(stale, 'a send 25 hours ago', 25 * 60);
    await sendIn(fresh, 'a send 23 hours ago', 23 * 60);
    const staleDraft = await approvedDraft('released by the passing day', stale);
    const freshDraft = await approvedDraft('still held by today\'s send', fresh);

    const out = ids(await handedOut());
    assert.deepEqual(out, [staleDraft],
      'a send outside the 24-hour window must not spend the cap; one inside it must');
    assert.ok(!out.includes(freshDraft), 'a send inside the window spends the cap');
  });

test('daily_cap 0 hands out nothing while NULL is no limit at all: a measured zero is not an absent one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // A nullable integer carries three states and all three are meant. `0` is the operator saying
    // "hand this campaign nothing" — with no send needed to trigger it — while NULL is "no limit of
    // this kind" and hands out the queue however many sends the campaign has made. Reading NULL as 0
    // would stop every campaign written before this slice; reading 0 as NULL would lift a
    // deliberate stop.
    await reset();
    const zero = await campaign('Capped at nothing', 'active', 0);
    const unlimited = await campaign('Never limited', 'active');
    const held = await approvedDraft('withheld from a campaign capped at zero', zero);
    const flowing = await approvedDraft('handed out because the campaign has no limit', unlimited);

    assert.deepEqual(ids(await handedOut()), [flowing],
      'only the unlimited campaign\'s draft may be handed out');
    assert.ok(!ids(await handedOut()).includes(held), 'a cap of zero must withhold at "sent 0"');
  });

test('the minimum gap never refuses a campaign that has not sent, refuses a send inside it, and allows a gap equal to the elapsed minutes',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The control that matters most: `max(sent_at)` is NULL for a campaign that has never sent, and
    // NULL must SKIP the gap check rather than read as "0 minutes ago" — otherwise setting a gap
    // would lock a brand-new campaign out of its first piece of work.
    await reset();
    const id = await campaign('Ten minutes between sends', 'active', null, 60);
    const first = await approvedDraft('the first work for a campaign with a gap and no sends', id);
    assert.deepEqual(ids(await handedOut()), [first],
      'a campaign that has never sent must not be refused by a gap');

    await sendIn(id, 'a send five minutes ago', 5);
    const waiting = await approvedDraft('work withheld inside the gap', id);
    assert.deepEqual(await handedOut(), [], 'a send inside the gap must withhold the campaign');

    // The boundary, read off the database's own figure rather than assumed: a gap EQUAL to the
    // elapsed minutes is allowed (`>=`), and one minute more is not. Taking the elapsed figure from
    // the same expression the gate uses keeps the example honest however long the run takes. Both
    // approved drafts are handed out at the boundary, because the gap is a fact about the CAMPAIGN
    // and not about any one of its drafts.
    const elapsed = (await sql(
      `select floor(extract(epoch from (now() - max(sent_at))) / 60)::int as m
         from drafts where status = 'sent' and campaign_id = $1`, [id]))[0].m;
    await limits(id, null, elapsed);
    assert.deepEqual(ids(await handedOut()), [first, waiting],
      `a gap equal to the elapsed minutes (${elapsed}) must be allowed`);

    await limits(id, null, elapsed + 60);
    assert.deepEqual(await handedOut(), [],
      `a gap of ${elapsed + 60} minutes, with ${elapsed} elapsed, must withhold`);
  });

test('the lifecycle still wins over the cap: a paused campaign under its cap hands out nothing',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The two gates compose and do not overlap. The limit is a ceiling on outreach that is RUNNING;
    // it is not a licence for outreach the operator paused. Both campaigns sit under their cap, so
    // any difference between them can only come from `status`.
    await reset();
    const paused = await campaign('Paused under its cap', 'paused', 10);
    const active = await campaign('Active under its cap', 'active', 10);
    const held = await approvedDraft('withheld by the pause, not by the cap', paused);
    const flowing = await approvedDraft('handed out: active and under its cap', active);

    const out = ids(await handedOut());
    assert.deepEqual(out, [flowing], 'only the active campaign\'s draft may be handed out');
    assert.ok(!out.includes(held), 'a paused campaign must be withheld even with a balance to spare');
  });

test('another campaign\'s sends never count against this one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The grouped subquery is keyed by `campaign_id`; joining the fleet's sends to every campaign
    // (the way a careless `left join` would) would spend one campaign's balance on another's work.
    await reset();
    const spent = await campaign('Spent elsewhere', 'active', 2);
    const untouched = await campaign('Nothing sent yet', 'active', 2);
    await sendIn(spent, 'a first send for the spent campaign');
    await sendIn(spent, 'a second send for the spent campaign');
    const held = await approvedDraft('withheld by its own two sends', spent);
    const first = await approvedDraft('handed out: this campaign has sent nothing', untouched);
    const second = await approvedDraft('and so is this one', untouched);

    const out = ids(await handedOut());
    assert.deepEqual(out, [first, second],
      'the untouched campaign\'s whole queue must be handed out');
    assert.ok(!out.includes(held), 'the spent campaign\'s draft must stay withheld');
  });

test('a draft naming NO campaign is never limited, even beside a campaign capped at zero',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `drafts.campaign_id` is nullable with no default, and every draft in the operator's own data
    // names no campaign. The `left join` leaves both limit columns NULL on such a row, so both
    // conditions hold: the same adoption arm that keeps the lifecycle gate from stopping the
    // pipeline keeps the limits from stopping it.
    await reset();
    await campaign('Capped at nothing, elsewhere', 'active', 0);
    const orphan = await approvedDraft('filed before campaigns existed');

    assert.deepEqual(ids(await handedOut()), [orphan],
      'a campaign-less draft must be handed out regardless of any campaign\'s limits');
    assert.equal((await sql('select campaign_id from drafts where id = $1', [orphan]))[0].campaign_id, null,
      'the pin is only meaningful while the draft really names no campaign');
  });

test('the balance is PER CAMPAIGN: an interleaved approval order hands each campaign its own allowance',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // The example that catches a dropped `partition by`. With the numbers running across every
    // campaign in one global order, Alpha's a1 takes number 1, Beta's b1 takes number 2 — over
    // Beta's cap of 1 — and Alpha's a3 takes number 4, over Alpha's cap of 3. The set comes back
    // two rows short, and ONLY an interleaved order shows it: the first per-campaign example above
    // happens to give the same answer either way.
    await reset();
    const alpha = await campaign('Alpha, three a day', 'active', 3);
    const beta = await campaign('Beta, one a day', 'active', 1);
    const a1 = await approvedDraft('alpha, approved first', alpha, 40);
    const b1 = await approvedDraft('beta, approved second', beta, 30);
    const a2 = await approvedDraft('alpha, approved third', alpha, 20);
    const a3 = await approvedDraft('alpha, approved fourth', alpha, 10);

    const out = ids(await handedOut());
    assert.deepEqual(out, [a1, b1, a2, a3],
      'each campaign must be trimmed against its OWN balance, in global approved_at order');
  });

test('a registered, unpaused, unlimited add-on is handed the same trimmed rows through --addon',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    // `--addon` either refuses the whole call (exit 3, nothing on stdout) or falls through to the
    // one statement above, so the campaign trim cannot differ between the two calls — but that is a
    // claim about how the command is built, and this is the assertion that keeps it true.
    await reset();
    const id = await campaign('Two a day, gated too', 'active', 2);
    await sendIn(id, 'the day\'s one send');
    const flowing = await approvedDraft('under the balance', id);
    const held = await approvedDraft('over the balance', id);
    await socOk(['addon', '--name', 'campaign-limits-runner', '--note', 'registered for the composition pin only']);

    const bare = await handedOut();
    const gated = await handedOut(['approved', '--addon', 'campaign-limits-runner']);
    assert.deepEqual(ids(bare), [flowing], 'premise: the bare call is trimmed by the campaign cap');
    assert.deepEqual(gated, bare, 'the add-on gate must hand out the same rows, keys and order');
    assert.ok(!ids(gated).includes(held), 'and must not release what the campaign cap withheld');
  });
