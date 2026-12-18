// Pins the APPROVAL GATE of web/server.mjs — the four draft POST routes in its `routes`
// table (/api/approve, /api/unapprove, /api/edit, /api/skip) and, at the bottom of this file,
// the two TEMPLATE routes (/api/template-approve, /api/template-unapprove, the `GET /api/state`
// `templates` and `campaigns` legs beside them). Each of them carries its
// own status precondition inside its SQL `where` clause, and that condition is the only
// enforcement point for the project's core rule, stated in the file's own header: the
// "send" button moves exactly ONE drafts row to approved, and publishing happens only
// for approved rows.
//
// Three properties are pinned here:
//
//   1. the per-route status precondition — approve only from `waiting`, unapprove only
//      from `approved`, edit and skip only from `waiting` or `approved`;
//   2. the no-change envelope — a refused write is NOT an error: `one()` returns null,
//      so the server answers HTTP 200 with { error: 'nothing changed (wrong
//      status)' }, and the row must be byte-for-byte unchanged;
//   3. exactly one row — the targeted draft changes and nothing else does: no sibling
//      row is swept along, and no row is inserted or deleted.
//
// Why here rather than relied upon: nothing in the database enforces any of this.
// drafts.status is a plain CHECK over the five legal values with no trigger and no
// transition constraint (schema.sql), so a dropped `and status = …` is silently legal
// SQL that changes what the operator's button does. The CLI's writes to drafts.status
// are already pinned (test/soc-add-status-guard.test.mjs, test/soc-revise-guard.test.mjs
// — whose header notes that "POST /api/edit … sits on a different surface"); this suite
// is that surface. test/web-server.test.mjs covers the same seven endpoints for
// transport only — registration, content type, the 404 envelope, the readBody parse
// contract — running against a dummy DSN where every POST is a 500 from pg, so no
// example there asserts what a route does to a row. None of that is re-pinned here.
//
// Runner — built-in node:test, no extra dependencies (the convention of every suite in
// this directory).
//
// The gate needs a real Postgres: a refusal on a stored status cannot be proved without
// a stored row, and "the row is untouched" is a claim about the row rather than about
// the response. DSN search order: TEST_DATABASE_URL, then the usual local ones; with no
// live Postgres these tests skip honestly, the convention of
// test/import-ledger.test.mjs and the two soc guard suites.
//
// One draft per status is seeded in before(), plus a second waiting draft used as the
// sibling that must not move. afterEach() restores every seeded row to its baseline, so
// the examples do not depend on each other's order. `approved` and `skipped` are set
// with SQL because the console has no command that produces them (approving is this
// surface's job); `sent` is reached the real way — SQL-approve, then `soc sent` — so the
// ledger and interactions rows a second send would duplicate genuinely exist.
//
// Run: npm test   (or: node --test test/)
import test, { before, after, afterEach } from 'node:test';
import assert from 'node:assert/strict';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import fs from 'node:fs';
import pg from 'pg';

const testDir = path.dirname(fileURLToPath(import.meta.url));
const repoRoot = path.join(testDir, '..');
const socPath = path.join(repoRoot, 'bin', 'soc.mjs');
const serverPath = path.join(repoRoot, 'web', 'server.mjs');

// The gate's own answer to a write its status precondition refused. Verbatim from
// web/server.mjs: a refusal is a 200, not an error status.
const NO_CHANGE_ENVELOPE = { error: 'nothing changed (wrong status)' };

const SCRATCH_DB = `scout_web_gate_test_${process.pid}`;
const CANDIDATE_DSN = [
  process.env.TEST_DATABASE_URL,
  'postgres://postgres:postgres@127.0.0.1:5432/postgres',
  'postgres://postgres@127.0.0.1:5432/postgres',
  'postgres:///postgres', // socket + peer authentication as the current user
].filter(Boolean);

let adminUrl = null;    // DSN we managed to connect through
let dbUrl = null;       // DSN of this run's scratch database
let adminClient = null; // kept open: create/drop the database
let child = null;       // the web server under test
let baseUrl = null;

const ids = {};         // status -> draft id, filled by before()
const tpl = {};         // template status -> template id, filled by before()
let tplBaseline = [];   // the seeded templates as before() left them
let baseline = [];      // the seeded rows as before() left them, restored after each test

const SENT_URL = 'https://linkedin.example/posts/sent-one';
const NEW_BODY = 'text rewritten by the operator';
const SKIP_REASON = 'not now - wrong tone';

// --- harness ----------------------------------------------------------------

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

const sql = async (text, params = []) => {
  const c = new pg.Client({ connectionString: dbUrl });
  try {
    await c.connect();
    return (await c.query(text, params)).rows;
  } finally {
    await c.end();
  }
};

// Run soc against the scratch database.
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

async function addDraft(status, body) {
  const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', body, '--status', status]);
  assert.equal(r.code, 0, `soc add failed:\n${r.output}`);
  return Number(JSON.parse(r.stdout).id);
}

// A template needs a campaign first (`templates.campaign_id` is NOT NULL). `soc template` can only
// create draft or waiting rows; `approved` is set with SQL, as for drafts.
async function seedCampaign(name) {
  const r = await soc(['campaign', '--name', name]);
  assert.equal(r.code, 0, `soc campaign failed:\n${r.output}`);
  return Number(JSON.parse(r.stdout).id);
}
async function seedTemplate(campaignId, name, status, body) {
  const r = await soc(['template', '--campaign', String(campaignId), '--name', name, '--network', 'linkedin',
    '--kind', 'dm', '--body', body, '--status', status]);
  assert.equal(r.code, 0, `soc template failed:\n${r.output}`);
  return Number(JSON.parse(r.stdout).id);
}

