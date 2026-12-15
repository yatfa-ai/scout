// Pins the «Needs you» narrowing of the Node approval screen's waiting pane (web/index.html).
//
// DB-free: needsYou() and the markup are lifted out of index.html with the same regex-extract +
// `new Function` recipe as loadStamp() in test/web-state-holds.test.mjs. Rows are asserted by id,
// never by text containment (the seeded rows carry the domain words themselves).
//
// Run: npm test   (or: node --test test/)
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const indexHtml = fs.readFileSync(path.join(repoRoot, 'web', 'index.html'), 'utf8');

function liftNeedsYou(src = indexHtml) {
  const fn = src.match(/^function needsYou\(rows, on\) \{[^\n]*\}$/m)?.[0];
  assert.ok(fn, 'web/index.html must define function needsYou(rows, on)');
  return new Function(`${fn}\nreturn needsYou;`)();
}

const rows = [
  { id: 1, status: 'waiting' },
  { id: 2, status: 'approved' },
  { id: 3, status: 'waiting' },
  { id: 4, status: 'approved' },
];
const ids = rs => rs.map(d => d.id);

test('toggle off: both statuses pass through, in order', () => {
  assert.deepEqual(ids(liftNeedsYou()(rows, false)), [1, 2, 3, 4]);
});

test('toggle on: waiting drafts are kept, approved ones drop out, order kept', () => {
  assert.deepEqual(ids(liftNeedsYou()(rows, true)), [1, 3]);
});

test('toggle on over an all-approved queue gives an empty slice, not an error', () => {
  assert.deepEqual(liftNeedsYou()([{ id: 2, status: 'approved' }], true), []);
});

test('mutant: filtering on approved instead fails the on-arm example', () => {
  const mutant = indexHtml.replace("d.status === 'waiting') : rows; }", "d.status === 'approved') : rows; }");
  assert.notEqual(mutant, indexHtml);
  assert.notDeepEqual(ids(liftNeedsYou(mutant)(rows, true)), [1, 3]);
});

test('mutant: dropping the toggle arm fails the off-arm example', () => {
  const mutant = indexHtml.replace("return on ? rows.filter(", "return true ? rows.filter(");
  assert.notEqual(mutant, indexHtml);
  assert.notDeepEqual(ids(liftNeedsYou(mutant)(rows, false)), [1, 2, 3, 4]);
});

test('index.html: waiting() routes through needsYou, with the label and the count line', () => {
  const body = indexHtml.match(/^function waiting\(\) \{[\s\S]*?^\}$/m)?.[0];
  assert.ok(body, 'web/index.html must define waiting()');
  assert.match(body, /needsYou\(S\.waiting, onlyMine\)/);
  assert.match(body, /rows\.map\(d =>/);
  assert.match(body, /only those waiting on you/);
  assert.match(body, /\$\{rows\.length\} of \$\{S\.waiting\.length\}/);
  assert.match(body, /onchange="onlyMine=this\.checked;render\(\)"/);
  assert.match(indexHtml, /let S = null, tab = 'waiting', onlyUs = false, onlyMine = false;/);
});

test('index.html: an empty filtered slice keeps the filter line; the empty-queue message is guarded by S.waiting itself', () => {
  const body = indexHtml.match(/^function waiting\(\) \{[\s\S]*?^\}$/m)[0];
  assert.match(body, /if \(!S\.waiting\.length\) return '<div class="empty">Nothing is waiting/);
  assert.doesNotMatch(body, /if \(!rows\.length\)/);
});
