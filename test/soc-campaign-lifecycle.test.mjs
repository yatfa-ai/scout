// Pins the campaign lifecycle (`campaigns.status` in schema.sql) at the one place it is enforced:
// `bin/soc.mjs#commands.approved`, the only path that hands approved work to an add-on.
//
// What it is for. `campaigns.status` is CHECK-constrained to active/paused/done, is editable in the
// Django admin and is rendered in three operator surfaces — and until this slice NOTHING read it to
// decide anything. An operator who paused a campaign expected its outreach to stop; it did not. The
// hand-out selected every `approved` draft unconditionally, so a paused campaign's work was
// byte-indistinguishable from an active campaign's and the add-on sent it. Nothing guarded that in
// either direction: the suite was green on a tree with no enforcement at all, so no example
// asserted a paused campaign's work is withheld and none would have caught the clause being
// reverted later. These are the first examples of campaign-lifecycle enforcement.
//
// The same command is also the one place the hand-out's ROW is shaped — the only thing an add-on
// ever reads — so this file pins that too: the keys and their order, the target and campaign they
// carry, the nulls they fall back to, and the help line that documents them.
//
// Ten properties are pinned. The assertions are on ROWS, EXIT CODES and KEY NAMES rather than on
// the hand-out's prose — the withholding is silent to the caller by design, and a row is the only
// thing an add-on reads — with ONE exception: the help line's whole job is prose, so the
// help-line example asserts on the `approved` line's own words.
//
//   * the gate itself. `active` is handed out, `paused` and `done` are both withheld. Both
//     non-active states withhold — the conservative reading of the three-value lifecycle — so
//     `c.status <> 'done'` in place of `c.status = 'active'` is caught here.
//   * the adoption arm. `drafts.campaign_id` is nullable with no default by slice 1's adoption
//     decision, and today EVERY draft in the operator's own data names no campaign. The
//     `left join` and its `c.id is null` arm are therefore load-bearing, not defensive: an inner
//     join hands out nothing at all and stops the pipeline. This is the example that catches it.
//   * reversibility. Resuming a campaign returns its approved drafts to the hand-out with no other
//     write, and pausing withholds them again — the whole point of a lever. The draft row is
//     compared byte-for-byte across the round trip, because a gate that "fixed" a draft's status
//     on the way past would also pass a looser assertion.
//   * an empty queue is NOT a refusal. With every row withheld the command still exits 0 with a
//     JSON array, in contrast with the add-on gate immediately above it, which refuses the whole
//     call with exit 3 and nothing on stdout. A caller parsing stdout as JSON is unaffected, so
//     making the all-withheld case a `process.exit(3)` is caught here.
//   * the output contract. The keys are exactly
//     `id, network, kind, target_person, target_url, target_note, body, campaign_id` — in that
//     order, which is draft-column order — and the rows stay ordered by `approved_at`. This is
//     the compatibility pin for `scout-ext/lib/scout.mjs#listApproved`, which `JSON.parse`s this
//     output: adding a join is exactly the kind of change that leaks a column or loses an ORDER
//     BY, and widening the row is exactly the kind that drops one. A registered add-on is handed
//     the SAME rows through `--addon`, because the gate either refuses the whole call or falls
//     through to that one statement.
//   * the hand-out carries the target and the campaign. An add-on receives approved items "with
//     target, campaign, text and the limits that apply" (roadmap scout-97); target and campaign
//     are the three keys this slice adds, and their values are compared against the STORED row —
//     not against the values the test filed, which would pass a hand-out that read the wrong
//     column. `campaign_id` is asserted to be a string, because it is a bigserial like `id` and
//     node-postgres hands a bigserial back as a JSON string: an add-on comparing it compares
//     strings, exactly as it already does with `id`.
//   * the bare draft. `target_person`, `target_note` and `campaign_id` are all nullable, and a
//     draft filed without any of them is STILL handed out — the hand-out is not a filter on how
//     well-described a draft is — with the same eight keys present and the three as `null`, never
//     missing. One shape, not two. The draft row is compared byte-for-byte afterwards, because
//     this command is a read and a read that writes is a different command.
//   * the help line. `soc help`'s `approved` entry names every key of the row, so the contract is
//     discoverable without reading the source — the same split test/soc-add-campaign.test.mjs
//     draws between what a command stores and whether an operator can find the flag at all.
//   * reporting is never gated. `soc sent` for a withheld draft in a paused campaign still
//     succeeds and still writes the ledger and out-interaction rows: a send that already happened
//     in the world must stay recordable or the ledger silently loses it. The gate sits on the
//     hand-out path only — the same decision the add-on roadmap recorded (a paused add-on may
//     still report).
//   * the operator keeps seeing held work. `soc queue --status approved` is unchanged, so
//     enforcing the clause in `commands.queue` instead of `commands.approved` is caught here
//     (together with the gate example, which would then still hand the row to the add-on).
//
// Not pinned here, and stated rather than implied: the hand-out's ONE-statement cost. It is a
// property of the implementation's shape (a single select with one `left join` onto
// `campaigns(id)`, the primary key) rather than of any observable row or exit code, and every
// check available from this harness would either re-type the SQL — a pin on text that passes while
// bin/soc.mjs says something else — or read asynchronously-flushed planner statistics. It was
// measured with EXPLAIN and the statement log while this slice was built, and the figures are on
// the pull request; nothing here re-asserts them.
//
// The two existing compatibility pins need no change: test/soc-addon-registry.test.mjs and
// test/soc-add-status-guard.test.mjs both seed campaign-LESS drafts, which the `c.id is null` arm
// keeps handing out.
//
// Runner — built-in node:test, no extra dependency (the convention of
// test/soc-addon-registry.test.mjs and test/soc-failed-report.test.mjs). A real Postgres is
// needed for every example but the help line: the rest are claims about rows. This suite creates
// its own scratch database from schema.sql and drops it again. DSN search order:
// TEST_DATABASE_URL, then the usual local ones; with no live Postgres the row examples are
// skipped honestly.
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