// Wait for the boot line «scout: http://127.0.0.1:<port>»; fail if the process dies
// first (EADDRINUSE, for instance) — the caller then retries once on another port.
// Copied from test/web-server.test.mjs, which pins the same server's transport.
function boot(port) {
  return new Promise((resolve, reject) => {
    const c = spawn(process.execPath, [serverPath], {
      env: { ...process.env, PORT: String(port), DATABASE_URL: dbUrl },
      stdio: ['ignore', 'pipe', 'pipe'],
    });
    let out = '';
    let settled = false;
    const fail = err => {
      if (settled) return;
      settled = true;
      c.kill();
      reject(err);
    };
    const timer = setTimeout(
      () => fail(new Error(`web/server.mjs printed no boot line within 10s:\n${out}`)),
      10_000,
    );
    c.stdout.on('data', d => {
      out += d;
      if (settled) return;
      if (out.includes(`http://127.0.0.1:${port}`)) {
        settled = true;
        clearTimeout(timer);
        resolve(c);
      }
    });
    c.stderr.on('data', d => { out += d; });
    c.on('exit', (code, signal) =>
      fail(new Error(`web/server.mjs exited before the boot line (code=${code}, signal=${signal}):\n${out}`)));
  });
}

// AbortSignal keeps every example finite: a route that never answers fails the test
// instead of hanging the suite.
const post = async (urlPath, body) => {
  const res = await fetch(`${baseUrl}${urlPath}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    signal: AbortSignal.timeout(5_000),
  });
  return { status: res.status, json: JSON.parse(await res.text()) };
};

// Every column the four routes can write, plus the ones a mutant could write by
// accident: a deep-equal over this shape is what "the row is untouched" means.
const DRAFT_COLUMNS = 'id, network, kind, status, body, approved_at, sent_at, sent_url, skip_reason';
const draft = async id => (await sql(`select ${DRAFT_COLUMNS} from drafts where id = $1`, [id]))[0];
const allDrafts = () => sql(`select ${DRAFT_COLUMNS} from drafts order by id`);
const TEMPLATE_COLUMNS = 'id, campaign_id, name, network, kind, status, body, approved_at';
const template = async id => (await sql(`select ${TEMPLATE_COLUMNS} from templates where id = $1`, [id]))[0];
const allTemplates = () => sql(`select ${TEMPLATE_COLUMNS} from templates order by id`);
const getState = async () => {
  const res = await fetch(`${baseUrl}/api/state`, { signal: AbortSignal.timeout(5_000) });
  assert.equal(res.status, 200);
  return JSON.parse(await res.text());
};
const ledgerCount = async () => Number((await sql('select count(*)::int as n from ledger'))[0].n);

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

  // `add` can only create draft or waiting rows.
  ids.waiting = await addDraft('waiting', 'awaiting approval');
  ids.sibling = await addDraft('waiting', 'the second, waiting its turn');
  ids.draft = await addDraft('draft', 'still writing');

  ids.approved = await addDraft('waiting', 'approved');
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [ids.approved]);

  ids.skipped = await addDraft('waiting', 'rejected');
  await sql(`update drafts set status = 'skipped', skip_reason = 'earlier reason' where id = $1`, [ids.skipped]);

  // The sent row is reached the real way, so its ledger and interactions rows exist.
  ids.sent = await addDraft('waiting', 'already sent');
  await sql(`update drafts set status = 'approved', approved_at = now() where id = $1`, [ids.sent]);
  const sent = await soc(['sent', String(ids.sent), '--url', SENT_URL]);
  assert.equal(sent.code, 0, `soc sent failed:\n${sent.output}`);

  baseline = await allDrafts();

  const camp = await seedCampaign('Gate Camp');
  tpl.waiting = await seedTemplate(camp, 'first', 'waiting', 'text one');
  tpl.sibling = await seedTemplate(camp, 'second', 'waiting', 'text two');
  tpl.draft = await seedTemplate(camp, 'third', 'draft', 'text three');
  tpl.approved = await seedTemplate(camp, 'fourth', 'waiting', 'text four');
  await sql(`update templates set status = 'approved', approved_at = now() where id = $1`, [tpl.approved]);
  tplBaseline = await allTemplates();

  let port = 40000 + Math.floor(Math.random() * 20000);
  for (let attempt = 1; attempt <= 2; attempt++) {
    try {
      child = await boot(port);
      break;
    } catch (e) {
      child = null;
      if (attempt === 2 || !String(e.message).includes('EADDRINUSE')) throw e;
      port += 1; // one retry on EADDRINUSE
    }
  }
  baseUrl = `http://127.0.0.1:${port}`;
});

// Put every seeded row back as before() left it, so the examples are order-independent.
afterEach(async () => {
  if (!dbUrl || baseline.length === 0) return;
  for (const row of tplBaseline) {
    await sql(`update templates set status = $2, approved_at = $3, body = $4 where id = $1`,
      [row.id, row.status, row.approved_at, row.body]);
  }
  for (const row of baseline) {
    await sql(
      `update drafts set status = $2, body = $3, approved_at = $4, sent_at = $5, sent_url = $6, skip_reason = $7
       where id = $1`,
      [row.id, row.status, row.body, row.approved_at, row.sent_at, row.sent_url, row.skip_reason],
    );
  }
});

