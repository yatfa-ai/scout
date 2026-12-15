// Pins the CAMPAIGNS tab of the Node screen (web/index.html): the render of `campaigns()` over
// `S.campaigns`, which GET /api/state serves as `CampaignsAdmin`'s own fourteen figures per
// campaign, newest first: the seven progress figures (drafts / waiting on you / sent / skipped,
// then people contacted / people replied / needs a reply) and the seven pace figures (daily cap /
// ramp (days) / cap now / minimum gap / send window / sent, last 24h / last sent). The leg's SQL
// is pinned against a real database in test/web-approval-gate.test.mjs.
//
// DB-free: `campaigns()` and the constants it reads are lifted out of index.html with the same
// regex-extract + `new Function` recipe as test/web-state-templates.test.mjs. Cards are found by
// their `id="camp<N>"`, never by text containment.
//
// NAMED MUTANTS, each failing one named example below:
//   * the sent figure read from the wrong column (skipped_total)  -> 'each card carries …'
//   * the purpose no longer esc()'d                               -> 'the purpose is escaped …'
//   * the counts line miscounting                                  -> 'the counts line …'
//   * the empty purpose marker dropped                            -> 'a campaign with no purpose …'
//   * the replied figure read from the contacted key               -> 'each card carries the three people figures …'
//   * the needs-a-reply span dropped                               -> 'each card carries the three people figures …'
//   * cap now read from the sent_24h key                          -> 'the pace line carries …'
//   * the empty marker dropped for a NULL daily cap / NULL last sent -> 'a campaign with no policy …'
//   * sendWindow losing the `any hour` arm                        -> 'sendWindow words …'
//   * sendWindow joining runs as commas instead of `mon-fri`      -> 'sendWindow words …'
//   * the pace line dropped from the card                         -> 'the pace line carries …'
//
// ⚠️ The fixture seeds none of the page's own words (drafts, waiting on you, sent, skipped,
// campaigns, active, paused) into a name or purpose (the scout-124 rule), and the fourteen figures
// are distinct numbers, so a figure read from the wrong key cannot pass by coincidence.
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
    grab(/^function sendWindow\(c\) \{[\s\S]*?^\}$/m, 'function sendWindow(c)'),
    grab(/^function campaigns\(\) \{[\s\S]*?^\}$/m, 'function campaigns()'),
  ];
  return new Function('S', `${parts.join('\n')}\nreturn { campaigns, sendWindow };`)(S);
}

const render = (rows, src) => lift({ campaigns: rows }, src).campaigns();
const windowOf = (c, src) => lift({ campaigns: [] }, src).sendWindow(c);
const card = (html, id) => {
  const i = html.indexOf(`id="camp${id}"`);
  assert.ok(i >= 0, `no card for campaign ${id}`);
  const start = html.lastIndexOf('<div class="card', i);
  const j = html.indexOf('<div class="card', i + 1);
  return html.slice(start, j < 0 ? undefined : j);
};

// pg serializes count(*) (bigint) as a string, as the real leg does.
const rows = [
  { id: 8, name: 'Beta run', purpose: 'Find early users', status: 'paused', created_at: '2026-03-04T10:15:00Z',
    drafts_total: '9', waiting_total: '4', sent_total: '3', skipped_total: '2',
    contacted: 6, replied: 5, needs_reply: 1,
    daily_cap: 31, ramp_days: 7, cap_now: 13, min_gap_min: 47, send_tz: 'Europe/Berlin',
    send_from_hour: 9, send_until_hour: 17, send_days: ['mon', 'tue', 'wed', 'thu', 'fri'],
    sent_24h: 11, last_sent: '2026-03-05T14:30:00Z' },
  { id: 7, name: 'Alpha run', purpose: null, status: 'active', created_at: '2026-02-01T08:00:00Z',
    drafts_total: '0', waiting_total: '0', sent_total: '0', skipped_total: '0',
    contacted: 0, replied: 0, needs_reply: 0,
    daily_cap: null, ramp_days: null, cap_now: null, min_gap_min: null, send_tz: null,
    send_from_hour: null, send_until_hour: null, send_days: null,
    sent_24h: 0, last_sent: null },
];

test('each card carries the four draft figures under their labels, the status tag and the name', () => {
  const c = card(render(rows), 8);
  assert.match(c, /<span>9 drafts<\/span>/);
  assert.match(c, /<span>4 waiting on you<\/span>/);
  assert.match(c, /<span>3 sent<\/span>/);
  assert.match(c, /<span>2 skipped<\/span>/);
  assert.match(c, /<span class="tag">Beta run<\/span>/);
  assert.match(c, /<span class="tag">paused<\/span>/);
  assert.match(c, /Find early users/);
});

