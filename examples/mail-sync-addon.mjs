#!/usr/bin/env node
// A teaching example, not a product: the mailbox half of the email channel run as ONE unattended
// pass, so a cron line keeps the base equal to the mailbox. It composes the pair docs/add-ons.md
// ("soc inbound --file") already names — `scout_mail sync --replies-out` writes the matched replies
// as `soc inbound --file` lines, `soc inbound --file` files them — and nothing more. Nothing here is
// installed or run by Scout, and it is never run from the web app: the operator's cron is the
// schedule, and each invocation is one pass (no loop, no sleep). docs/writing-an-add-on.md ("A third
// example: the mailbox loop") walks through it. Node built-ins only. Config is the environment:
//   SCOUT_DIR     this checkout: bin/soc.mjs lives here, and its mail/ joins the child's PYTHONPATH
//   ADDON_NAME    the name this add-on registered with: soc addon --name <ADDON_NAME>
//   MAIL_SENT     the journal `scout_mail send --sent-out` wrote (a JSON list); sync reads it whole each pass
//   MAIL_CURSOR   the UID cursor file sync keeps between passes; it must already exist (see below)
//   MAIL_REPLIES  where sync writes the matched replies and `soc inbound --file` reads them; a file
//                 of its own (scout_mail refuses a path shared with the journal, cursor or suppress file)
//   MAIL_SUPPRESS optional: the suppress file `send --suppress-file` skips on; it must exist (sync refuses a
//                 missing one, exit 3), `soc suppressed > file` makes it. It is given to sync as both
//                 --suppress-file and --suppress-out, so permanent bounces land in the file the next
//                 send honours; this add-on only prints the `soc bounced --file` hint, it never calls it
//   MAIL_PYTHON   optional: the interpreter, default python3
// The mailbox itself is configured the way scout_mail reads it: SCOUT_IMAP_* in the inherited
// environment (never in this file). DATABASE_URL is not read here either: `soc` takes it from the
// inherited environment or from Scout's own .env. One writer at a time: do not overlap two passes.
//
// The first pass is NOT this file's to start. Where sync begins reading a mailbox is a decision the
// operator makes once, by hand, and a cron line must not carry it (scout_mail refuses a run with no
// start). So a missing MAIL_CURSOR stops this add-on with the one command that creates it.
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const { SCOUT_DIR, ADDON_NAME, MAIL_SENT, MAIL_CURSOR, MAIL_REPLIES, MAIL_SUPPRESS } = process.env;
const MAIL_PYTHON = process.env.MAIL_PYTHON || 'python3';
for (const name of ['SCOUT_DIR', 'ADDON_NAME', 'MAIL_SENT', 'MAIL_CURSOR', 'MAIL_REPLIES'])
  if (!process.env[name]) { console.error(`required: ${name}`); process.exit(2); }

// 0. The cursor, before anything is spawned. A first pass needs a start that only a person can give.
if (!fs.existsSync(MAIL_CURSOR)) {
  console.error(`no cursor at ${MAIL_CURSOR}: the first pass is a hand-run that says where to start reading, e.g.\n` +
    `  PYTHONPATH=${path.join(SCOUT_DIR, 'mail')} ${MAIL_PYTHON} -m scout_mail sync --sent ${MAIL_SENT} --cursor-file ${MAIL_CURSOR} --since YYYY-MM-DD\n` +
    'after that file exists, this add-on takes it from there');
  process.exit(1);
}

// One call to `soc`, the only way this add-on talks to Scout (its output is parsed). The
// result is parsed; exit 3 is "not now" — well formed, and the state says no — printed and answered
// with null; any other non-zero exit is a failure that stops the run.
function soc(args) {
  const r = spawnSync(process.execPath, [path.join(SCOUT_DIR, 'bin', 'soc.mjs'), ...args],
    { encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 });
  if (r.status === 3) { console.error(`soc ${args[0]}: not now — ${r.stderr.trim()}`); return null; }
  if (r.status !== 0) throw new Error(`soc ${args.join(' ')} exited ${r.status}: ${r.stderr.trim()}`);
  return JSON.parse(r.stdout);
}