after(async () => {
  child?.kill();
  if (!adminUrl) return;
  if (adminClient) {
    await adminClient.query(`drop database if exists ${SCRATCH_DB} with (force)`);
    await adminClient.end();
  }
});

const dbNeeded = 'no live local Postgres (set TEST_DATABASE_URL) — approval-gate checks skipped';

// --- the gate ---------------------------------------------------------------

// drafts.id is bigserial, and pg serializes bigint as a string, so the success envelope
// carries id as "1" rather than 1. The web UI consumes this value, so it is pinned as
// the string it actually is.
const succeeded = (res, id, status) => {
  assert.equal(res.status, 200, `expected the gate to answer 200, got ${res.status}: ${JSON.stringify(res.json)}`);
  assert.deepEqual(res.json, { id: String(id), status });
};

const refused = (res, where) => {
  assert.equal(res.status, 200, `${where}: a refused write is a 200, not an error status`);
  assert.deepEqual(res.json, NO_CHANGE_ENVELOPE, `${where}: the gate must answer its no-change envelope`);
};

test('approve moves a waiting draft to approved and stamps approved_at', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  const before = await draft(ids.waiting);
  assert.equal(before.status, 'waiting');
  assert.equal(before.approved_at, null);

  succeeded(await post('/api/approve', { id: ids.waiting }), ids.waiting, 'approved');

  const row = await draft(ids.waiting);
  assert.equal(row.status, 'approved');
  assert.ok(row.approved_at instanceof Date, `approved_at must be stamped, got ${row.approved_at}`);
  assert.equal(row.body, before.body, 'approving must not touch the text the operator approved');
});

test('approve refuses every status but waiting, answering the no-change envelope and leaving the row untouched',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    for (const status of ['draft', 'skipped', 'sent', 'approved']) {
      const id = ids[status];
      const before = await draft(id);
      assert.equal(before.status, status, `the seeded row should be ${status} before the probe`);

      refused(await post('/api/approve', { id }), `approve on ${status}`);
      assert.deepEqual(await draft(id), before, `approve on a ${status} draft must change no column`);
    }
  });

test('a sent draft cannot be re-approved through the gate, and soc sent still refuses it afterwards',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await draft(ids.sent);
    const ledgerBefore = await ledgerCount();
    assert.equal(before.status, 'sent');
    assert.equal(ledgerBefore, 1, 'the seeded send should have written exactly one ledger row');

    refused(await post('/api/approve', { id: ids.sent }), 'approve on sent');
    assert.deepEqual(await draft(ids.sent), before, 'the refused approve must not change the row');

    // The second send would need the row back in approved; the gate never puts it there.
    // A DIFFERENT url is a second send: refused. (The identical report is a retry and exits 0 with
    // `already: true`, writing nothing: test/soc-sent-retry.test.mjs.)
    const resend = await soc(['sent', String(ids.sent), '--url', SENT_URL + '-second']);
    assert.notEqual(resend.code, 0, 'soc sent must still refuse an already sent draft');
    assert.equal(await ledgerCount(), ledgerBefore,
      'no second ledger row may be produced from one approval');
  });

test('edit de-approves: the body is rewritten, the status returns to waiting and approved_at is cleared',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await draft(ids.approved);
    assert.ok(before.approved_at, 'the seeded row should be approved before the edit');

    succeeded(await post('/api/edit', { id: ids.approved, body: NEW_BODY }), ids.approved, 'waiting');

    const row = await draft(ids.approved);
    assert.equal(row.body, NEW_BODY);
    // The operator must not be able to approve text A and have text B sent.
    assert.equal(row.status, 'waiting', 'an edited approval must go back to the queue');
    assert.equal(row.approved_at, null, 'the old approval must not survive the edit');
  });

test('edit and skip both refuse a sent draft: the send record can be neither rewritten nor hidden',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await draft(ids.sent);

    refused(await post('/api/edit', { id: ids.sent, body: NEW_BODY }), 'edit on sent');
    assert.deepEqual(await draft(ids.sent), before, 'a refused edit must change no column');

    refused(await post('/api/skip', { id: ids.sent, reason: SKIP_REASON }), 'skip on sent');
    assert.deepEqual(await draft(ids.sent), before, 'a refused skip must change no column');
  });

test('unapprove returns an approved draft to waiting and refuses every other status',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    succeeded(await post('/api/unapprove', { id: ids.approved }), ids.approved, 'waiting');
    const row = await draft(ids.approved);
    assert.equal(row.status, 'waiting');
    assert.equal(row.approved_at, null, 'unapprove must clear the approval stamp');

    for (const status of ['draft', 'skipped', 'sent']) {
      const id = ids[status];
      const before = await draft(id);
      refused(await post('/api/unapprove', { id }), `unapprove on ${status}`);
      assert.deepEqual(await draft(id), before, `unapprove on a ${status} draft must change no column`);
    }
  });