test('each card carries the three people figures under the admin\'s own descriptions', () => {
  const c = card(render(rows), 8);
  assert.match(c, /<span>6 people contacted<\/span>/);
  assert.match(c, /<span>5 people replied<\/span>/);
  assert.match(c, /<span>1 needs a reply<\/span>/);
});

test('a campaign with no drafts shows real zeros, not blanks', () => {
  const c = card(render(rows), 7);
  assert.match(c, /<span>0 people contacted<\/span>/);
  assert.match(c, /<span>0 people replied<\/span>/);
  assert.match(c, /<span>0 needs a reply<\/span>/);
  assert.match(c, /<span>0 drafts<\/span>/);
  assert.match(c, /<span>0 waiting on you<\/span>/);
  assert.match(c, /<span>0 sent<\/span>/);
  assert.match(c, /<span>0 skipped<\/span>/);
});

test('the pace line carries the seven pace figures under the admin\'s own descriptions', () => {
  const c = card(render(rows), 8);
  assert.match(c, /<span>daily cap 31<\/span>/);
  assert.match(c, /<span>ramp \(days\) 7<\/span>/);
  assert.match(c, /<span>cap now 13<\/span>/);
  assert.match(c, /<span>minimum gap 47<\/span>/);
  assert.match(c, /<span>send window Europe\/Berlin 09-17 mon-fri<\/span>/);
  assert.match(c, /<span>sent, last 24h 11<\/span>/);
  assert.match(c, /<span>last sent \d{2}\/\d{2}, \d{2}:\d{2}<\/span>/);
});

test('a campaign with no policy shows the empty marker for each unset figure and a real 0 sent', () => {
  const c = card(render(rows), 7);
  for (const label of ['daily cap', 'ramp \\(days\\)', 'cap now', 'minimum gap', 'send window', 'last sent'])
    assert.match(c, new RegExp(`<span>${label} -</span>`), label);
  assert.match(c, /<span>sent, last 24h 0<\/span>/);
});

test('sendWindow words the rule exactly as the admin\'s send_window column does', () => {
  const w = (o) => windowOf({ send_tz: 'Z/Z', send_from_hour: 9, send_until_hour: 17, send_days: null, ...o });
  assert.equal(windowOf({ send_tz: null }), '-');
  assert.equal(w({}), 'Z/Z 09-17 every day');
  assert.equal(w({ send_from_hour: null, send_until_hour: null }), 'Z/Z any hour every day');
  assert.equal(w({ send_from_hour: 9, send_until_hour: null }), 'Z/Z any hour every day');
  assert.equal(w({ send_days: [] }), 'Z/Z 09-17 no day');
  assert.equal(w({ send_days: ['mon', 'tue', 'wed', 'thu', 'fri'] }), 'Z/Z 09-17 mon-fri');
  assert.equal(w({ send_days: ['mon', 'tue'] }), 'Z/Z 09-17 mon,tue');
  assert.equal(w({ send_days: ['mon', 'wed', 'fri'] }), 'Z/Z 09-17 mon,wed,fri');
  assert.equal(w({ send_days: ['mon', 'fri', 'sat', 'sun'] }), 'Z/Z 09-17 mon,fri-sun');
  assert.equal(w({ send_days: ['mon', 'xyz', 'tue'] }), 'Z/Z 09-17 mon,xyz,tue');
  assert.equal(w({ send_from_hour: 0, send_until_hour: 24 }), 'Z/Z 00-24 every day');
});

test('a campaign with no purpose shows the admin\'s empty marker', () => {
  assert.match(card(render(rows), 7), /<div class="note">-<\/div>/);
  assert.doesNotMatch(render(rows), /null|undefined/);
});

test('the pane is read-only: no button, no filter control', () => {
  const html = render(rows);
  assert.doesNotMatch(html, /<button/);
  assert.doesNotMatch(html, /onclick=/);
  assert.doesNotMatch(html, /<input|<select/);
});

test('the purpose is escaped: markup in it is shown as text', () => {
  const html = render([{ ...rows[0], purpose: '<b>bold</b> & "q"' }]);
  assert.match(html, /<div class="note">&lt;b&gt;bold&lt;\/b&gt; &amp; &quot;q&quot;<\/div>/);
  assert.doesNotMatch(html, /<b>bold<\/b>/);
});

test('the counts line counts the campaigns served', () => {
  assert.match(render(rows), /<span class="meta">2 campaigns<\/span>/);
  assert.match(render([rows[0]]), /<span class="meta">1 campaign<\/span>/);
});