const SCRATCH_DB = `scout_soc_campaign_lifecycle_test_${process.pid}`;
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
  // After drafts, because `drafts.target_person` references people(id): a draft filed with
  // --person cannot outlive its person. Nothing in this suite writes questions or leads, the two
  // other tables that reference people, so this is the whole dependency order.
  await sql('delete from people');
}

const campaign = async (name, status) => (await sql(
  `insert into campaigns (name, purpose, status) values ($1, $2, $3) returning id`,
  [name, 'pinning the lifecycle gate', status]))[0].id;

// An approved draft, optionally in a campaign and optionally describing its target: filed the way
// the console can and then moved with SQL, because approving is the web surface's job (exactly as
// test/soc-addon-registry.test.mjs and test/soc-sent-atomic.test.mjs seed it).
//
// `approvedAgo` backdates `approved_at`, the column the hand-out orders by, which is how the
// ordering is exercised without filing the drafts in that order. `target` carries the two
// `soc add` flags that describe WHO the draft is for: `person` -> --person, `note` -> --note.
// `note` defaults to the body, which is what every pre-existing example filed; pass `note: null`
// to file the draft with NO note at all (the flag is omitted, so `target_note` stays NULL), and
// pass a note that differs from the body to tell the two columns apart.
async function approvedDraft(body, campaignId = null, approvedAgo = 0, { person = null, note = body } = {}) {
  const args = ['add', '--network', 'linkedin', '--kind', 'comment',
    '--body', body, '--status', 'waiting'];
  if (note !== null) args.push('--note', note);
  if (person !== null) args.push('--person', person);
  if (campaignId !== null) args.push('--campaign', String(campaignId));
  const r = await socOk(args);
  const id = Number(JSON.parse(r.stdout).id);
  await sql(
    `update drafts set status = 'approved', approved_at = now() - make_interval(mins => $2) where id = $1`,
    [id, approvedAgo]);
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
// the hand-out's `id` is a JSON string. That is the existing output contract (unchanged by this
// slice), and the examples below compare identities, not representations.
const ids = rows => rows.map(r => Number(r.id));
const sorted = xs => [...xs].sort((a, b) => a - b);

// The handed-out row's keys, in the order `commands.approved` emits them — draft-column order.
// ONE constant, so the shape pin and the help-line pin cannot drift from each other, and so a
// ninth key added later is caught by BOTH examples rather than by whichever one was updated.
const HANDOUT_KEYS = ['id', 'network', 'kind', 'target_person', 'target_url', 'target_note',
  'body', 'campaign_id'];

// `soc help` needs no database: this DSN is never connected to, it only satisfies lib/db.mjs's
// loadEnv so the command can start. Same trick as test/soc-add-campaign.test.mjs.
const DUMMY_ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' };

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

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — campaign lifecycle checks skipped';

test('soc approved hands out an active campaign\'s draft and withholds a paused and a done one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const active = await campaign('December design partners', 'active');
    const paused = await campaign('Hiring, on hold', 'paused');
    const done = await campaign('Launch week, closed', 'done');

    const liveId = await approvedDraft('an active campaign still sends', active);
    const pausedId = await approvedDraft('a paused campaign must not send', paused);
    const doneId = await approvedDraft('a closed campaign must not send', done);

    // One hand-out read, three claims: the whole set is exactly the active campaign's draft, and
    // the two named absences say WHICH non-active state each is. Both non-active states withhold —
    // `c.status <> 'done'` in place of `c.status = 'active'` would hand the paused campaign's draft
    // out again, which is the state an operator actually acts on.
    const out = ids(await handedOut());
    assert.deepEqual(out, [liveId], 'only the active campaign\'s draft may be handed out');
    assert.ok(!out.includes(pausedId), 'a paused campaign\'s draft must be withheld');
    assert.ok(!out.includes(doneId), 'a done campaign\'s draft must be withheld');

    // Withholding is a hand-out decision only: not one drafts row is touched by it.
    assert.deepEqual(await sql(
      `select id::int as id, status from drafts where id in ($1,$2,$3) order by id`, [liveId, pausedId, doneId]),
      sorted([liveId, pausedId, doneId]).map(id => ({ id, status: 'approved' })),
      'the gate withholds rows from the hand-out and writes nothing: all three stay approved');
  });