test('skip hides a waiting draft and stores the reason it was given', { timeout: 60_000 }, async t => {
  if (!dbUrl) return t.skip(dbNeeded);
  succeeded(await post('/api/skip', { id: ids.waiting, reason: SKIP_REASON }), ids.waiting, 'skipped');
  const row = await draft(ids.waiting);
  assert.equal(row.status, 'skipped');
  assert.equal(row.skip_reason, SKIP_REASON, 'the reason the operator gave must be stored, not dropped');

  // Omitted reason is stored as null rather than as an empty string.
  succeeded(await post('/api/skip', { id: ids.sibling }), ids.sibling, 'skipped');
  assert.equal((await draft(ids.sibling)).skip_reason, null);
});

test('approve changes exactly one row: a sibling waiting draft is not swept along and no row is added or removed',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await allDrafts();
    assert.ok(before.length >= 2, 'the snapshot needs at least the target and its sibling');
    assert.equal(before.find(r => Number(r.id) === ids.sibling).status, 'waiting',
      'the sibling must be waiting too, so a mass approve would move it as well');

    succeeded(await post('/api/approve', { id: ids.waiting }), ids.waiting, 'approved');

    const snapshot = await allDrafts();
    assert.equal(snapshot.length, before.length, 'the approve must not insert or delete rows');
    assert.deepEqual(snapshot.map(r => String(r.id)), before.map(r => String(r.id)),
      'the set of drafts must be the same');

    for (const [i, row] of snapshot.entries()) {
      const was = before[i];
      if (Number(row.id) === ids.waiting) {
        assert.equal(row.status, 'approved');
        assert.ok(row.approved_at instanceof Date);
        continue;
      }
      assert.deepEqual(row, was, `draft ${row.id} must be untouched by an approve of draft ${ids.waiting}`);
    }
  });

// --- the template gate ------------------------------------------------------
//
// POST /api/template-approve and /api/template-unapprove are web-django/social/queue.py's
// approve_template / unapprove_template on the Node surface: one guarded UPDATE each, the
// precondition in the WHERE, the stamp the database's clock, a refusal the same no-change
// envelope. A `draft` template is not approvable (`soc template` can only create draft or waiting).

test('template-approve moves a waiting template to approved, stamps approved_at and answers the row',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const before = await template(tpl.waiting);
    assert.equal(before.status, 'waiting');
    assert.equal(before.approved_at, null);

    succeeded(await post('/api/template-approve', { id: tpl.waiting }), tpl.waiting, 'approved');

    const row = await template(tpl.waiting);
    assert.equal(row.status, 'approved');
    assert.ok(row.approved_at instanceof Date, `approved_at must be stamped, got ${row.approved_at}`);
    assert.equal(row.body, before.body, 'approving must not touch the approved text');
  });

test('template-approve refuses a draft and an already approved template: the no-change envelope, the row untouched',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    for (const status of ['draft', 'approved']) {
      const id = tpl[status];
      const before = await template(id);
      assert.equal(before.status, status);
      refused(await post('/api/template-approve', { id }), `template-approve on ${status}`);
      assert.deepEqual(await template(id), before, `template-approve on a ${status} template must change no column`);
    }
  });

test('template-approve changes exactly one row and creates no draft',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const templatesBefore = await allTemplates();
    const draftsBefore = await allDrafts();

    succeeded(await post('/api/template-approve', { id: tpl.waiting }), tpl.waiting, 'approved');

    const after = await allTemplates();
    assert.equal(after.length, templatesBefore.length);
    for (const [i, row] of after.entries()) {
      if (Number(row.id) === tpl.waiting) continue;
      assert.deepEqual(row, templatesBefore[i], `template ${row.id} must be untouched`);
    }
    assert.deepEqual(await allDrafts(), draftsBefore, 'approving a template must not touch drafts');
  });

test('template-unapprove returns an approved template to waiting, clears approved_at, and refuses draft and waiting',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    succeeded(await post('/api/template-unapprove', { id: tpl.approved }), tpl.approved, 'waiting');
    const row = await template(tpl.approved);
    assert.equal(row.status, 'waiting');
    assert.equal(row.approved_at, null, 'withdrawing must clear the approval stamp');

    for (const status of ['draft', 'waiting']) {
      const id = tpl[status];
      const before = await template(id);
      refused(await post('/api/template-unapprove', { id }), `template-unapprove on ${status}`);
      assert.deepEqual(await template(id), before, `template-unapprove on a ${status} template must change no column`);
    }
  });

test('GET /api/state lists the waiting and approved templates by id with the campaign label, and not a draft one',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const state = await getState();
    assert.deepEqual(state.templates.map(r => Number(r.id)),
      [tpl.waiting, tpl.sibling, tpl.approved].sort((a, b) => a - b));
    assert.ok(!state.templates.some(r => Number(r.id) === tpl.draft), 'a draft template must not be listed');
    for (const r of state.templates) {
      assert.equal(r.campaign_label, 'Gate Camp [active]', 'the label is Campaigns.__str__: name [status]');
    }
    const approved = state.templates.find(r => Number(r.id) === tpl.approved);
    assert.equal(approved.status, 'approved');
    assert.ok(approved.approved_at, 'the stamp rides the leg');
    const waiting = state.templates.find(r => Number(r.id) === tpl.waiting);
    assert.equal(waiting.body, 'text one');
  });

