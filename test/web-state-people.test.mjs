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
//   * sameName without lower-casing the name                      -> 'sameName keeps … whatever its case …'
//   * sameName without collapsing runs of whitespace              -> 'sameName keeps … whatever its case …'
//   * a row counted as its own namesake                           -> 'sameName never counts a row as its own namesake'
//   * other_network ignoring the network                          -> 'on another network keeps only …'
//   * the groups built from the channel-narrowed rows             -> 'the two selects AND together …'
//   * an unknown mode narrowing to nothing                        -> 'an empty or unknown mode returns …'
//   * a stale select value not falling back to all people         -> 'a stale same-name value reads as all people'
//   * 'any' or 'other_network' drifting from soc same-person      -> 'parity with soc same-person …'
//   * noOwnContactPoint with the flag inverted                    -> 'noOwnContactPoint keeps only …'
//   * `=== false` loosened to falsy                               -> 'noOwnContactPoint never keeps a row without the key'
//   * an unknown contact-point mode narrowing to nothing          -> 'an empty or unknown contact-point mode …'
//   * the contact-point select dropped from the markup            -> 'the pane shows a contact point select …'
//
// ⚠️ The fixture seeds none of the page's own words (turn, sent, reply, waiting, messages) into a
// name or headline (the scout-124 rule).
//
// KNOWN LIMIT: JS `\s` and `toLowerCase` are not byte-identical to Postgres' `regexp_replace(…, '\s+', …)` and
// `lower()` outside ASCII (Unicode spaces, locale-dependent case folding); the same-name fixtures pin ASCII.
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
    grab(/^let peopleSame = [^\n]*$/m, 'let peopleSame'),
    grab(/^function byChannel\([^\n]*$/m, 'function byChannel(rows, name)'),
    grab(/^function sameName\(rows, all, mode\) \{[\s\S]*?^\}$/m, 'function sameName(rows, all, mode)'),
    grab(/^let peopleOwnCp = [^\n]*$/m, 'let peopleOwnCp'),
    grab(/^function noOwnContactPoint\([^\n]*$/m, 'function noOwnContactPoint(rows, mode)'),
    grab(/^const OWN_CP_OPTIONS = [^\n]*$/m, 'const OWN_CP_OPTIONS'),
    grab(/^const SAME_NAME_OPTIONS = [^\n]*$/m, 'const SAME_NAME_OPTIONS'),
    grab(/^function turnOf\(p\) \{[\s\S]*?^\}$/m, 'function turnOf(p)'),
    grab(/^function people\(\) \{[\s\S]*?^\}$/m, 'function people()'),
  ];
  return new Function('S', `${parts.join('\n')}\nreturn { people, turnOf, byChannel, sameName, noOwnContactPoint };`)(S);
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
  const channelSelect = html.slice(html.indexOf('peopleChannel='), html.indexOf('peopleSame='));
  const opts = [...channelSelect.matchAll(/<option value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(m => [m[1], m[2]]);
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
  const channelSelect = html.slice(html.indexOf('peopleChannel='), html.indexOf('peopleSame='));
  assert.equal([...channelSelect.matchAll(/<option /g)].length, 1);
  assert.match(html, /5 of 5/);
});

// --- «same name» select: the twin of Django SameNameFilter and `soc same-person` ---------------------
// Fixture names seed none of the page's own words. ids 21..28 are the namesake fixtures.
const mk = (id, name, network, channels = [network]) =>
  ({ ...rows[0], id, name, network, channels, profile: null, headline: 'Poet' });
const kim1 = mk(21, 'Kim Vale', 'linkedin', ['linkedin']);
const kim2 = mk(22, ' kim   VALE', 'email', ['email']);       // same human, other network: case, edge and inner whitespace differ
const noor1 = mk(24, 'Noor Pike', 'x');
const noor2 = mk(25, 'noor  pike', 'x');                      // a same-network pair
const oz = mk(26, 'Oz Reed', 'email');                        // a singleton
const pia1 = mk(27, 'Pia Hart', 'linkedin');
const pia2 = mk(28, 'Pia Hart', 'x');                         // her namesake sits outside a linkedin-narrowed view
const named = [kim1, kim2, noor1, noor2, oz, pia1, pia2];
const sameNames = (mode, subset = named, all = named) => ids(lift({ people: [] }).sameName(subset, all, mode));

test('sameName keeps a person filed on another network whatever its case, edge spaces and inner whitespace runs', () => {
  assert.deepEqual(sameNames('other_network').filter(i => i === 21 || i === 22), [21, 22]);
  assert.deepEqual(sameNames('other_network'), [21, 22, 27, 28]);
});

test('on another network keeps only people whose namesake has a different network, in served order', () => {
  assert.ok(!sameNames('other_network').includes(24) && !sameNames('other_network').includes(25),
    'a same-network pair is not another-network');
  assert.ok(!sameNames('other_network').includes(26), 'a singleton has no namesake');
});

test('on any network adds the same-network pair and still leaves the singleton out', () => {
  assert.deepEqual(sameNames('any'), [21, 22, 24, 25, 27, 28]);
});

test('sameName never counts a row as its own namesake', () => {
  assert.deepEqual(sameNames('any', [oz], [oz]), []);
  assert.deepEqual(sameNames('other_network', [kim1], [kim1]), []);
});

test('an empty or unknown mode returns the rows unchanged, never narrowing to nothing', () => {
  assert.deepEqual(sameNames(''), ids(named));
  assert.deepEqual(sameNames('nonsense'), ids(named));
  assert.deepEqual(sameNames(undefined), ids(named));
});

test('sameName builds its groups from all the people, not from the rows it was handed', () => {
  assert.deepEqual(sameNames('other_network', [pia2], named), [28]);
  assert.deepEqual(sameNames('other_network', [pia2], [pia2]), []);
});

const sameCtx = (mode, channel = '', people = named) => {
  let src = indexHtml.replace("peopleSame = '';", `peopleSame = '${mode}';`);
  src = src.replace("peopleChannel = '';", `peopleChannel = '${channel}';`);
  return lift({ channels: served, people }, src).people();
};
const shown = html => [...html.matchAll(/id="person(\d+)"/g)].map(m => Number(m[1]));

test('the pane shows a same-name select with all people / on another network / on any network and an N of M count', () => {
  const html = lift({ channels: served, people: named }).people();
  const sel = html.slice(html.indexOf('peopleSame='), html.indexOf('peopleOwnCp='));
  const opts = [...sel.matchAll(/<option value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(m => [m[1], m[2]]);
  assert.deepEqual(opts, [['', 'all people'], ['other_network', 'on another network'], ['any', 'on any network']]);
  assert.match(html, /<select onchange="peopleSame=this\.value;render\(\)">/);
  assert.match(html, /<span class="meta">7 of 7<\/span>/);
  assert.match(html, /candidate only[\s\S]*soc merge-person/);
});

test('a chosen same-name mode narrows the table and the N of M count and marks its option selected', () => {
  const html = sameCtx('other_network');
  assert.deepEqual(shown(html), [21, 22, 27, 28]);
  assert.match(html, /<span class="meta">4 of 7<\/span>/);
  assert.match(html, /<option value="other_network" selected>/);
  assert.deepEqual(shown(sameCtx('any')), [21, 22, 24, 25, 27, 28]);
});

test('the two selects AND together, and the namesake of a channel-narrowed row still counts', () => {
  const html = sameCtx('other_network', 'x');
  assert.deepEqual(shown(html), [28], 'Pia on x keeps her linkedin namesake though that row is narrowed out');
  assert.match(html, /<span class="meta">1 of 7<\/span>/);
  assert.deepEqual(shown(sameCtx('any', 'x')), [24, 25, 28]);
  assert.deepEqual(shown(sameCtx('', 'x')), [24, 25, 28]);
});

test('a stale same-name value reads as all people', () => {
  const html = sameCtx('nonsense');
  assert.deepEqual(shown(html), ids(named));
  assert.match(html, /<option value="" selected>all people/);
  assert.match(html, /<span class="meta">7 of 7<\/span>/);
});

test('parity with soc same-person: any = its --include-same-network group ids, other_network = its default group ids', () => {
  // The CLI's rule written out from bin/soc.mjs: group by the normalised name, keep groups of two or
  // more rows; by default only groups with two or more distinct own networks.
  const norm = n => n.trim().replace(/\s+/g, ' ').toLowerCase();
  const groups = {};
  for (const p of named) (groups[norm(p.name)] ||= []).push(p);
  const socGroups = includeSameNetwork => Object.values(groups)
    .filter(g => g.length >= 2 && (includeSameNetwork || new Set(g.map(p => p.network)).size >= 2));
  const socIds = inc => socGroups(inc).flatMap(g => g.map(p => p.id)).sort((a, b) => a - b);
  assert.deepEqual(sameNames('any'), socIds(true));
  assert.deepEqual(sameNames('other_network'), socIds(false));
  // A mixed group (two on one network, one on another): every member stays in the default group.
  const mixed = [mk(31, 'Lu Marsh', 'x'), mk(32, 'Lu Marsh', 'x'), mk(33, 'lu marsh', 'email')];
  assert.deepEqual(sameNames('other_network', mixed, mixed), [31, 32, 33]);
});

// --- «contact point» select: the twin of Django NoContactPointFilter and `soc people --no-contact-point` ----
// ids 41..44: 41 has no contact point on its own network (served false), 42 has one (true), 43 is true
// on another channel only (the leg serves false/true, never reads other channels), 44 lacks the key.
const cp = (id, has, network = 'linkedin', channels = [network]) =>
  ({ ...mk(id, `Cp Person ${id}`, network, channels), ...(has === undefined ? {} : { has_own_contact_point: has }) });
const cp41 = cp(41, false), cp42 = cp(42, true), cp43 = cp(43, false, 'x', ['x', 'email']), cp44 = cp(44, undefined);
const cpRows = [cp41, cp42, cp43, cp44];
const noCp = (mode, subset = cpRows) => ids(lift({ people: [] }).noOwnContactPoint(subset, mode));

test('noOwnContactPoint keeps only the people whose served has_own_contact_point is false, in served order', () => {
  assert.deepEqual(noCp('missing'), [41, 43]);
});

test('noOwnContactPoint never keeps a row without the key, a null or any other falsy value', () => {
  assert.ok(!noCp('missing').includes(44), 'a row lacking the key is not a collision');
  assert.deepEqual(noCp('missing', [cp(45, null), cp(46, 0), cp(47, '')]), []);
});

test('an empty or unknown contact-point mode returns the rows unchanged, never narrowing to nothing', () => {
  assert.deepEqual(noCp(''), ids(cpRows));
  assert.deepEqual(noCp('nonsense'), ids(cpRows));
  assert.deepEqual(noCp(undefined), ids(cpRows));
});

const cpCtx = (mode, extra = {}) => {
  let src = indexHtml.replace("peopleOwnCp = '';", `peopleOwnCp = '${mode}';`);
  if (extra.same) src = src.replace("peopleSame = '';", `peopleSame = '${extra.same}';`);
  if (extra.channel) src = src.replace("peopleChannel = '';", `peopleChannel = '${extra.channel}';`);
  return lift({ channels: served, people: extra.people || cpRows }, src).people();
};

test('the pane shows a contact point select with all people / own network has none and an N of M count', () => {
  const html = lift({ channels: served, people: cpRows }).people();
  const sel = html.slice(html.indexOf('peopleOwnCp='));
  const opts = [...sel.matchAll(/<option value="([^"]*)"[^>]*>([\s\S]*?)<\/option>/g)].map(m => [m[1], m[2]]);
  assert.deepEqual(opts, [['', 'all people'], ['missing', 'own network has none']]);
  assert.match(html, /<select onchange="peopleOwnCp=this\.value;render\(\)">/);
  assert.match(html, /<span class="meta">4 of 4<\/span>/);
  assert.match(html, /own network has none[\s\S]*people\.network[\s\S]*soc contacts --channel[\s\S]*soc merge-person/);
});

test('a chosen contact-point mode narrows the table and the count and marks its option selected', () => {
  const html = cpCtx('missing');
  assert.deepEqual(shown(html), [41, 43]);
  assert.match(html, /<span class="meta">2 of 4<\/span>/);
  assert.match(html, /<option value="missing" selected>/);
});

test('the contact-point select ANDs with the channel and same-name selects', () => {
  assert.deepEqual(shown(cpCtx('missing', { channel: 'x' })), [43]);
  assert.deepEqual(shown(cpCtx('missing', { channel: 'email' })), [43], 'channels serves email for 43');
  const dup = [cp(51, false), cp(52, false, 'x'), cp(53, true, 'x'), { ...cp(54, false), name: 'cp person 51' }];
  assert.deepEqual(shown(cpCtx('missing', { people: dup, same: 'other_network' })), [], 'a same-network namesake is not another-network');
  assert.deepEqual(shown(cpCtx('missing', { people: dup, same: 'any' })), [51, 54]);
});

test('a stale contact-point value reads as all people', () => {
  const html = cpCtx('nonsense');
  assert.deepEqual(shown(html), ids(cpRows));
  assert.match(html, /<option value="" selected>all people/);
});
