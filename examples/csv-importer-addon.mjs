#!/usr/bin/env node
// A teaching example, not a product: an IMPORTER add-on in one file. It reads a CSV of people and
// files them, their contact points and their posts with `soc person`, `soc contact` and `soc post`,
// each call naming this add-on with --addon. No network, no browser, no credential: the CSV is the
// whole source. Nothing here is installed or run by Scout; docs/writing-an-add-on.md ("A second
// example: an importer") walks through it. Node built-ins only, same header style as
// examples/outbox-addon.mjs. Config is the environment, and nothing else:
//   SCOUT_DIR    this checkout, where bin/soc.mjs lives
//   ADDON_NAME   the name this add-on registered with: soc addon --name <ADDON_NAME>
//   PEOPLE_CSV   the file to import. First line is a header naming the columns, in any order:
//                  id, network              required on every row
//                  name                     the person's name; blank = file no person, only the row's
//                                           contact/post, which then go to a person that must already exist
//                  channel, address         both present = one contact point (soc contact)
//                  post_url, post_text      a url present = one post (soc post); the text is optional
// DATABASE_URL is not read here: `soc` takes it from the inherited environment or from Scout's own
// .env. Neither belongs in an add-on's repository. All sample data for this example is synthetic.
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import path from 'node:path';

const { SCOUT_DIR, ADDON_NAME, PEOPLE_CSV } = process.env;
for (const name of ['SCOUT_DIR', 'ADDON_NAME', 'PEOPLE_CSV'])
  if (!process.env[name]) { console.error(`required: ${name}`); process.exit(2); }

// One call to `soc`, the only way an add-on talks to Scout. Exit 3 is "row refused": well formed, and
// the state says no (an unknown person, an address that belongs to someone else). It is returned as
// { refused } so the caller reports it and carries on with the next row. Any other non-zero exit —
// a usage error (2), a lost database — is a failure that stops the run. Exit 0 is { value }: the
// parsed JSON, or the bare text for a command like `soc person`, which prints `ok`.
function soc(args) {
  const r = spawnSync(process.execPath, [path.join(SCOUT_DIR, 'bin', 'soc.mjs'), ...args],
    { encoding: 'utf8', maxBuffer: 16 * 1024 * 1024 });
  if (r.status === 3) return { refused: r.stderr.trim() };
  if (r.status !== 0) throw new Error(`soc ${args.join(' ')} exited ${r.status}: ${r.stderr.trim()}`);
  try { return { value: JSON.parse(r.stdout) }; } catch { return { value: r.stdout.trim() }; }
}

// 0. The contract version, as the sender example does: `soc contract` needs no database. The importer
//    commands are not among the contract's eight, so the version does not move when they change —
//    this check guards the commands the version DOES cover, and fails early on a wrong SCOUT_DIR.
const CONTRACT_VERSION = 1;
const scoutVersion = soc(['contract']).value.contract_version;
if (scoutVersion !== CONTRACT_VERSION) {
  console.error(`this add-on was written for add-on contract version ${CONTRACT_VERSION}, but Scout at ${SCOUT_DIR} reports ${scoutVersion}: not running`);
  process.exit(1);
}

// 1. Register first. An unregistered --addon is exit 3 on every importer command, which this program
//    would read as "row refused" for every row: so ask once, up front, and stop with the reason.
//    A PAUSED add-on is fine: the registry's stop sits on the hand-out alone, and filing is not work
//    going out.
if (!soc(['addons']).value.some(a => a.name === ADDON_NAME)) {
  console.error(`add-on "${ADDON_NAME}" is not registered: run soc addon --name "${ADDON_NAME}" first`);
  process.exit(1);
}

// 2. Read the CSV the way another program wrote it: a spreadsheet saves a leading UTF-8 byte-order
//    mark and CRLF line endings, and a quoted field may hold commas, quotes ("") and newlines. The
//    BOM is dropped before parsing (otherwise it becomes part of the first header name) and a record
//    ends at a CRLF, LF or CR outside quotes (otherwise every last field keeps a stray \r).
function parseCsv(text) {
  const records = [];
  let record = [], field = '', quoted = false;
  const endField = () => { record.push(field); field = ''; };
  const endRecord = () => { endField(); if (record.some(f => f.trim() !== '')) records.push(record); record = []; };
  for (let i = 0; i < text.length; i++) {
    const c = text[i];
    if (quoted) {
      if (c === '"' && text[i + 1] === '"') { field += '"'; i++; }
      else if (c === '"') quoted = false;
      else field += c;
    } else if (c === '"') quoted = true;
    else if (c === ',') endField();
    else if (c === '\n' || c === '\r') { if (c === '\r' && text[i + 1] === '\n') i++; endRecord(); }
    else field += c;
  }
  endRecord();
  return records;
}
const [header, ...body] = parseCsv(fs.readFileSync(PEOPLE_CSV, 'utf8').replace(/^\uFEFF/, ''));
if (!header) { console.error(`${PEOPLE_CSV}: the file is empty`); process.exit(2); }
const cols = header.map(h => h.trim().toLowerCase());
for (const need of ['id', 'network'])
  if (!cols.includes(need)) { console.error(`${PEOPLE_CSV}: the header must name the column "${need}"`); process.exit(2); }
const rows = body.map(r => Object.fromEntries(cols.map((c, i) => [c, (r[i] ?? '').trim()])));

// 3. File each row. Every call carries --addon, so every row this run touches is attributed.
//    The person call also carries --attr source=<file name>, and that is not decoration: `soc person`
//    resets an EXISTING person's status to `watching` on a bare re-run (no --status given, nothing
//    else to say about them). Giving any --attr (or a research flag) leaves the stored status alone,
//    so a person an operator already moved to `contacted` stays `contacted` when this file is
//    imported again. The attribute also records where the person came from.
const source = path.basename(PEOPLE_CSV);
const done = { people: 0, contacts: { inserted: 0, existing: 0 }, posts: { inserted: 0, existing: 0 }, refused: 0 };
const refuse = (what, why) => { done.refused++; console.error(`row ${what} refused: ${why}`); };

for (const [n, row] of rows.entries()) {
  const label = `${n + 1} (${row.id || 'no id'})`;
  if (!row.id || !row.network) { refuse(label, 'id and network are required on every row'); continue; }

  if (row.name) {
    const p = soc(['person', '--id', row.id, '--name', row.name, '--network', row.network,
      '--attr', `source=${source}`, '--addon', ADDON_NAME]);
    if (p.refused) { refuse(label, p.refused); continue; }
    done.people++;
  }

  // `soc contact` upserts on (channel, lower(address)) and prints {id, inserted}: the same address
  // again is `inserted: false`, not a second row. An address held by another person is exit 3.
  if (row.channel && row.address) {
    const c = soc(['contact', '--person', row.id, '--channel', row.channel, '--address', row.address, '--addon', ADDON_NAME]);
    if (c.refused) refuse(label, c.refused);
    else done.contacts[c.value.inserted ? 'inserted' : 'existing']++;
  }

  // `soc post` upserts by url and prints {id, url, inserted}. An unknown person is exit 3 (a row
  // with no name filed none), and so is a url already stored under another person or kind.
  if (row.post_url) {
    const args = ['post', '--person', row.id, '--url', row.post_url, '--kind', 'post', '--addon', ADDON_NAME];
    if (row.post_text) args.push('--text', row.post_text);
    const p = soc(args);
    if (p.refused) refuse(label, p.refused);
    else done.posts[p.value.inserted ? 'inserted' : 'existing']++;
  }
}

console.log(JSON.stringify(done));