// The `campaigns` leg is CampaignsAdmin's own four figures per campaign, newest first. Seeded
// here (and removed in `finally`, so the draft-population examples above stay order-independent):
// a campaign with one draft in each of waiting x2 / approved / sent / skipped, and one with none.
test('GET /api/state lists each campaign with drafts / waiting / sent / skipped counts, newest first, and 0s for a campaign with no drafts',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const busy = await seedCampaign('Counted Camp');
    const empty = await seedCampaign('Empty Camp');
    const seeded = [];
    try {
      await sql(`update campaigns set created_at = now() + interval '1 day' where id = $1`, [empty]);
      for (const status of ['waiting', 'waiting', 'approved', 'sent', 'skipped']) {
        const r = await soc(['add', '--network', 'linkedin', '--kind', 'comment', '--body', `counted ${status}`,
          '--campaign', String(busy)]);
        assert.equal(r.code, 0, `soc add failed:\n${r.output}`);
        const id = Number(JSON.parse(r.stdout).id);
        seeded.push(id);
        if (status !== 'waiting') await sql(`update drafts set status = $2 where id = $1`, [id, status]);
      }
      const { campaigns } = await getState();
      const row = id => campaigns.find(c => Number(c.id) === id);
      assert.deepEqual(
        ['drafts_total', 'waiting_total', 'sent_total', 'skipped_total'].map(k => Number(row(busy)[k])),
        [5, 2, 1, 1], 'approved counts in drafts only');
      assert.deepEqual(
        ['drafts_total', 'waiting_total', 'sent_total', 'skipped_total'].map(k => Number(row(empty)[k])),
        [0, 0, 0, 0], 'a campaign with no drafts is a row of real zeros, not absent');
      assert.equal(row(busy).status, 'active');
      assert.equal(row(busy).purpose, null);
      const order = campaigns.map(c => Number(c.id));
      assert.ok(order.indexOf(empty) < order.indexOf(busy), 'newest created_at first');
    } finally {
      for (const id of seeded) await sql('delete from drafts where id = $1', [id]);
      await sql('delete from campaigns where id = any($1)', [[busy, empty]]);
    }
  });

// The same leg's three PEOPLE figures (`contacted` / `replied` / `needs_reply`, the admin's
// `people contacted` / `people replied` / `needs a reply`) are `soc progress()`'s `pp` lateral
// verbatim, attributed by PERSON. Each person below is one arm of the pinned definitions
// (web-django/social/admin.py `_contacted_in` / `_replied_in` / `_awaiting_reply_people`):
//   sent      — a sent draft of A, then a reply naming A                    -> contacted, replied, needs a reply
//   imported  — an out interaction naming A and no draft (imported history), then a reply naming
//               none, but a waiting draft is open for them (in B)           -> contacted, replied, NOT needs a reply
//   elsewhere — a sent draft of A, then a reply naming B only               -> contacted; replied nowhere in A
//   both      — a sent draft in A and in B, then a reply naming none        -> counted in both campaigns
//   answered  — a sent draft of A, a reply, then our later out message      -> contacted, replied, NOT needs a reply
//   drafted   — only a waiting draft of A                                   -> not contacted at all
// Z has nothing and must print real zeros.
test('GET /api/state carries each campaign\'s people contacted / replied / needs-a-reply by the pinned definitions',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const A = await seedCampaign('Peopled Camp');
    const B = await seedCampaign('Other Peopled Camp');
    const Z = await seedCampaign('Bare Camp');
    const pid = k => `pf-${process.pid}-${k}`;
    const people = ['sent', 'imported', 'elsewhere', 'both', 'answered', 'drafted'];
    const draftIds = [];
    const iid = (k, n) => `pfi-${process.pid}-${k}-${n}`;
    const draft = async (person, campaign, status) => {
      const [r] = await sql(
        `insert into drafts (network, kind, status, target_person, body, campaign_id, sent_at)
         values ('linkedin', 'comment', $1, $2, 'people figures', $3, case when $1 = 'sent' then now() end) returning id`,
        [status, pid(person), campaign]);
      draftIds.push(Number(r.id));
    };
    const interaction = (person, n, ts, direction, campaign) => sql(
      `insert into interactions (id, ts, network, direction, kind, person, campaign_id)
       values ($1, $2, 'linkedin', $3, 'comment', $4, $5)`,
      [iid(person, n), ts, direction, pid(person), campaign]);
    try {
      for (const k of people) {
        await sql(`insert into people (id, name, network) values ($1, $2, 'linkedin')`, [pid(k), `Person ${k}`]);
      }
      await draft('sent', A, 'sent');
      await interaction('sent', 1, '2026-02-01T10:00:00', 'in', A);

      await interaction('imported', 1, '2026-02-01T09:00:00', 'out', A);
      await interaction('imported', 2, '2026-02-01T10:00:00', 'in', null);
      await draft('imported', B, 'waiting');

      await draft('elsewhere', A, 'sent');
      await interaction('elsewhere', 1, '2026-02-01T10:00:00', 'in', B);

      await draft('both', A, 'sent');
      await draft('both', B, 'sent');
      await interaction('both', 1, '2026-02-01T10:00:00', 'in', null);

      await draft('answered', A, 'sent');
      await interaction('answered', 1, '2026-02-01T10:00:00', 'in', A);
      await interaction('answered', 2, '2026-02-01T11:00:00', 'out', A);

      await draft('drafted', A, 'waiting');

      const { campaigns } = await getState();
      const figures = id => {
        const r = campaigns.find(c => Number(c.id) === id);
        return ['contacted', 'replied', 'needs_reply'].map(k => Number(r[k]));
      };
      assert.deepEqual(figures(A), [5, 4, 3],
        'A: sent/imported/elsewhere/both/answered contacted; all but elsewhere replied; sent/elsewhere/both need a reply');
      assert.deepEqual(figures(B), [1, 1, 1],
        'B: only `both` was contacted there; `imported` has an open draft, not a sent one, and `elsewhere` was never contacted in B');
      assert.deepEqual(figures(Z), [0, 0, 0], 'a campaign with nothing is real zeros, not absent or null');
    } finally {
      await sql('delete from interactions where person = any($1)', [people.map(pid)]);
      await sql('delete from drafts where id = any($1)', [draftIds]);
      await sql('delete from people where id = any($1)', [people.map(pid)]);
      await sql('delete from campaigns where id = any($1)', [[A, B, Z]]);
    }
  });