test('an approved draft naming NO campaign is still handed out — the adoption pin, and every draft in the real data',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    // `drafts.campaign_id` is nullable with no default (schema.sql, slice 1's adoption decision),
    // and in the operator's own backup all 11 drafts name no campaign. With `join` instead of
    // `left join` — or with the `c.id is null` arm dropped — this hand-out returns NOTHING and the
    // pipeline stops. A paused campaign existing in the table must not change that either.
    await campaign('Something paused elsewhere', 'paused');
    const orphanId = await approvedDraft('filed before campaigns existed');

    assert.deepEqual(ids(await handedOut()), [orphanId],
      'a draft with campaign_id NULL must keep being handed out');
    assert.equal((await sql('select campaign_id from drafts where id = $1', [orphanId]))[0].campaign_id, null,
      'the pin is only meaningful while the draft really names no campaign');
  });

test('resuming a campaign returns its approved draft to the hand-out, pausing withholds it again, and nothing else is written',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const id = await campaign('A campaign that gets paused and resumed', 'active');
    const draftId = await approvedDraft('reversible by one column', id);
    const draftBefore = await sql('select * from drafts where id = $1', [draftId]);

    assert.deepEqual(ids(await handedOut()), [draftId], 'active: handed out');

    await sql(`update campaigns set status = 'paused' where id = $1`, [id]);
    assert.deepEqual(await handedOut(), [], 'paused: withheld');

    await sql(`update campaigns set status = 'active' where id = $1`, [id]);
    assert.deepEqual(ids(await handedOut()), [draftId],
      'resuming must return the draft to the hand-out, with no other write anywhere');

    await sql(`update campaigns set status = 'paused' where id = $1`, [id]);
    assert.deepEqual(await handedOut(), [], 'pausing again must withhold it again');

    // The lever is one column on campaigns: the draft itself comes out of the round trip
    // byte-identical, so nothing in the hand-out path "repairs" a withheld draft on the way past.
    assert.deepEqual(await sql('select * from drafts where id = $1', [draftId]), draftBefore,
      'the draft row must be byte-identical after pause/resume/pause');
    assert.deepEqual(await sql('select count(*)::int as n from ledger'), [{ n: 0 }],
      'withholding writes no ledger row');
    assert.deepEqual(await sql('select count(*)::int as n from interactions'), [{ n: 0 }],
      'withholding writes no interaction row');
  });

