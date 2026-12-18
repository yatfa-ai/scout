// Pins the PEOPLE tab of the Node screen (web/index.html): `turnOf()` and the render of `people()`
// over `S.people`, which GET /api/state serves with the admin's own three turn annotations per
// person (`last_direction`, `has_open_draft`, `last_sent_at`) and the person's `channels` (the
// "Reached on" column: `people.network` plus every contact point's channel). The leg's SQL is pinned against a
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
//   * a column dropped from the header row                   -> 'the header row names the eight columns …'
//   * the reached-on cell dropped or filled from `network` alone -> 'a person on two channels …'
//   * byChannel comparing `p.network` instead of `p.channels`     -> 'byChannel keeps a person filed on linkedin …'
//   * byChannel's empty-value arm dropped                         -> 'byChannel with an empty value …'
//   * the reached-on cell left unescaped                          -> 'the reached-on cell words each channel …'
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
    grab(/^const netLabel = [^\n]*$/m, 'const netLabel'),
    grab(/^let peopleChannel = [^\n]*$/m, 'let peopleChannel'),
    grab(/^function byChannel\([^\n]*$/m, 'function byChannel(rows, name)'),
    grab(/^function turnOf\(p\) \{[\s\S]*?^\}$/m, 'function turnOf(p)'),
    grab(/^function people\(\) \{[\s\S]*?^\}$/m, 'function people()'),
  ];
  return new Function('S', `${parts.join('\n')}\nreturn { people, turnOf, byChannel };`)(S);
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
    last_direction: 'in', has_open_draft: false, last_sent_at: '2026-03-05T14:30:00Z', channels: ['email', 'linkedin'] },
  { id: 12, name: 'Bo Ray', network: 'x', headline: 'Baker', status: 'known', profile: null, n: '2',
    last_direction: 'in', has_open_draft: true, last_sent_at: null, channels: ['x'] },
  { id: 13, name: 'Cy Dunn', network: 'linkedin', headline: 'Pilot', status: 'known', profile: null, n: '1',
    last_direction: 'out', has_open_draft: false, last_sent_at: '2026-03-06T09:05:00Z', channels: ['linkedin'] },
  { id: 14, name: 'Di Fox', network: 'x', headline: 'Welder', status: 'known', profile: null, n: '0',
    last_direction: null, has_open_draft: false, last_sent_at: null, channels: [] },
  { id: 15, name: 'Ed Lane', network: 'x', headline: 'Sailor', status: 'known', profile: null, n: '1',
    last_direction: 'out', has_open_draft: false, last_sent_at: null, channels: ['x'] },
];

test('turnOf words the four states exactly as PeopleAdmin.turn does', () => {
  assert.equal(turnOf({ last_direction: 'in', has_open_draft: false }), 'needs a reply');
  assert.equal(turnOf({ last_direction: 'in', has_open_draft: true }), 'reply being written');
  assert.equal(turnOf({ last_direction: 'out', has_open_draft: false }), 'waiting on them');
  assert.equal(turnOf({ last_direction: 'out', has_open_draft: true }), 'waiting on them',
    'an open draft only matters when their message is the latest');
  assert.equal(turnOf({ last_direction: null, has_open_draft: false }), 'no messages yet');
});

test('the header row names the eight columns in the admin\'s order (status, turn, last sent, messages)', () => {
  const html = render(rows);
  const ths = [...html.matchAll(/<th>([\s\S]*?)<\/th>/g)].map(m => m[1]);
  assert.deepEqual(ths, ['Name', 'Network', 'Reached on', 'Who', 'Status', 'Turn', 'Last sent', 'Messages']);
});

test('each row carries the turn and the last sent between the status and the message count', () => {
  const c = cells(render(rows), 11);
  assert.equal(c.length, 8);
  assert.equal(c[5], 'needs a reply');
  assert.match(c[6], /^\d{2}\/\d{2}, \d{2}:\d{2}$/);
  assert.equal(c[7], '4');
  assert.equal(cells(render(rows), 12)[5], 'reply being written');
  assert.equal(cells(render(rows), 13)[5], 'waiting on them');
  assert.match(cells(render(rows), 13)[6], /^\d{2}\/\d{2}, \d{2}:\d{2}$/);
});

test('a person nobody has written to says "no messages yet" in words, never the empty marker', () => {
  const c = cells(render(rows), 14);
  assert.equal(c[5], 'no messages yet');
  assert.equal(c[7], '0');
});

