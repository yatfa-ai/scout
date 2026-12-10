// Pins docs/add-ons.md — the add-on contract's reference description, "version 1" — to the thing it
// describes: `soc help`, printed by bin/soc.mjs.
//
// What it is for. Until that document existed the contract existed only in comment blocks inside
// bin/soc.mjs, and README's "Extending Scout" told an add-on to read approved drafts from the
// database — the one path that bypasses every stop. A document is prose, and prose drifts: a
// command renamed in the help text, a hand-out key added or reordered, and the reference an
// add-on author reads describes a console that no longer exists while every test stays green.
// So the two parts of the document that are exact — WHICH commands make up the contract and WHICH
// keys a handed-out row carries — are read back and compared with the console itself.
//
// Two properties, both read off `soc help`:
//   * every command of the document's command table — the one between the `contract:commands`
//     markers — starts a line of `soc help`. Renaming a help line (`failed <id>` to something
//     else), or naming a command in the document that the console does not have, fails here.
//   * the keys of the document's hand-out table — between the `contract:handout-keys` markers —
//     equal, in order, the keys `soc help`'s `approved` line names. Reordering two keys on that
//     line, or adding a key to the document that the row does not carry (`facts`), fails here.
//
// The chain, and why this file stops where it does. test/soc-campaign-lifecycle.test.mjs already
// pins `soc help`'s `approved` line to the rows `soc approved` really prints (its HANDOUT_KEYS), so
// this file pins the document to that same line and no further: the printed row, then the help,
// then the document. Two hops rather than one, because the help line is the one place both a human
// and this test can read the keys without a database.
//
// Not pinned here, and stated rather than implied: the rest of the document — what withholds work,
// the exit codes, what is not promised. Those are claims about rows and exit codes, and the suites
// that need a database already hold them (test/soc-addon-registry.test.mjs,
// test/soc-campaign-lifecycle.test.mjs, test/soc-campaign-limits.test.mjs,
// test/soc-failed-report.test.mjs, test/soc-inbound-idempotent.test.mjs). Re-typing them here as
// text pins would pass while bin/soc.mjs said something else.
//
// Runner — built-in node:test, no extra dependency (the convention of test/soc-cli.test.mjs). NO
// DATABASE: `soc help` prints before any query, so the only requirement is a DATABASE_URL for
// lib/db.mjs#loadEnv — a dummy value, which env wins over a developer's .env and which is never
// connected to. Nothing here is skipped for want of a Postgres.
//
// Run: npm test   (or: node --test test/addon-contract-doc.test.mjs)
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs';
import { fileURLToPath } from 'node:url';

const SOC = fileURLToPath(new URL('../bin/soc.mjs', import.meta.url));
const DOC = fileURLToPath(new URL('../docs/add-ons.md', import.meta.url));
// `soc help` needs no database. The dummy URL only satisfies lib/db.mjs#loadEnv so the command
// can start; it is never connected to, and env wins over a developer's .env either way.
const ENV = { ...process.env, DATABASE_URL: 'postgres://dummy@127.0.0.1/dummy' };

function readDoc() {
  assert.ok(fs.existsSync(DOC), 'docs/add-ons.md should exist: it is the add-on contract\'s reference');
  return fs.readFileSync(DOC, 'utf8');
}

// The text between `<!-- contract:<name> -->` and its closing marker. Exactly one block of each
// kind: a second one would be unchecked drift, and a missing one must fail here rather than let
// the examples below pass on an empty list.
function block(doc, name) {
  const open = `<!-- contract:${name} -->`;
  const close = `<!-- /contract:${name} -->`;
  const from = doc.indexOf(open);
  assert.ok(from >= 0, `docs/add-ons.md should carry a ${open} block`);
  assert.equal(doc.indexOf(open, from + open.length), -1,
    `docs/add-ons.md should carry exactly one ${open} block`);
  const to = doc.indexOf(close, from);
  assert.ok(to >= 0, `the ${open} block in docs/add-ons.md should be closed by ${close}`);
  return doc.slice(from + open.length, to);
}

// `soc help`, one entry per line and trimmed. Every entry but the first line (the `soc <command>`
// heading) is `<command> [flags]   <synopsis>`.
function helpLines() {
  const r = spawnSync(process.execPath, [SOC, 'help'], { env: ENV, timeout: 10_000, encoding: 'utf8' });
  assert.equal(r.status, 0, `soc help must exit 0, got ${r.status}:\n${r.stdout}${r.stderr}`);
  assert.equal(r.stderr, '', `soc help prints nothing on stderr, got:\n${r.stderr}`);
  return r.stdout.split('\n').map(line => line.trim());
}

test('every command named in the add-on contract doc\'s contract:commands block starts a line of soc help', () => {
  // The command table's first cells read `soc <command> [flags]`; the command is the one word
  // after `soc `, up to a space or the closing backtick (`soc addons` has no flags).
  const commands = block(readDoc(), 'commands').split('\n')
    .map(line => /^\|\s*`soc ([a-z]+)(?=[\s`])/.exec(line))
    .filter(Boolean)
    .map(match => match[1]);
  assert.ok(commands.length > 0,
    'the contract:commands block should hold a table whose first cells name `soc <command>`');
  assert.equal(new Set(commands).size, commands.length,
    `the contract:commands block should name each command once, got: ${commands.join(', ')}`);

  const lines = helpLines();
  for (const name of commands) {
    assert.ok(lines.some(line => line === name || line.startsWith(name + ' ')),
      `soc help has no line that starts with "${name}": the doc names a command the console does not have`);
  }
});

test('the keys in the add-on contract doc\'s contract:handout-keys block equal, in order, the keys the approved line of soc help names', () => {
  // The hand-out table's first cells are the keys, one per row, in the order the document
  // describes them.
  const keys = block(readDoc(), 'handout-keys').split('\n')
    .map(line => /^\|\s*`([a-z_]+)`\s*\|/.exec(line))
    .filter(Boolean)
    .map(match => match[1]);
  assert.ok(keys.length > 0,
    'the contract:handout-keys block should hold a table whose first cells are the keys, in backticks');

  const line = helpLines().find(l => l.startsWith('approved '));
  assert.ok(line, 'soc help should carry an approved line');
  const listed = /one row per draft:\s*([a-z_]+(?:,\s*[a-z_]+)*)/.exec(line);
  assert.ok(listed,
    `the approved help line should name the row's keys after "one row per draft:", got: ${line}`);

  assert.deepEqual(keys, listed[1].split(/,\s*/),
    'the keys the doc lists must be the keys the approved help line names, in the same order');
});