// The same leg's PACE half (`daily_cap` / `ramp_days` / `cap_now` / `min_gap_min` / the send-window
// columns / `sent_24h` / `last_sent`, the admin's seven pace columns) is WAITING_SQL's own mirrored
// constants (PACE_SQL, EFFECTIVE_CAP_SQL) plus `max(sent_at)` over the sent drafts. Three campaigns:
//   ramped — 30 over 5 days, one send now and one 2.5 days ago: ramp day 3, so cap_now is
//            ceil(30*3/5) = 18 (the admin docstring's 6/12/18/24/30 ladder), sent_24h 1;
//   flat   — daily_cap 5, no ramp, no window: cap_now 5, no send window;
//   bare   — no policy at all: NULL markers, and a REAL 0 sent_24h (never null).
// ORACLE: `soc pace --campaign <id>` is the hand-out's own reporting path, so the ramped row's
// sent_24h / last_sent / cap_now must equal its sent_24h / last_sent_at / effective_cap.
test('GET /api/state carries each campaign\'s pace half, and the ramped row equals `soc pace --campaign`',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const html = fs.readFileSync(path.join(repoRoot, 'web', 'index.html'), 'utf8');
    const sendWindow = new Function(`${html.match(/^function sendWindow\(c\) \{[\s\S]*?^\}$/m)[0]}\nreturn sendWindow;`)();
    const ramped = await seedCampaign('Ramped Pace Camp');
    const flat = await seedCampaign('Flat Pace Camp');
    const bare = await seedCampaign('Bare Pace Camp');
    try {
      await sql(`update campaigns set daily_cap = 30, ramp_days = 5, min_gap_min = 60, send_tz = 'Europe/Berlin',
                   send_from_hour = 9, send_until_hour = 17, send_days = array['mon','tue','wed','thu','fri'] where id = $1`, [ramped]);
      await sql(`update campaigns set daily_cap = 5 where id = $1`, [flat]);
      for (const ago of ['0 hours', '60 hours']) {
        await sql(`insert into drafts (network, kind, status, body, campaign_id, sent_at)
                   values ('linkedin', 'comment', 'sent', 'pace figures', $1, now() - $2::interval)`, [ramped, ago]);
      }
      const { campaigns } = await getState();
      const row = id => campaigns.find(c => Number(c.id) === id);

      const r = row(ramped);
      assert.equal(Number(r.sent_24h), 1, 'only the send inside the last 24h counts');
      assert.equal(Number(r.cap_now), 18, 'ramp day 3 of 5 over 30');
      assert.equal(sendWindow(r), 'Europe/Berlin 09-17 mon-fri');
      assert.deepEqual([r.daily_cap, r.ramp_days, r.min_gap_min].map(Number), [30, 5, 60]);
      assert.ok(r.last_sent, 'last_sent is the newest sent draft');

      const f = row(flat);
      assert.equal(Number(f.cap_now), 5, 'no ramp: the cap itself');
      assert.equal(f.ramp_days, null);
      assert.equal(f.min_gap_min, null);
      assert.equal(sendWindow(f), '-');
      assert.equal(f.last_sent, null);

      const b = row(bare);
      assert.equal(Number(b.sent_24h), 0, 'a never-sent campaign is a real 0, not null');
      assert.equal(b.daily_cap, null);
      assert.equal(b.cap_now, null);
      assert.equal(b.last_sent, null);
      assert.equal(sendWindow(b), '-');

      const pace = await soc(['pace', '--campaign', String(ramped)]);
      assert.equal(pace.code, 0, `soc pace failed:\n${pace.output}`);
      const oracle = JSON.parse(pace.stdout);
      assert.equal(Number(r.sent_24h), Number(oracle.sent_24h));
      assert.equal(Number(r.cap_now), Number(oracle.effective_cap));
      assert.equal(new Date(r.last_sent).getTime(), new Date(oracle.last_sent_at).getTime());
    } finally {
      await sql('delete from drafts where campaign_id = any($1)', [[ramped, flat, bare]]);
      await sql('delete from campaigns where id = any($1)', [[ramped, flat, bare]]);
    }
  });

