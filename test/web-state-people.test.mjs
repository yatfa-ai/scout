// Pins the PEOPLE tab of the Node screen (web/index.html): `turnOf()` and the render of `people()`
// over `S.people`, which GET /api/state serves with the admin's own three turn annotations per
// person (`last_direction`, `has_open_draft`, `last_sent_at`). The leg's SQL is pinned against a
// real database in test/web-approval-gate.test.mjs; the admin's Python side
// (`PeopleAdmin.turn` / `PeopleAdmin.last_sent`) by web-django/tests/test_admin_whose_turn.py.
//
// DB-free: the helpers are lifted out of index.html with the same regex-extract + `new Function`
// recipe as test/web-state-campaigns.test.mjs. Rows are found by their `id="person<N>"`, never by
// text containment.
//
// NAMED MUTANTS, each failing one named example below:
//   * a needs-a-reply row rendered as waiting-on-them        -> 'turnOf words the four states …'
//   * the reply-being-written arm dropped                    -> 'turnOf words the four states …'
//   * the no-messages-yet arm showing '-' instead of words   -> 'a person nobody has written to …'
//   * last sent read from a wrong key                        -> 'each row carries the turn and the last sent …'
//   * the '-' marker dropped for a NULL last_sent_at         -> 'a never-sent person shows …'
//   * a column dropped from the header row                   -> 'the header row names the seven columns …'
//
// ⚠️ The fixture seeds none of the page's own words (turn, sent, reply, waiting, messages) into a
// name or headline (the scout-124 rule).
//
// Run: npm test   (or: node --test test/)
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const repoRoot = path.join(path.dirname(fileURLToPath(import.meta.url)), '..');
const indexHtml = fs.readFileSync(path.join(repoRoot, 'web', 'index.html'), 'utf8');

function lift(S, src = indexHtml) {
  const grab = (re, what) => {
    const m = src.match(re)?.[0];
    assert.ok(m, `web/index.html must define ${what}`);
    return m;
  };
  const parts = [
    grab(/^const esc = [^\n]*$/m, 'const esc'),
    grab(/^const when = [^\n]*$/m, 'const when'),
    grab(/^function turnOf\(p\) \{[\s\S]*?^\}$/m, 'function turnOf(p)'),
    grab(/^function people\(\) \{[\s\S]*?^\}$/m, 'function people()'),
  ];
  return new Function('S', `${parts.join('\n')}\nreturn { people, turnOf };`)(S);
}

const render = (rows, src) => lift({ people: rows }, src).people();
const turnOf = (p, src) => lift({ people: [] }, src).turnOf(p);
const cells = (html, id) => {
  const i = html.indexOf(`id="person${id}"`);
  assert.ok(i >= 0, `no row for person ${id}`);
  const start = html.lastIndexOf('<tr', i);
  const end = html.indexOf('</tr>', i);
  return [...html.slice(start, end).matchAll(/<td>([\s\S]*?)<\/td>/g)].map(m => m[1].trim());
};

// pg serializes count(*) (bigint) as a string, as the real leg does.
const rows = [
  { id: 11, name: 'Ann Moss', network: 'linkedin', headline: 'Gardener', status: 'known', profile: null, n: '4',
    last_direction: 'in', has_open_draft: false, last_sent_at: '2026-03-05T14:30:00Z' },
  { id: 12, name: 'Bo Ray', network: 'x', headline: 'Baker', status: 'known', profile: null, n: '2',
    last_direction: 'in', has_open_draft: true, last_sent_at: null },
  { id: 13, name: 'Cy Dunn', network: 'linkedin', headline: 'Pilot', status: 'known', profile: null, n: '1',
    last_direction: 'out', has_open_draft: false, last_sent_at: '2026-03-06T09:05:00Z' },
  { id: 14, name: 'Di Fox', network: 'x', headline: 'Welder', status: 'known', profile: null, n: '0',
    last_direction: null, has_open_draft: false, last_sent_at: null },
  { id: 15, name: 'Ed Lane', network: 'x', headline: 'Sailor', status: 'known', profile: null, n: '1',
    last_direction: 'out', has_open_draft: false, last_sent_at: null },
];

test('turnOf words the four states exactly as PeopleAdmin.turn does', () => {
  assert.equal(turnOf({ last_direction: 'in', has_open_draft: false }), 'needs a reply');
  assert.equal(turnOf({ last_direction: 'in', has_open_draft: true }), 'reply being written');
  assert.equal(turnOf({ last_direction: 'out', has_open_draft: false }), 'waiting on them');
  assert.equal(turnOf({ last_direction: 'out', has_open_draft: true }), 'waiting on them',
    'an open draft only matters when their message is the latest');
  assert.equal(turnOf({ last_direction: null, has_open_draft: false }), 'no messages yet');
});

test('the header row names the seven columns in the admin\'s order (status, turn, last sent, messages)', () => {
  const html = render(rows);
  const ths = [...html.matchAll(/<th>([\s\S]*?)<\/th>/g)].map(m => m[1]);
  assert.deepEqual(ths, ['Name', 'Network', 'Who', 'Status', 'Turn', 'Last sent', 'Messages']);
});

test('each row carries the turn and the last sent between the status and the message count', () => {
  const c = cells(render(rows), 11);
  assert.equal(c.length, 7);
  assert.equal(c[4], 'needs a reply');
  assert.match(c[5], /^\d{2}\/\d{2}, \d{2}:\d{2}$/);
  assert.equal(c[6], '4');
  assert.equal(cells(render(rows), 12)[4], 'reply being written');
  assert.equal(cells(render(rows), 13)[4], 'waiting on them');
  assert.match(cells(render(rows), 13)[5], /^\d{2}\/\d{2}, \d{2}:\d{2}$/);
});

test('a person nobody has written to says "no messages yet" in words, never the empty marker', () => {
  const c = cells(render(rows), 14);
  assert.equal(c[4], 'no messages yet');
  assert.equal(c[6], '0');
});

test('a never-sent person shows the empty marker in the last sent cell, even when we wrote to them', () => {
  assert.equal(cells(render(rows), 12)[5], '-');
  assert.equal(cells(render(rows), 14)[5], '-');
  const c = cells(render(rows), 15);
  assert.equal(c[4], 'waiting on them');
  assert.equal(c[5], '-');
});