// 1. The contract version. `soc contract` needs no database and prints the integer this add-on was
//    written against; stop with a clear message before touching anything if Scout reports another.
const CONTRACT_VERSION = 1;
const scoutVersion = soc(['contract'])?.contract_version;
if (scoutVersion !== CONTRACT_VERSION) {
  console.error(`this add-on was written for add-on contract version ${CONTRACT_VERSION}, but Scout at ${SCOUT_DIR} reports ${scoutVersion}: not running`);
  process.exit(1);
}

// 2. One sync pass. scout_mail does the reading, the thread matching and the bookkeeping: it appends
//    the permanent bounces to the suppress file, writes the matched replies to MAIL_REPLIES (lines
//    already there are not added) and advances the cursor LAST, only when everything before it was
//    written. Any non-zero exit is relayed as it is — its exit table already says usage (2), refused
//    (3: bad file, no IMAP settings, UIDVALIDITY changed) or "report printed but a file was not
//    written, the cursor was NOT advanced, so a rerun finds the messages again" (4) — and `soc inbound`
//    is never reached.
const syncArgs = ['-m', 'scout_mail', 'sync', '--sent', MAIL_SENT, '--cursor-file', MAIL_CURSOR,
  ...(MAIL_SUPPRESS ? ['--suppress-file', MAIL_SUPPRESS, '--suppress-out', MAIL_SUPPRESS] : []),
  '--replies-out', MAIL_REPLIES];
const pythonPath = [path.join(SCOUT_DIR, 'mail'), process.env.PYTHONPATH].filter(Boolean).join(path.delimiter);
const sync = spawnSync(MAIL_PYTHON, syncArgs,
  { encoding: 'utf8', env: { ...process.env, PYTHONPATH: pythonPath }, maxBuffer: 64 * 1024 * 1024 });
if (sync.error) { console.error(`could not run ${MAIL_PYTHON}: ${sync.error.message}`); process.exit(1); }
if (sync.stderr) process.stderr.write(sync.stderr);   // sync's own notes, e.g. the messages it left out and why
if (sync.status !== 0) {
  if (sync.stdout) process.stdout.write(sync.stdout); // with exit 4 the report is the part that was produced
  console.error(`scout_mail sync exited ${sync.status}: nothing was filed`);
  process.exit(sync.status ?? 1);
}
const report = JSON.parse(sync.stdout);

// 3. File the replies. MAIL_REPLIES holds every reply sync ever wrote (the file only grows), so this
//    reads the whole file each pass: a reply filed by an earlier pass is `inserted: 0` now, and a
//    pass whose `soc inbound` failed is retried by the next one. `soc inbound --file` is all or
//    nothing: when it refuses the file (exit 3 — an unregistered add-on, a draft that does not exist
//    or was never reported sent) NOTHING is stored, so the run stops non-zero rather than looking done.
//    No file, or an empty one, is no reply and not an error. Reports are never gated by an add-on's
//    stops, so there is no pace or cap logic to owe here, unlike the outbox example.
const hasReplies = fs.existsSync(MAIL_REPLIES) && fs.readFileSync(MAIL_REPLIES, 'utf8').trim() !== '';
let filed = null;
if (hasReplies) {
  filed = soc(['inbound', '--file', MAIL_REPLIES, '--addon', ADDON_NAME]);
  if (filed === null) {
    console.error('the replies were refused: none of them was stored (see the message above)');
    process.exit(1);
  }
}

// 4. One summary line, and the one hint this add-on gives instead of acting on it: the bounces sync
//    appended to MAIL_SUPPRESS are recorded against the contact points by `soc bounced --file`, a
//    console command and not part of the add-on contract.
console.log(`mail sync: ${report.messages.length} new message(s), cursor after uid ${report.after_uid}; ` +
  (filed ? `${MAIL_REPLIES} filed — inserted: ${filed.inserted} of ${filed.count}` : 'no replies to file'));
if (MAIL_SUPPRESS && report.suppress.length)
  console.log(`${report.suppress.length} address(es) bounced for good and added to ${MAIL_SUPPRESS}; ` +
    `to mark their contact points: soc bounced --file ${MAIL_SUPPRESS}`);