test('a never-sent person shows the empty marker in the last sent cell, even when we wrote to them', () => {
  assert.equal(cells(render(rows), 12)[6], '-');
  assert.equal(cells(render(rows), 14)[6], '-');
  const c = cells(render(rows), 15);
  assert.equal(c[5], 'waiting on them');
  assert.equal(c[6], '-');
});

test('a person on two channels reads both labels in the reached-on cell, in the order served, right after Network', () => {
  const c = cells(render(rows), 11);
  assert.equal(c[1], 'linkedin');
  assert.equal(c[2], 'email, linkedin');
  assert.equal(cells(render(rows), 12)[2], 'x');
});

test('the reached-on cell words each channel with the channel\'s label when the page has one, and escapes it', () => {
  const S = { channels: [{ name: 'email', label: 'E-mail' }, { name: 'x', label: '<b>X</b>' }],
              people: [{ ...rows[0], channels: ['email', 'x'] }] };
  const c = cells(lift(S).people(), 11);
  assert.equal(c[2], 'E-mail, &lt;b&gt;X&lt;/b&gt;');
});

test('a person with an empty channels array shows the empty marker in the reached-on cell', () => {
  assert.equal(cells(render(rows), 14)[2], '-');
  const { channels, ...noKey } = rows[3];
  assert.equal(cells(render([noKey]), 14)[2], '-', 'a row from a server without the key does not throw');
});

const served = [{ name: 'email', label: 'E-mail' }, { name: 'linkedin', label: 'LinkedIn' }, { name: 'x', label: 'X' }];
const ids = list => list.map(p => p.id);

test('byChannel keeps a person filed on linkedin who also holds an email contact point, under both channels', () => {
  const { byChannel } = lift({ people: [] });
  assert.deepEqual(ids(byChannel(rows, 'email')), [11]);
  assert.deepEqual(ids(byChannel(rows, 'linkedin')), [11, 13]);
  assert.deepEqual(ids(byChannel(rows, 'x')), [12, 15]);
  const heldOnly = { ...rows[1], network: 'x', channels: ['x', 'email'] };
  assert.deepEqual(ids(byChannel([heldOnly], 'email')), [12], 'a contact point alone is enough, whatever the filed network');
  assert.deepEqual(ids(byChannel([{ ...rows[1], channels: undefined }], 'x')), [], 'a row without the key does not throw');
});

test('byChannel with an empty value keeps every row, in order', () => {
  const { byChannel } = lift({ people: [] });
  assert.deepEqual(ids(byChannel(rows, '')), [11, 12, 13, 14, 15]);
});

test('byChannel with an unknown name gives no rows', () => {
  assert.deepEqual(lift({ people: [] }).byChannel(rows, 'fax'), []);
});

test('the pane shows the select with all channels plus one option per served channel and an N of M count', () => {
  const html = lift({ channels: served, people: rows }).people();
  const opts = [...html.matchAll(/<option value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(m => [m[1], m[2]]);
  assert.deepEqual(opts, [['', 'all channels'], ['email', 'E-mail'], ['linkedin', 'LinkedIn'], ['x', 'X']]);
  assert.match(html, /<select onchange="peopleChannel=this\.value;render\(\)">/);
  assert.match(html, /<span class="meta">5 of 5<\/span>/);
  assert.equal(cells(html, 15)[0], 'Ed Lane', 'every row still renders under its id');
});

test('a chosen channel narrows the table and the count, and an unserved value reads as all channels', () => {
  const src = indexHtml.replace("peopleChannel = '';", "peopleChannel = 'email';");
  const html = lift({ channels: served, people: rows }, src).people();
  assert.match(html, /<span class="meta">1 of 5<\/span>/);
  assert.match(html, /<option value="email" selected>/);
  assert.ok(html.includes('id="person11"') && !html.includes('id="person12"'));
  const stale = indexHtml.replace("peopleChannel = '';", "peopleChannel = 'fax';");
  const all = lift({ channels: served, people: rows }, stale).people();
  assert.match(all, /<span class="meta">5 of 5<\/span>/);
});

test('without served channels the pane still renders every person with only the all-channels option', () => {
  const html = render(rows);
  assert.equal([...html.matchAll(/<option /g)].length, 1);
  assert.match(html, /5 of 5/);
});