test('cards come in the served order (newest first is the leg\'s business)', () => {
  const html = render(rows);
  assert.ok(html.indexOf('id="camp8"') < html.indexOf('id="camp7"'));
});

test('the empty state names how a campaign is created and renders no card', () => {
  const html = render([]);
  assert.match(html, /<div class="empty">No campaign yet\. A campaign is created on the admin form or with <code>soc campaign<\/code>\.<\/div>/);
  assert.doesNotMatch(html, /id="camp/);
  assert.match(html, /<span class="meta">0 campaigns<\/span>/);
});

test('index.html registers the campaigns tab after templates and the pane in render()', () => {
  assert.match(indexHtml, /\['templates','templates'\],\['campaigns','campaigns'\]\];/);
  assert.match(indexHtml, /\{ waiting, sent, leads, questions, inbound, people, templates, campaigns \}\)\[tab\]\(\)/);
});

test('mutant: the sent figure read from skipped_total fails the figures example', () => {
  const mutant = indexHtml.replace('esc(c.sent_total)', 'esc(c.skipped_total)');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 8), /<span>3 sent<\/span>/);
});

test('mutant: the purpose no longer esc()d fails the escape example', () => {
  const mutant = indexHtml.replace('esc(c.purpose)', 'c.purpose');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(render([{ ...rows[0], purpose: '<b>bold</b>' }], mutant), /&lt;b&gt;/);
});

test('mutant: the counts line miscounting fails the counts example', () => {
  const mutant = indexHtml.replace('${S.campaigns.length} campaign${', '${S.campaigns.length + 1} campaign${');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(render(rows, mutant), /<span class="meta">2 campaigns<\/span>/);
});

test('mutant: the empty purpose marker dropped fails the no-purpose example', () => {
  const mutant = indexHtml.replace("c.purpose ? esc(c.purpose) : '-'", 'esc(c.purpose)');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 7), /<div class="note">-<\/div>/);
});

test('mutant: the replied figure read from the contacted key fails the people-figures example', () => {
  const mutant = indexHtml.replace('esc(c.replied)', 'esc(c.contacted)');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 8), /<span>5 people replied<\/span>/);
});

test('mutant: the needs-a-reply span dropped fails the people-figures example', () => {
  const mutant = indexHtml.replace('<span>${esc(c.needs_reply)} needs a reply</span>', '');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 8), /needs a reply/);
});

test('mutant: cap now read from the sent_24h key fails the pace-line example', () => {
  const mutant = indexHtml.replace('esc(c.cap_now ?? \'-\')', 'esc(c.sent_24h ?? \'-\')');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 8), /<span>cap now 13<\/span>/);
});

test('mutant: the empty marker dropped for a NULL daily cap or NULL last sent fails the no-policy example', () => {
  const noCap = indexHtml.replace('esc(c.daily_cap ?? \'-\')', 'esc(c.daily_cap)');
  assert.notEqual(noCap, indexHtml);
  assert.doesNotMatch(card(render(rows, noCap), 7), /<span>daily cap -<\/span>/);
  const noLast = indexHtml.replace("c.last_sent ? esc(when(c.last_sent)) : '-'", 'esc(when(c.last_sent))');
  assert.notEqual(noLast, indexHtml);
  assert.doesNotMatch(card(render(rows, noLast), 7), /<span>last sent -<\/span>/);
});

test('mutant: sendWindow losing the any-hour arm fails the sendWindow example', () => {
  const mutant = indexHtml.replace("'any hour'", "'09-17'");
  assert.notEqual(mutant, indexHtml);
  assert.notEqual(windowOf({ send_tz: 'Z/Z', send_from_hour: null, send_until_hour: null, send_days: null }, mutant), 'Z/Z any hour every day');
});

test('mutant: sendWindow joining runs as commas instead of mon-fri fails the sendWindow example', () => {
  const mutant = indexHtml.replace('r.last - r.first >= 2', 'r.last - r.first >= 99');
  assert.notEqual(mutant, indexHtml);
  assert.notEqual(windowOf({ send_tz: 'Z/Z', send_from_hour: 9, send_until_hour: 17, send_days: ['mon', 'tue', 'wed', 'thu', 'fri'] }, mutant), 'Z/Z 09-17 mon-fri');
});

test('mutant: the pace line dropped from the card fails the pace-line example', () => {
  const mutant = indexHtml.replace('<span>send window ${esc(sendWindow(c))}</span>', '');
  assert.notEqual(mutant, indexHtml);
  assert.doesNotMatch(card(render(rows, mutant), 8), /send window/);
});
