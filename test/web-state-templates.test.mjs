// Pins the TEMPLATES tab of the Node approval screen (web/index.html): the render of
// `templates()` over `S.templates`, which GET /api/state serves as the Django page's own
// population (web-django/social/views.py#templates_page: waiting + approved, by id, the campaign
// label already worded by the database as `Campaigns.__str__`). The two POST routes behind its
// buttons are pinned in test/web-approval-gate.test.mjs (real database) and
// test/web-server.test.mjs (registration).
//
// DB-free: `templates()` and the constants it reads are lifted out of index.html with the same
// regex-extract + `new Function` recipe as test/web-state-needs-you.test.mjs. Cards are found by
// their `id="tpl<N>"`, never by text containment.
//
// NAMED MUTANTS, each failing one named example below:
//   * the action picked on the wrong status (Approve on an approved card)  -> 'a waiting card …'
//   * the body no longer esc()'d                                          -> 'the body is escaped …'
//   * `connect` dropped from KIND                                         -> the card meta example (and 'the connect and dm …')
//   * the counts line counting the wrong status                           -> 'the counts line …'
//
// ⚠️ The fixture seeds none of the page's own words (Approve, Withdraw, waiting, approved,
// approved-stamp, template) into a name, campaign label or body (the scout-124 rule), so an
// absence claim cannot pass against the fixture's own text.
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
    grab(/^const KIND = [^\n]*$/m, 'const KIND'),
    grab(/^function templates\(\) \{[\s\S]*?^\}$/m, 'function templates()'),
  ];
  return new Function('S', `${parts.join('\n')}\nreturn templates;`)(S);
}

// The served vocabulary (the `channels` leg of GET /api/state, the four seed rows) rides every
// S the render reads — a caller building an S without it exercises the raw-name fallback.
const CHANNELS = [
  { name: 'email', label: 'Email' },
  { name: 'linkedin', label: 'LinkedIn' },
  { name: 'reddit', label: 'Reddit' },
  { name: 'x', label: 'X' },
];

const render = (rows, src) => lift({ templates: rows, channels: CHANNELS }, src)();
// The card for template `id`, cut at the next card (or the end).
const card = (html, id) => {
  const i = html.indexOf(`id="tpl${id}"`);
  assert.ok(i >= 0, `no card for template ${id}`);
  const start = html.lastIndexOf('<div class="card', i);
  const j = html.indexOf('<div class="card', i);
  return html.slice(start, j < 0 ? undefined : j);
};

const rows = [
  { id: 1, campaign_id: 7, name: 'Opener', network: 'linkedin', kind: 'connect', body: 'Hi {{first_name}}, a note',
    status: 'waiting', approved_at: null, campaign_label: 'Alpha [active]' },
  { id: 2, campaign_id: 7, name: 'Follow', network: 'x', kind: 'dm', body: 'Second text',
    status: 'approved', approved_at: '2026-03-04T10:15:00Z', campaign_label: 'Alpha [active]' },
];

test('a waiting card shows Approve and the waiting tag, and no stamp or Withdraw', () => {
  const c = card(render(rows), 1);
  assert.match(c, /onclick="templateApprove\(1\)">Approve</);
  assert.match(c, /<span class="tag">waiting<\/span>/);
  assert.doesNotMatch(c, /templateUnapprove/);
  assert.doesNotMatch(c, /class="stamp"/);
  assert.doesNotMatch(c, /class="card approved"/);
});

