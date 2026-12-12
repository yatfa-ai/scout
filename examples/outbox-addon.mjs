#!/usr/bin/env node
// A teaching example, not a product: the whole add-on cycle in one file, with a folder for its
// channel — OUTBOX_DIR gets one file per approved text instead of a post on a network, so the cycle
// runs with no network, no browser and no credential. Nothing here is installed or run by Scout;
// docs/writing-an-add-on.md walks through it line by line. Node built-ins only. Config is the
// environment, and nothing else:
//   SCOUT_DIR    this checkout, where bin/soc.mjs lives
//   ADDON_NAME   the name this add-on registered with: soc addon --name <ADDON_NAME>
//   OUTBOX_DIR   where the approved texts are written
//   REPLIES_CSV  replies to bring back: network,person,url,ts,draft,text — one per line, no header;
//                draft is the id of the draft the reply answers, or empty when it answers none
// DATABASE_URL is not read here: `soc` takes it from the inherited environment or from Scout's own
// .env. Neither belongs in an add-on's repository.
import { spawnSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import fs from 'node:fs';
import path from 'node:path';

const { SCOUT_DIR, ADDON_NAME, OUTBOX_DIR, REPLIES_CSV } = process.env;
for (const name of ['SCOUT_DIR', 'ADDON_NAME', 'OUTBOX_DIR', 'REPLIES_CSV'])
  if (!process.env[name]) { console.error(`required: ${name}`); process.exit(2); }

// One call to `soc`, the only way an add-on talks to Scout (`input`, when given, is its stdin). The result is parsed; exit 3 is "not
// now" — well formed, and the state says no — printed and answered with null; any other non-zero
// exit is a failure that stops the run. --addon names this add-on on every call.
function soc(args, input) {
  const r = spawnSync(process.execPath, [path.join(SCOUT_DIR, 'bin', 'soc.mjs'), ...args],
    { encoding: 'utf8', input, maxBuffer: 16 * 1024 * 1024 }); // the hand-out has no LIMIT; Node's default is 1 MiB
  if (r.status === 3) { console.error(`soc ${args[0]}: not now — ${r.stderr.trim()}`); return null; }
  if (r.status !== 0) throw new Error(`soc ${args.join(' ')} exited ${r.status}: ${r.stderr.trim()}`);
  return JSON.parse(r.stdout);
}

// 0. The contract version. `soc contract` needs no database and prints the integer this add-on was
//    written against; a Scout that reports another one may mean a changed output or refusal, so stop
//    with a clear message before touching the queue (docs/add-ons.md, "What the version number is").
const CONTRACT_VERSION = 1;
const scoutVersion = soc(['contract']).contract_version;
if (scoutVersion !== CONTRACT_VERSION) {
  console.error(`this add-on was written for add-on contract version ${CONTRACT_VERSION}, but Scout at ${SCOUT_DIR} reports ${scoutVersion}: not running`);
  process.exit(1);
}

// 1. The hand-out. --addon makes the registry apply, and its refusal (exit 3) is "not now": paused,
//    at the daily cap, inside the minimum gap. Printed, and the run ends at 0 with nothing written.
const rows = soc(['approved', '--addon', ADDON_NAME]);
if (rows === null) process.exit(0);

// 1b. Bound the batch. The registry checks the cap and the gap once, when it hands rows out, so the
//     hand-out can be longer than what the operator allows. Take what the add-on's own limits leave:
//     no daily cap -> no bound; else the cap less the sends already in the last 24 hours. A gap
//     cannot be honoured between two sends of one loop, so when one is set the run takes one row and
//     the next run takes the next. Rows not taken stay `approved` and nothing is reported for them.
const limits = soc(['addons']).find(a => a.name === ADDON_NAME);
const pace = soc(['pace', '--addon', ADDON_NAME]);
let bound = limits.daily_cap === null ? Infinity : Math.max(0, limits.daily_cap - pace.sent_24h);
if (limits.min_gap_min > 0) bound = Math.min(bound, 1);

// 2. Act, then report, one draft at a time. The hand-out is a read, not a lease: nothing is
//    reserved, so read the draft again right before acting and skip one no longer `approved`.
for (const row of rows.slice(0, bound)) {
  if (soc(['show', row.id])?.status !== 'approved') continue;
  const file = path.join(OUTBOX_DIR, `${row.id}.txt`);
  try {
    fs.mkdirSync(OUTBOX_DIR, { recursive: true });
    fs.writeFileSync(file, `${row.body}\n`);
  } catch (e) {
    // The attempt did not go out, so the draft goes back to the approver with the reason. A
    // message that DID go out is `soc sent`, never this.
    soc(['failed', row.id, '--reason', String(e.message).slice(0, 200), '--addon', ADDON_NAME]);
    continue;
  }
  soc(['sent', row.id, '--url', `file://${path.resolve(file)}`, '--addon', ADDON_NAME]);
}

// 3. Replies, in ONE call: every CSV line becomes a line of JSONL for `soc inbound --file -`, one
//    process and one transaction for all of them (a call per reply costs a process start and a
//    connection each, and a crash leaves a stored prefix). --id is this add-on's own key, derived from
//    the CSV line after CRLF endings and a leading BOM are dropped, so the same CSV read twice stores
//    one reply (the receipt then says `inserted: 0`). The text is the last field and may contain commas.
//    A non-empty draft column is passed as the line's `draft`, which Scout resolves to the out-interaction
//    `soc sent` minted, so the reply is threaded; an empty one omits the key. `soc inbound` is
//    all-or-nothing: when it refuses the batch (exit 3 — an unregistered add-on, or a draft that does not
//    exist or was never reported sent) NOTHING is stored, so the run stops non-zero rather than looking done.
const lines = fs.readFileSync(REPLIES_CSV, 'utf8').replace(/^\uFEFF/, '').split(/\r?\n/).filter(l => l.trim());
const jsonl = lines.map(line => {
  const [network, person, url, ts, draft, ...text] = line.split(',');
  const id = `${ADDON_NAME}-${createHash('sha256').update(line).digest('hex').slice(0, 12)}`;
  return JSON.stringify({ network, person, url, ts, ...(draft?.trim() ? { draft: draft.trim() } : {}), text: text.join(','), id });
}).map(l => `${l}\n`).join('');
if (jsonl && soc(['inbound', '--file', '-', '--addon', ADDON_NAME], jsonl) === null) {
  console.error('the replies were refused: none of them was stored (see the message above)');
  process.exit(1);
}