test('with every approved draft withheld the command still exits 0 with an empty JSON array — an empty queue, not a refusal',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const paused = await campaign('Everything is on hold', 'paused');
    await approvedDraft('withheld', paused);
    await approvedDraft('also withheld', paused);

    // Contrast the add-on gate immediately above this clause, which refuses the WHOLE call with
    // exit 3 and NOTHING on stdout. A caller that parses stdout as JSON must be able to read an
    // all-withheld hand-out as an empty queue, so making this a process.exit(3) is a regression.
    const r = await soc(['approved']);
    assert.equal(r.code, 0, `an all-withheld hand-out must exit 0, got ${r.code}:\n${r.output}`);
    assert.equal(r.stderr, '', `an empty queue is not a refusal: stderr must be empty, got:\n${r.stderr}`);
    assert.deepEqual(JSON.parse(r.stdout), [], 'an all-withheld hand-out is an empty JSON array');
  });

test('the handed-out row keys are exactly id, network, kind, target_person, target_url, target_note, body, campaign_id, still ordered by approved_at',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const active = await campaign('Ordering and shape', 'active');
    // Filed newest-first and backdated, so the output order can only come from `approved_at`.
    const newest = await approvedDraft('approved most recently', active, 0);
    const oldest = await approvedDraft('approved first', active, 120);
    const middle = await approvedDraft('approved in between', null, 60);

    const rows = await handedOut();
    assert.deepEqual(ids(rows), [oldest, middle, newest],
      'the hand-out must stay ordered by approved_at, oldest first, across the join');
    // scout-ext/lib/scout.mjs#listApproved JSON.parses this output: a leaked column (the join's
    // campaign columns, a prefixed key) or a missing one breaks the add-on.
    for (const row of rows) {
      assert.deepEqual(Object.keys(row), HANDOUT_KEYS,
        `the row shape is the add-on contract, got: ${JSON.stringify(Object.keys(row))}`);
    }

    // And the SAME rows through the add-on gate. `--addon` either refuses the whole call (exit 3,
    // nothing on stdout) or falls through to the one statement above, so the shape cannot differ
    // in today's code -- but that is a claim about how the command is built, and this is the
    // assertion that keeps it true: an add-on that names itself is handed the same eight keys.
    await socOk(['addon', '--name', 'handout-shape', '--note', 'registered for the shape pin only']);
    const gated = await handedOut(['approved', '--addon', 'handout-shape']);
    assert.deepEqual(gated, rows,
      'a registered, unpaused, unlimited add-on must be handed the same rows, keys and order as the bare call');
  });

test('a fully described draft is handed out with the person, the note and the campaign it was filed with',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const person = 'p-handout-target';
    await sql(`insert into people (id, name, network) values ($1, 'Ada Target', 'linkedin')`, [person]);
    const camp = await campaign('The hand-out carries the campaign', 'active');
    // A note that differs from the body, so a hand-out that read `body` into `target_note` --
    // or the other way round -- fails here instead of passing on two identical strings.
    const draftId = await approvedDraft('the text the add-on will send', camp, 0,
      { person, note: 'Ada asked about the approval queue under her own post' });

    const rows = await handedOut();
    assert.deepEqual(ids(rows), [draftId], 'an approved draft in an active campaign is handed out');
    assert.deepEqual(Object.keys(rows[0]), HANDOUT_KEYS,
      `every key is on the row, in draft-column order, got: ${JSON.stringify(Object.keys(rows[0]))}`);

    // Compared against the STORED row, not against the values filed above: a hand-out that read
    // the wrong column would still match the variables and only fail against the database.
    const stored = (await sql(
      `select target_person, target_note, campaign_id, body from drafts where id = $1`, [draftId]))[0];
    assert.equal(rows[0].target_person, stored.target_person,
      'target_person carries the people.id the draft addresses');
    assert.equal(rows[0].target_note, stored.target_note,
      'target_note carries the note filed with the draft, not the body');
    assert.equal(rows[0].campaign_id, stored.campaign_id,
      'campaign_id carries the campaign the draft was filed into');
    assert.equal(rows[0].body, stored.body, 'body still carries the text to send');

    assert.equal(typeof rows[0].campaign_id, 'string',
      'campaign_id is a bigserial, which node-postgres hands back as a JSON string like id');
  });