test('an approved card shows the stamp and Withdraw approval, and no Approve or waiting tag', () => {
  const c = card(render(rows), 2);
  assert.match(c, /class="card approved"/);
  assert.match(c, /<span class="stamp">approved \S/);
  assert.match(c, /onclick="templateUnapprove\(2\)">Withdraw approval</);
  assert.doesNotMatch(c, /templateApprove\(/);
  assert.doesNotMatch(c, /<span class="tag">waiting<\/span>/);
});

test('the card meta row carries the campaign label, the name, the network word and the kind word', () => {
  const c = card(render(rows), 1);
  assert.match(c, /<span class="tag">Alpha \[active\]<\/span>/);
  assert.match(c, /<span class="tag">Opener<\/span>/);
  assert.match(c, /<span class="tag">LinkedIn<\/span>/);
  assert.match(c, /<span class="tag">connection request<\/span>/);
});

test('the connect and dm kinds render their display words, not undefined', () => {
  const html = render(rows);
  assert.match(card(html, 1), /connection request/);
  assert.match(card(html, 2), /direct message/);
  assert.doesNotMatch(html, /undefined/);
});

// --- the network tag, worded from the served vocabulary -----------------------

// The tag used to read the three-literal `const NET`, so an `email` or operator-added channel
// rendered "undefined" (scout-358). Now the words come from `S.channels` — the channels leg of
// GET /api/state — and the raw stored name is the fallback, never "undefined".
test('an email template\'s network tag reads Email from the served vocabulary, and never undefined', () => {
  const html = render([{ ...rows[0], network: 'email' }]);
  assert.match(html, /<span class="tag">Email<\/span>/,
    'the tag reads the label the served channel row carries');
  assert.doesNotMatch(html, /undefined/,
    'no literal const NET ever worded this channel, so no tag can fall back to undefined');
});

test('a channel the served vocabulary does not know renders its raw name', () => {
  const html = render([{ ...rows[0], network: 'mastodon' }]);
  assert.match(html, /<span class="tag">mastodon<\/span>/,
    'the raw stored name is the fallback — a page loaded before the channel was added shows it');
  assert.doesNotMatch(html, /undefined/);
});

test('a render with no served vocabulary at all still works, and the raw name is what shows', () => {
  const html = lift({ templates: rows }, indexHtml)();
  assert.match(card(html, 1), /<span class="tag">linkedin<\/span>/,
    'S.channels absent (the old three-literal world) renders the raw name');
  assert.doesNotMatch(html, /undefined/);
});

test('the body is escaped: markup in a template text is shown as text', () => {
  const html = render([{ ...rows[0], body: '<b>bold</b> & "q"' }]);
  assert.match(html, /<pre class="text">&lt;b&gt;bold&lt;\/b&gt; &amp; &quot;q&quot;<\/pre>/);
  assert.doesNotMatch(html, /<b>bold<\/b>/);
});

test('the counts line counts this pane\'s own rows by status', () => {
  const three = [...rows, { ...rows[0], id: 3, name: 'Third' }];
  assert.match(render(three), /<span class="meta">2 waiting · 1 approved<\/span>/);
  assert.match(render(rows), /<span class="meta">1 waiting · 1 approved<\/span>/);
});

test('the help line states the Django page\'s own claims', () => {
  const html = render(rows);
  assert.match(html, /Approving a template approves its TEXT, once\./);
  assert.match(html, /creates no draft and sends nothing/);
  assert.match(html, /returns to waiting and has to be approved again/);
  assert.match(html, /A template still in <em>draft<\/em> is not listed here\./);
});

test('the empty state carries the Django page\'s own line and no card', () => {
  const html = render([]);
  assert.match(html, /<div class="empty">No template is waiting for approval\. A template is stored with <code>soc template<\/code>\.<\/div>/);
  assert.doesNotMatch(html, /id="tpl/);
  assert.match(html, /<span class="meta">0 waiting · 0 approved<\/span>/);
});

test('index.html registers the templates tab after people and the pane in render()', () => {
  assert.match(indexHtml, /\['people','people'\],\['templates','templates'\]/);
  assert.match(indexHtml, /\{ waiting, sent, leads, questions, inbound, people, templates(, campaigns)? \}\)\[tab\]\(\)/);
  assert.match(indexHtml, /api\('\/api\/template-approve', \{ id \}\)/);
  assert.match(indexHtml, /api\('\/api\/template-unapprove', \{ id \}\)/);
});

test('mutant: Approve picked on the approved status fails the waiting-card example', () => {
  const mutant = indexHtml.replace("${t.status==='waiting'\n          ? `<button class=\"btn go\" onclick=\"templateApprove", "${t.status==='approved'\n          ? `<button class=\"btn go\" onclick=\"templateApprove");
  assert.notEqual(mutant, indexHtml);
  const c = card(render(rows, mutant), 1);
  assert.doesNotMatch(c, /templateApprove\(1\)">Approve</);
});

test('mutant: the body no longer esc()d fails the escape example', () => {
  const mutant = indexHtml.replace('<pre class="text">${esc(t.body)}</pre>', '<pre class="text">${t.body}</pre>');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(render([{ ...rows[0], body: '<b>bold</b>' }], mutant), /&lt;b&gt;/);
});

test('mutant: connect dropped from KIND fails the connect and dm example', () => {
  const mutant = indexHtml.replace("connect:'connection request', ", '');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 1), /connection request/);
});

test('mutant: the counts line counting approved as waiting fails the counts example', () => {
  const mutant = indexHtml.replace("t.status === 'waiting').length;\n  const counts", "t.status === 'approved').length;\n  const counts");
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(render(rows.concat({ ...rows[0], id: 3 }), mutant), /2 waiting · 1 approved/);
});