// The `people` leg carries the admin's three turn annotations (`last_direction`, `has_open_draft`,
// `last_sent_at`: `_last_direction` / `_has_open_draft` / `_last_sent_at`, web-django/social/admin.py),
// beside the interaction count and the pane's own ordering. Seeded states:
//   A — latest message inbound, no open draft                  -> needs a reply
//   B — latest message inbound, an open (waiting) draft        -> reply being written
//   C — latest message outbound, two sent drafts (one older)   -> waiting on them, last_sent_at = the newer
//   D — no interactions at all                                 -> no messages yet (and kept: LEFT join)
//   E — latest message outbound, no sent draft                 -> waiting on them, last_sent_at NULL
// The latest message is the TEXT sort `ts desc, id desc`: C's inbound row carries the LATER id but an
// EARLIER ts than its outbound one, so a sort on id (or a cast of ts) alone would call it A's state.
// ORACLE: the definitions `soc needs-reply` and `soc waiting-on-them` (test/soc-needs-reply.test.mjs,
// test/soc-waiting-on-them.test.mjs) pin — A is listed by the first and not B, C and E by the second
// and neither A nor B; `waiting-on-them`'s `last_sent_at` for C equals the leg's.
test('GET /api/state carries each person\'s last direction, open-draft flag and last sent, and agrees with `soc needs-reply` / `soc waiting-on-them`',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const pid = k => `tn-${process.pid}-${k}`;
    const iid = (k, n) => `tni-${process.pid}-${k}-${n}`;
    const people = ['A', 'B', 'C', 'D', 'E'];
    const draftIds = [];
    const draft = async (k, status, sentAgo) => {
      const [r] = await sql(
        `insert into drafts (network, kind, status, target_person, body, sent_at)
         values ('linkedin', 'comment', $1, $2, 'turn figures', case when $3::text is null then null else now() - $3::interval end) returning id`,
        [status, pid(k), sentAgo]);
      draftIds.push(Number(r.id));
    };
    const msg = (k, id, ts, direction) => sql(
      `insert into interactions (id, ts, network, direction, kind, person) values ($1, $2, 'linkedin', $3, 'comment', $4)`,
      [iid(k, id), ts, direction, pid(k)]);
    try {
      for (const k of people) {
        await sql(`insert into people (id, name, network) values ($1, $2, 'linkedin')`, [pid(k), `Person ${k}`]);
      }
      await msg('A', 1, '2026-02-01T09:00:00', 'out');
      await msg('A', 2, '2026-02-01T10:00:00', 'in');

      await msg('B', 1, '2026-02-01T10:00:00', 'in');
      await draft('B', 'waiting', null);

      await msg('C', 2, '2026-02-01T10:00:00', 'in');   // later id, EARLIER ts
      await msg('C', 1, '2026-02-01T11:00:00', 'out');
      await draft('C', 'sent', '10 days');
      await draft('C', 'sent', '2 days');
      await draft('C', 'skipped', null);

      await msg('E', 1, '2026-02-01T10:00:00', 'out');

      const { people: legPeople } = await getState();
      const row = k => legPeople.find(p => p.id === pid(k));
      const flags = k => [row(k).last_direction, row(k).has_open_draft];
      assert.deepEqual(flags('A'), ['in', false]);
      assert.deepEqual(flags('B'), ['in', true]);
      assert.deepEqual(flags('C'), ['out', false], 'latest is the text sort ts desc, id desc — not the highest id');
      assert.deepEqual(flags('D'), [null, false], 'a person with no messages is kept, with a NULL direction');
      assert.deepEqual(flags('E'), ['out', false]);
      assert.equal(Number(row('A').n), 2, 'the interaction count is untouched');
      assert.equal(Number(row('D').n), 0);

      // pg's timestamptz is microseconds and JS's Date is milliseconds, so compare to the oracle in the database.
      const [{ ms }] = await sql(
        `select (extract(epoch from max(sent_at)) * 1000)::bigint as ms from drafts where target_person = $1 and status = 'sent'`,
        [pid('C')]);
      assert.ok(Math.abs(new Date(row('C').last_sent_at).getTime() - Number(ms)) <= 1,
        'last_sent_at is max(sent_at): the newer of the two sent drafts');
      assert.ok(Date.now() - new Date(row('C').last_sent_at).getTime() < 3 * 86_400_000, 'the 2-day-old send, not the 10-day-old one');
      assert.equal(row('A').last_sent_at, null);
      assert.equal(row('E').last_sent_at, null, 'an out message with no sent draft has no last sent');
      assert.equal(row('D').last_sent_at, null);

      const needs = JSON.parse((await soc(['needs-reply', '--limit', '500'])).stdout).map(r => r.person ?? r.person_id ?? r.id);
      const waiting = JSON.parse((await soc(['waiting-on-them', '--limit', '500'])).stdout);
      const waitingIds = waiting.map(r => r.person ?? r.person_id ?? r.id);
      assert.ok(needs.includes(pid('A')), 'oracle: soc needs-reply lists A');
      assert.ok(!needs.includes(pid('B')) && !needs.includes(pid('C')) && !needs.includes(pid('E')));
      for (const k of ['C', 'E']) assert.ok(waitingIds.includes(pid(k)), `oracle: soc waiting-on-them lists ${k}`);
      for (const k of ['A', 'B', 'D']) assert.ok(!waitingIds.includes(pid(k)), `oracle: soc waiting-on-them omits ${k}`);
    } finally {
      await sql('delete from interactions where person = any($1)', [people.map(pid)]);
      await sql('delete from drafts where id = any($1)', [draftIds]);
      await sql('delete from people where id = any($1)', [people.map(pid)]);
    }
  });