test('a draft filed with no person, no note and no campaign is handed out too: the same eight keys, the three as null, and the draft row untouched',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const draftId = await approvedDraft('filed bare', null, 0, { note: null });
    const before = (await sql('select * from drafts where id = $1', [draftId]))[0];
    assert.equal(before.target_person, null, 'the pin is only meaningful while the draft names no person');
    assert.equal(before.target_note, null, 'the pin is only meaningful while the draft carries no note');
    assert.equal(before.campaign_id, null, 'the pin is only meaningful while the draft names no campaign');

    const rows = await handedOut();
    assert.deepEqual(ids(rows), [draftId],
      'a bare draft is not withheld for being bare: the hand-out is not a filter on description');
    assert.deepEqual(Object.keys(rows[0]), HANDOUT_KEYS,
      'the same eight keys are on a bare row, so an add-on reads one shape and not two');
    assert.equal(rows[0].target_person, null, 'an unset person is null, never a missing key');
    assert.equal(rows[0].target_note, null, 'an unset note is null, never a missing key');
    assert.equal(rows[0].campaign_id, null, 'an unset campaign is null, never a missing key');

    // The hand-out is a READ. A read that repaired a sparse draft on the way past would be a
    // write nobody asked for, and it would make the gate above look like it had done something.
    assert.deepEqual(await sql('select * from drafts where id = $1', [draftId]), [before],
      'the draft row must be byte-identical after the hand-out');
  });

test('soc help names every key of the handed-out row on its approved line', () => {
  const r = spawnSync(process.execPath, [socPath], { env: DUMMY_ENV, timeout: 10_000 });
  assert.equal(r.status, 0, `soc help must exit 0, got ${r.status}:\n${r.stdout}${r.stderr}`);
  const line = r.stdout.toString().split('\n').find(l => l.trim().startsWith('approved '));
  assert.ok(line, 'help should carry an approved line');
  for (const key of HANDOUT_KEYS) {
    assert.ok(line.includes(key), `the approved help line should name "${key}": ${line}`);
  }
  // And in the emitted order: a help line that scrambled the keys would still name every one of
  // them, and would describe a row the command does not print.
  assert.ok(line.includes(HANDOUT_KEYS.join(', ')),
    `the approved help line should list the keys in emitted order: ${line}`);
});

test('soc sent still accepts a report for a withheld draft in a paused campaign, and still writes the ledger and out-interaction rows',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const paused = await campaign('Paused mid-flight', 'paused');
    const draftId = await approvedDraft('handed out before the pause, sent after it', paused);
    assert.deepEqual(await handedOut(), [], 'the draft is withheld from the hand-out');

    // A send that already happened in the world must stay recordable, or the ledger silently loses
    // it: the gate is on the hand-out path only. `soc failed` / `soc inbound` are untouched for the
    // same reason — the clause lives in commands.approved and nowhere else.
    const url = `https://example.test/paused/${draftId}`;
    const r = await socOk(['sent', String(draftId), '--url', url]);
    assert.equal(JSON.parse(r.stdout).status, 'sent', 'the report must be accepted');

    assert.deepEqual(await sql('select status, sent_url from drafts where id = $1', [draftId]),
      [{ status: 'sent', sent_url: url }], 'the draft must really be sent');
    assert.deepEqual(await sql('select url from ledger'), [{ url }],
      'the ledger row must be written for a paused campaign\'s send');
    assert.deepEqual(await sql(`select draft_id::int as draft_id, direction from interactions`),
      [{ draft_id: draftId, direction: 'out' }],
      'the out-interaction must be written for a paused campaign\'s send');
  });

test('soc queue --status approved is unchanged: work held back from the add-on stays visible to the operator',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    await reset();
    const active = await campaign('Visible and sending', 'active');
    const paused = await campaign('Visible and held', 'paused');
    const liveId = await approvedDraft('sending', active);
    const heldId = await approvedDraft('held', paused);

    // Enforcing the lifecycle in commands.queue instead of commands.approved would hide held work
    // from the only operator surface the console has, while the add-on still received it.
    assert.deepEqual(sorted(ids(await handedOut(['queue', '--status', 'approved']))),
      sorted([liveId, heldId]),
      'the queue must list every approved draft, held or not');
    assert.deepEqual(ids(await handedOut()), [liveId],
      'while the hand-out withholds the held one');
  });
