// Pins the «Names no person» notice on the web approval screen (web/index.html). A comment, reply,
// connect or dm draft whose `target_person` is null was approved and addressed by URL alone: it
// cannot be sorted, timed to the recipient's hours or counted in `soc funnel`, and the card said
// nothing. `unaddressedNotice(d)` is the one sentence, word for word the Django queue card's
// (web-django/social/templates/social/queue.html, pinned by web-django/tests/test_queue_names_no_person.py),
// rendered in the card's `.ask` block on waiting AND approved cards. Informational only: POST
// /api/approve is untouched (test/web-approval-gate.test.mjs) and nothing is refused.
//
// DB-free: the helper is lifted out of web/index.html with the `new Function` loader of
// test/web-state-holds.test.mjs.
//
// NAMED MUTANTS, each observable through a named test below:
//   * the kind filter dropped          -> «post and thread get no notice» fails;
//   * the condition inverted           -> «a draft that names a person gets no notice» fails
//                                         and «a person-less dm» fails;
//   * the card gated on `waiting` only -> «the card renders it for both statuses» fails.

import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const indexHtml = fs.readFileSync(path.join(repoRoot, 'web', 'index.html'), 'utf8');

function loadUnaddressedNotice() {
  const esc = indexHtml.match(/^const esc = .*$/m)?.[0];
  const fn = indexHtml.match(/^function unaddressedNotice\(d\) \{[\s\S]*?^\}$/m)?.[0];
  assert.ok(esc && fn, 'web/index.html must define esc and unaddressedNotice(d)');
  return new Function(`${esc}\n${fn}\nreturn unaddressedNotice;`)();
}

test('a person-less dm gets the notice with its own draft id in the soc address command', () => {
  const s = loadUnaddressedNotice()({ id: 42, kind: 'dm', target_person: null });
  assert.equal(s,
    '<b>Names no person</b> — it cannot be sorted, timed to his hours or counted in `soc funnel`. ' +
    'Link it with `soc address 42 --person &lt;person-id&gt;`.');
});

test('comment, reply and connect drafts that name no person get the notice too', () => {
  const unaddressedNotice = loadUnaddressedNotice();
  for (const kind of ['comment', 'reply', 'connect']) {
    assert.match(unaddressedNotice({ id: 7, kind, target_person: null }), /soc address 7 --person/, kind);
  }
});

test('post and thread get no notice: they name nobody by design', () => {
  const unaddressedNotice = loadUnaddressedNotice();
  for (const kind of ['post', 'thread']) {
    assert.equal(unaddressedNotice({ id: 7, kind, target_person: null }), null, kind);
  }
});

test('a draft that names a person gets no notice', () => {
  const unaddressedNotice = loadUnaddressedNotice();
  for (const kind of ['comment', 'reply', 'connect', 'dm']) {
    assert.equal(unaddressedNotice({ id: 7, kind, target_person: 'li:ann' }), null, kind);
  }
});

test('the draft id is rendered through esc()', () => {
  const s = loadUnaddressedNotice()({ id: '<i>1</i>', kind: 'dm', target_person: null });
  assert.match(s, /soc address &lt;i&gt;1&lt;\/i&gt; --person/);
});

test('the card renders it for both statuses: the line is not gated on `waiting`', () => {
  const line = indexHtml.split('\n').find(l => l.includes('unaddressedNotice(d) ?'));
  assert.ok(line, 'waiting() must render unaddressedNotice(d) in a card block');
  assert.match(line, /<div class="ask">/);
  assert.doesNotMatch(line, /d\.status/);
});