// The `people` leg's `channels` key (the Node People pane's "Reached on" column): the person's
// distinct channels — `people.network` plus every `contact_points.channel`, in ANY status — as a
// text[] sorted by channel name, built in the leg's own statement (one row per person, no fan-out).
// Seeded:
//   P — network 'linkedin', an active `email` contact point, a bounced `x` one, and a second `email`
//       one (a duplicate channel)                        -> ['email', 'linkedin', 'x']
//   Q — network 'linkedin' with only the backfilled contact point on it -> ['linkedin']
//   R — network 'linkedin', one opted_out `reddit` point  -> ['linkedin', 'reddit']
test('GET /api/state carries each person\'s distinct channels (network plus every contact point, any status), sorted, one row per person',
  { timeout: 60_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const pid = k => `tc-${process.pid}-${k}`;
    const people = ['P', 'Q', 'R'];
    const point = (k, channel, address, status) => sql(
      `insert into contact_points (person, channel, address, status) values ($1, $2, $3, $4)`,
      [pid(k), channel, `${address}-${process.pid}`, status]);
    try {
      for (const k of people) {
        await sql(`insert into people (id, name, network) values ($1, $2, 'linkedin')`, [pid(k), `Person ${k}`]);
      }
      await point('P', 'email', 'p-one@example.test', 'active');
      await point('P', 'x', 'p-handle', 'bounced');
      await point('P', 'email', 'p-two@example.test', 'active');
      await point('Q', 'linkedin', 'q-profile', 'active');
      await point('R', 'reddit', 'r-handle', 'opted_out');

      const { people: legPeople } = await getState();
      const row = k => legPeople.find(p => p.id === pid(k));
      assert.deepEqual(row('P').channels, ['email', 'linkedin', 'x'],
        'distinct, sorted by name, the network included, a bounced contact point included');
      assert.deepEqual(row('Q').channels, ['linkedin'], 'the network and its own contact point are one entry');
      assert.deepEqual(row('R').channels, ['linkedin', 'reddit'], 'an opted_out contact point still says where the person is filed');
      assert.equal(legPeople.filter(p => people.some(k => p.id === pid(k))).length, 3, 'no fan-out: one row per person');
      const [{ n }] = await sql('select count(*) as n from people');
      assert.equal(legPeople.length, Number(n), 'the leg keeps every person');
    } finally {
      await sql('delete from contact_points where person = any($1)', [people.map(pid)]);
      await sql('delete from people where id = any($1)', [people.map(pid)]);
    }
  });

// The `people` leg's `has_own_contact_point` key (the Node People pane's "contact point" select): false
// exactly when NO contact point exists on the person's OWN network (`people.network`), any status
// counting as present — the rule of NoContactPointFilter and `soc people --no-contact-point`.
// Seeded (all network 'linkedin'):
//   A — an active own-network point                       -> true
//   B — a bounced own-network point                       -> true
//   C — a contact point on ANOTHER channel only (email)   -> false (a mutant dropping `cp.channel = p.network` reads true)
//   D — none at all                                       -> false
//   E — own-network point belonging to someone ELSE (A's address on a different person) -> false
//       (a mutant dropping `cp.person = p.id` reads true)
// Parity: the ids the leg flags false equal `soc people --no-contact-point --limit 500` on the same rows.
test('GET /api/state carries has_own_contact_point (own-network point of any status), and its false ids equal soc people --no-contact-point',
  { timeout: 90_000 }, async t => {
    if (!dbUrl) return t.skip(dbNeeded);
    const pid = k => `oc-${process.pid}-${k}`;
    const people = ['A', 'B', 'C', 'D', 'E'];
    const point = (k, channel, address, status) => sql(
      `insert into contact_points (person, channel, address, status) values ($1, $2, $3, $4)`,
      [pid(k), channel, `${address}-${process.pid}`, status]);
    try {
      for (const k of people) {
        await sql(`insert into people (id, name, network) values ($1, $2, 'linkedin')`, [pid(k), `Person ${k}`]);
      }
      await point('A', 'linkedin', 'a-profile', 'active');
      await point('B', 'linkedin', 'b-profile', 'bounced');
      await point('C', 'email', 'c@example.test', 'active');
      await point('E', 'email', 'e@example.test', 'active');

      const { people: legPeople } = await getState();
      const row = k => legPeople.find(p => p.id === pid(k));
      assert.equal(row('A').has_own_contact_point, true, 'an active own-network contact point counts');
      assert.equal(row('B').has_own_contact_point, true, 'a bounced own-network contact point still counts');
      assert.equal(row('C').has_own_contact_point, false, 'a contact point on another channel only is not an own-network one');
      assert.equal(row('D').has_own_contact_point, false, 'no contact point at all');
      assert.equal(row('E').has_own_contact_point, false, 'another person\'s own-network contact point is not this person\'s');
      assert.equal(legPeople.filter(p => people.some(k => p.id === pid(k))).length, 5, 'no fan-out: one row per person');

      const r = await soc(['people', '--no-contact-point', '--limit', '500']);
      assert.equal(r.code, 0, r.output);
      const socIds = JSON.parse(r.stdout).map(p => p.id).sort();
      const legIds = legPeople.filter(p => p.has_own_contact_point === false).map(p => p.id).sort();
      assert.deepEqual(legIds, socIds, 'the leg and soc people --no-contact-point list the same people');
      assert.ok(socIds.includes(pid('C')) && socIds.includes(pid('D')) && !socIds.includes(pid('A')), 'fixture sanity');
    } finally {
      await sql('delete from contact_points where person = any($1)', [people.map(pid)]);
      await sql('delete from people where id = any($1)', [people.map(pid)]);
    }
  });
