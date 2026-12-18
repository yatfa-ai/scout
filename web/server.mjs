// Web approval screen. Listens on 127.0.0.1 ONLY. No dependencies besides pg.
// Core rule: the "send" button moves exactly ONE drafts row to approved.
// Publishing happens separately (outside this app) and only for approved rows.
import http from 'node:http';
import fs from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import { q, one } from '../lib/db.mjs';

const PORT = Number(process.env.PORT || 4177);
const page = fs.readFileSync(path.join(path.dirname(fileURLToPath(import.meta.url)), 'index.html'), 'utf8');

const json = (res, code, obj) => {
  res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8', 'Cache-Control': 'no-store' });
  res.end(JSON.stringify(obj));
};
const readBody = req => new Promise((resolve, reject) => {
  let s = '';
  req.on('data', d => s += d);
  req.on('end', () => {
    try { resolve(s ? JSON.parse(s) : {}); } catch (e) { reject(new Error('request body is not JSON')); }
  });
});

// THE WAITING LEG, with the campaign's HOLD computed by the database. An approved draft is not
// always about to be sent: `commands.approved` in bin/soc.mjs withholds it while its campaign is
// paused/done, while the campaign's send window is closed, and when the campaign's daily cap
// balance or minimum gap leaves no room. The screen has to say so, and every figure it says it
// with is computed HERE (the DB clock, `drafts.sent_at`), never by the browser. Nothing is gated:
// the stamp is informational, approve/unapprove stay allowed.
//
// The fragments below MIRROR bin/soc.mjs (CAMPAIGN_PACE_SQL, CAMPAIGN_EFFECTIVE_CAP_SQL,
// CAMPAIGN_SEND_WINDOW_SQL) and the hand-out's trailing `where` in commands.approved, and must
// change with them; web-django/social/campaign_pace.py is the same rule for the Django queue, and
// test/web-state-holds.test.mjs uses `soc approved` as the oracle. Same field names as the Django
// template reads: campaign_status, send_window_closed, pace_hold ('cap' | 'gap' | null), pace_cap,
// pace_sent_24h, pace_gap_min, pace_mins_since_last.
//   * the rank is `row_number() over (partition by campaign_id order by approved_at, id)` among the
//     approved drafts of ACTIVE campaigns with an OPEN window only (the hand-out's own filters
//     come first), so it is NOT a rank over every approved draft;
//   * daily_cap 0 is a measured zero that holds everything, NULL never holds;
//   * a campaign that never sent has no pace row: sent_24h reads 0, mins_since_last stays NULL and
//     the gap is skipped (never read as 0); the gap is `>=` inclusive;
//   * no send_tz means no window (never closed); until-hour is exclusive.
const PACE_SQL = `select campaign_id,
         count(*) filter (where sent_at > now() - interval '24 hours')::int as sent_24h,
         min(sent_at) as first_sent_at,
         floor(extract(epoch from (now() - max(sent_at))) / 60)::int as mins_since_last
    from drafts
   where status = 'sent' and campaign_id is not null
   group by campaign_id`;
const EFFECTIVE_CAP_SQL = `case when c.ramp_days is null then c.daily_cap
                                else (c.daily_cap::bigint
                                      * least(greatest(1, coalesce(floor(extract(epoch from (now() - p.first_sent_at)) / 86400)::int + 1, 1)),
                                              c.ramp_days)
                                      + c.ramp_days - 1) / c.ramp_days
                           end`;
const SEND_WINDOW_SQL = `(c.send_tz is null
                          or ((extract(hour from now() at time zone c.send_tz) >= coalesce(c.send_from_hour, 0)
                               and extract(hour from now() at time zone c.send_tz) < coalesce(c.send_until_hour, 24))
                              and (c.send_days is null
                                   or (array['mon','tue','wed','thu','fri','sat','sun'])[extract(isodow from now() at time zone c.send_tz)::int] = any(c.send_days))))`;
// WHAT ALREADY HAPPENED WITH THIS PERSON, worded by the database exactly as the Django queue's
// card words it (web-django/social/views.py: EARLIER_MESSAGE, _earlier_segment, _prior_contact):
// the person's `interactions` rows grouped by (direction, campaign of the message's DRAFT —
// `i2.draft_id` -> `drafts.campaign_id`, the card's rule, two LEFT joins so a reply with no draft
// and a pre-campaign message land in the campaign-less group instead of dropping out), each group
// worded `{count} {noun} ({campaign})` — «sent» never inflects, «reply»/«replies» by count, the
// suffix dropped when the group names no campaign — joined with ", ". Groups ordered by their
// latest stamp ASC, then direction, then campaign name: a DISPLAY order, never a clock — `ts` is
// free text, so this is a text sort under the database's own collation, and where that collation
// puts an approximate leading-«~» stamp is family-dependent (after every plain stamp under a C
// family, digit-ordered under glibc locales, before them under ICU root — views.py's
// `_prior_contact` scopes its own «sorts after every plain one» to C.UTF-8). Postgres' default
// NULLS LAST puts the campaign-less group after named ones at equal ts. Both approval screens
// read the same database, so they agree word for word under ANY collation. string_agg over no
// groups is NULL — the honest null for a person never contacted and
// for a draft naming nobody, exactly `_contact_for`'s (None, None, None). The card deliberately
// groups a message through its DRAFT although every message has carried its own `campaign_id`
// since the schema backfill: the Django card's rule predates the column, and this statement
// mirrors the card so the two approval screens agree word for word.
const PRIOR_CONTACT_SQL = `
    select string_agg(g.cnt::text || ' '
                        || case g.direction
                             when 'out' then 'sent'
                             when 'in' then case when g.cnt = 1 then 'reply' else 'replies' end
                             else g.direction   -- deliberately dead: schema.sql CHECKs direction in ('out','in'); kept to mirror views.py's EARLIER_MESSAGE.get(direction, ...) fallback
                           end
                        || case when g.cname is not null and g.cname <> '' then ' (' || g.cname || ')' else '' end,
                      ', '
                      order by g.last_ts, g.direction, g.cname) as earlier
      from (select count(*) as cnt, max(i2.ts) as last_ts, i2.direction, c2.name as cname
              from interactions i2
              left join drafts d2 on d2.id = i2.draft_id
              left join campaigns c2 on c2.id = d2.campaign_id
             where i2.person = d.target_person
             group by i2.direction, c2.name) g`;
// `person_channels` is the "Reached on" source the people and leads legs serve (people.network
// union every contact_points.channel of the person, ANY status, distinct, sorted) as a correlated
// subselect on `pe`: no join, so no fan-out. The card's recipient reads «for Ann (email, linkedin)»
// from it, falling back to `person_network` (kept unchanged) when it is empty; a draft naming
// nobody has no `pe` row, so `person_name` is null and the array is empty.
const WAITING_SQL = `
  select d.*, pe.name as person_name,
         pe.network as person_network,
         coalesce((select array_agg(distinct u.channel order by u.channel)
                     from (select pe.network as channel
                           union select cp.channel from contact_points cp where cp.person = pe.id) u
                    where u.channel is not null), '{}') as person_channels,
         c.name as campaign_name,
         e.earlier as earlier,
         c.status as campaign_status,
         (c.id is not null and not coalesce(${SEND_WINDOW_SQL}, false)) as send_window_closed,
         case when c.id is not null then coalesce(p.sent_24h, 0) end as pace_sent_24h,
         p.mins_since_last as pace_mins_since_last,
         c.min_gap_min as pace_gap_min,
         ec.cap as pace_cap,
         case when rk.rn is not null and ec.cap is not null and rk.rn > ec.cap - coalesce(p.sent_24h, 0) then 'cap'
              when rk.rn is not null and c.min_gap_min is not null and p.mins_since_last is not null
                   and p.mins_since_last < c.min_gap_min then 'gap'
         end as pace_hold
    from drafts d
    left join people pe on pe.id = d.target_person
    left join campaigns c on c.id = d.campaign_id
    left join (${PACE_SQL}) p on p.campaign_id = d.campaign_id
    left join lateral (select (${EFFECTIVE_CAP_SQL})::int as cap) ec on true
    left join (select d2.id, row_number() over (partition by d2.campaign_id order by d2.approved_at, d2.id) as rn
                 from drafts d2
                 join campaigns c on c.id = d2.campaign_id
                where d2.status = 'approved' and c.status = 'active' and ${SEND_WINDOW_SQL}) rk on rk.id = d.id
    left join lateral (${PRIOR_CONTACT_SQL}) e on true
   where d.status in ('waiting','approved')
   order by d.id`;

const routes = {
  'GET /api/state': async () => ({
    waiting: await q(WAITING_SQL),
    sent: await q(`select d.id, d.network, d.kind, d.body, d.sent_at, d.sent_url, d.target_note from drafts d
                   where d.status = 'sent' order by d.sent_at desc limit 50`),
    ledger: await q(`select * from ledger order by id desc limit 80`),
    questions: await q(`select qn.*, p.name as asker_name from questions qn left join people p on p.id = qn.asker order by qn.date desc, qn.id desc`),
    // The PEOPLE pane: every person, newest first (the pane's own ordering, deliberately not the
    // admin's -created_at), with the admin's three turn annotations — one definition each, so a
    // figure here cannot disagree with `PeopleAdmin.turn` / `PeopleAdmin.last_sent`
    // (web-django/social/admin.py `_last_direction`, `_has_open_draft`, `_last_sent_at`) or with
    // `soc needs-reply` / `soc waiting-on-them` (bin/soc.mjs, whose `ls` lateral is the
    // `last_sent_at` one verbatim). `last_direction` is the direction of the latest message
    // (`direction` is NOT NULL, so NULL <=> no message either way); it is LEFT-joined, unlike soc's
    // inner lateral, because this pane keeps every person, including the ones nobody has written to.
    // "Latest" is a TEXT sort (`ts desc, id desc`): `interactions.ts` is a free-text stamp, so it is
    // never cast to timestamptz (a UTC-naive stamp cast reads in the server's timezone). `has_open_draft`
    // spells `queue.OPEN_STATUSES` (waiting, approved) inline, as every query here does. The four
    // turn words are worded in the browser from the first two; `last_sent_at` is NULL when never sent.
    // `channels` is the "Reached on" column's source: the person's distinct channels, `people.network`
    // plus every `contact_points.channel` of theirs in ANY status (bounced and opted_out included: it
    // says where a person is filed, not whether to write — as `ContactChannelFilter` and
    // `soc people --network` do), sorted by name, built in this statement (no per-row query).
    // `has_own_contact_point` is the "contact point" select's source: false when NO contact point
    // exists on the person's OWN network (`people.network`), a contact point of any status counting
    // as present — the NoContactPointFilter / `soc people --no-contact-point` rule. A correlated
    // subselect, so no join and no fan-out; the browser keeps `=== false` rows only.
    people: await q(`select p.*, (select count(*) from interactions i where i.person = p.id) as n,
                            li.direction as last_direction,
                            exists (select 1 from drafts d where d.target_person = p.id and d.status in ('waiting','approved')) as has_open_draft,
                            ls.last_sent_at,
                            coalesce((select array_agg(distinct u.channel order by u.channel)
                                        from (select p.network as channel
                                              union select cp.channel from contact_points cp where cp.person = p.id) u
                                       where u.channel is not null), '{}') as channels,
                            exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = p.network) as has_own_contact_point
                       from people p
                       left join lateral (select i.direction from interactions i where i.person = p.id
                                           order by i.ts desc, i.id desc limit 1) li on true
                       left join lateral (select max(d.sent_at) as last_sent_at from drafts d
                                           where d.target_person = p.id and d.status = 'sent') ls on true
                      order by p.first_seen desc, p.name`),
    // `channels` is the same "Reached on" source the people leg serves (people.network union every
    // contact_points.channel of the person, ANY status, distinct, sorted), as a correlated
    // subselect: no join, so no fan-out and one row per lead. The Leads tab words a "Reached on"
    // line from it only when the person has more than one channel.
    leads: await q(`select l.*, p.name, p.network, p.profile, p.headline,
                    floor(extract(epoch from now() - l.stage_at) / 86400)::int as days_in_stage,
                    (l.deferred_until - current_date)::int as days_until_due,
                    coalesce((select array_agg(distinct u.channel order by u.channel)
                                from (select p.network as channel
                                      union select cp.channel from contact_points cp where cp.person = p.id) u
                               where u.channel is not null), '{}') as channels
                    from leads l join people p on p.id = l.person
                    order by case l.stage when 'talking' then 0 when 'connected' then 1 when 'invited' then 2
                    when 'commented' then 3 when 'candidate' then 4 else 5 end, l.id`),
    // WHAT EACH REPLY ANSWERS, worded by the database exactly as the admin's column words it
    // (web-django/social/admin.py `InteractionsAdmin.in_reply_to_name`, the parent's own
    // `Interactions.__str__`: `{ts} {network} {direction}/{kind}`). This leg is the pane the
    // web screen's `inbound` tab renders — the admin's «replies to us» pane-parallel — and a
    // reply's parent can never be IN it (the leg filters `direction = 'in'`, a parent is an out
    // row), so the label is joined here, server-side: `in_reply_to` rides every row of `i.*`
    // and only this query can resolve it to the row it names. `ts`, `network`, `direction` and
    // `kind` are all NOT NULL on `interactions`, so the concatenation is NULL iff the left join
    // misses — the honest null for a reply that threads to nothing, exactly the rows the
    // admin's column leaves empty. `in_reply_to` REFERENCES interactions(id) with no ON DELETE,
    // so the join cannot dangle.
    inbound: await q(`select i.*, p.name as person_name,
                             pir.ts || ' ' || pir.network || ' ' || pir.direction || '/' || pir.kind as in_reply_to_name
                        from interactions i
                        left join people p on p.id = i.person
                        left join interactions pir on pir.id = i.in_reply_to
                       where i.direction = 'in' order by i.ts desc limit 30`),
    // The TEMPLATES pane: the Django page's own queryset (web-django/social/views.py#templates_page,
    // `queue.OPEN_STATUSES` = waiting + approved, by id; a `draft` template is not listed). The
    // campaign label is worded by the database exactly as `Campaigns.__str__` words it
    // (`{name} [{status}]`), minted once here and never re-spelled in the browser.
    // `templates.campaign_id` is NOT NULL, so the inner join is exact.
    templates: await q(`select t.id, t.campaign_id, t.name, t.network, t.kind, t.body, t.status, t.approved_at,
                               c.name || ' [' || c.status || ']' as campaign_label
                          from templates t join campaigns c on c.id = t.campaign_id
                         where t.status in ('waiting','approved')
                         order by t.id`),
    // The CAMPAIGNS pane: one row per campaign, newest first (`CampaignsAdmin.ordering` is
    // `('-created_at',)`), with the admin's own fourteen figures in two halves: the seven
    // progress figures and the seven pace figures (the sending policy and its pace state). The
    // first four progress figures —
    // `CampaignsAdmin.get_queryset`'s `drafts_total` = Count('drafts') and `waiting_total` /
    // `sent_total` / `skipped_total` = Count('drafts', filter=Q(drafts__status=...)) — are the
    // same aggregates over the one reverse relation, so a figure here cannot disagree with the
    // admin's column. The LEFT join keeps a campaign with no drafts as real 0s (a count over no
    // rows is already 0, no coalesce). The other three — `contacted` / `replied` / `needs_reply`,
    // the admin's `people contacted` / `people replied` / `needs a reply` — are `soc progress()`'s
    // `pp` people lateral VERBATIM (bin/soc.mjs; its definitions are copied from the Django admin's
    // `_contacted_in` / `_replied_in` / `_awaiting_reply_people`, pinned by test/soc-progress.test.mjs
    // and web-django/tests/test_admin_campaigns.py: change them together). They are attributed by
    // PERSON, so the sum over campaigns is not a count of people. `pp` is an aggregate: exactly
    // one row per campaign, so max() of its figure is the value itself — it is there only because
    // Postgres sees functional dependency through `group by c.id` on the table's primary key and
    // not on a lateral subquery's output columns. THE PACE HALF — the admin's `daily cap`, `ramp
    // (days)`, `cap now`, `minimum gap`, `send window`, `sent, last 24h` and `last sent` — rides
    // the file's OWN mirrored constants above: `p` is PACE_SQL (one row per campaign that has sent,
    // so `sent_24h` is coalesced to a real 0 and max() is the slice-51 group-by rule again) and
    // `cap_now` is EFFECTIVE_CAP_SQL verbatim, the very cap `soc approved` hands out against
    // (never-sent reads day 1, as `social.campaign_cap.cap_now(None)` does). PACE_SQL carries no
    // last sent stamp, so `last_sent` is `max(d.sent_at)` over the drafts already joined, filtered
    // to sent: bin/soc.mjs CAMPAIGN_PACE_SQL's `last_sent_at` and the admin's
    // `Max('drafts__sent_at', filter=Q(drafts__status='sent'))`. The raw policy columns
    // (`daily_cap`, `ramp_days`, `min_gap_min`, `send_tz`, `send_from_hour`, `send_until_hour`,
    // `send_days`) ride as stored and the browser words `send window`; whether the window is open
    // right now is not served here (a state, not a verdict: the per-draft `held` stamps and
    // `soc pace --campaign`). `purpose` is the one nullable text column; the browser words its
    // empty marker. Read-only: this is the whole of the Node screen's campaign surface.
    campaigns: await q(`select c.id, c.name, c.purpose, c.status, c.created_at,
                               c.daily_cap, c.ramp_days, c.min_gap_min, c.send_tz,
                               c.send_from_hour, c.send_until_hour, c.send_days,
                               count(d.id) as drafts_total,
                               count(d.id) filter (where d.status = 'waiting') as waiting_total,
                               count(d.id) filter (where d.status = 'sent') as sent_total,
                               count(d.id) filter (where d.status = 'skipped') as skipped_total,
                               max(pp.contacted) as contacted,
                               max(pp.replied) as replied,
                               max(pp.needs_reply) as needs_reply,
                               coalesce(max(p.sent_24h), 0) as sent_24h,
                               max((${EFFECTIVE_CAP_SQL})::int) as cap_now,
                               max(d.sent_at) filter (where d.status = 'sent') as last_sent
                          from campaigns c left join drafts d on d.campaign_id = c.id
                          left join (${PACE_SQL}) p on p.campaign_id = c.id
                          left join lateral (
                               select count(*)::int as contacted,
                                      (count(*) filter (where exists (select 1 from interactions r
                                                                       where r.person = p.id and r.direction = 'in'
                                                                         and (r.campaign_id = c.id or r.campaign_id is null))))::int as replied,
                                      (count(*) filter (where exists (select 1 from (select l.direction from interactions l
                                                                                      where l.person = p.id
                                                                                      order by l.ts desc, l.id desc limit 1) li
                                                                       where li.direction = 'in')
                                                          and not exists (select 1 from drafts o
                                                                           where o.target_person = p.id and o.status in ('waiting', 'approved'))))::int as needs_reply
                                 from people p
                                where exists (select 1 from drafts s
                                               where s.target_person = p.id and s.campaign_id = c.id and s.status = 'sent')
                                   or exists (select 1 from interactions o2
                                               where o2.person = p.id and o2.direction = 'out' and o2.campaign_id = c.id)) pp on true
                         group by c.id
                         order by c.created_at desc`),
    // THE NETWORK VOCABULARY, read-only: the channels table itself (schema.sql), one row per
    // channel with the label its row carries, `order by name` — the words the waiting, leads,
    // inbound and templates panes word their network tags with. It replaces the screen's
    // three-literal `const NET`, so an operator-added channel (its writers are the operator's
    // SQL and the backup restore — no command, and deliberately no route here: the seven-endpoint
    // parity surface, knowledge scout-2, is unchanged) is worded with its own label instead of
    // rendering "undefined". A name the served vocabulary does not know renders raw in the
    // browser (web/index.html `netLabel`) — what a page loaded before the channel was added
    // shows until its next reload. Names are CHECK-constrained lowercase tokens, so the served
    // order is the same under any collation.
    channels: await q(`select name, label from channels order by name`),
  }),

  // Approve applies strictly to one draft; no other row is touched.
  'POST /api/approve': async ({ id }) => one(
    `update drafts set status = 'approved', approved_at = now() where id = $1 and status = 'waiting' returning id, status`, [id]),
  'POST /api/unapprove': async ({ id }) => one(
    `update drafts set status = 'waiting', approved_at = null where id = $1 and status = 'approved' returning id, status`, [id]),
  'POST /api/edit': async ({ id, body }) => one(
    `update drafts set body = $2, status = 'waiting', approved_at = null where id = $1 and status in ('waiting','approved') returning id, status`, [id, body]),
  'POST /api/skip': async ({ id, reason }) => one(
    `update drafts set status = 'skipped', skip_reason = $2 where id = $1 and status in ('waiting','approved') returning id, status`, [id, reason || null]),

  // A template's TEXT is approved once, one row at a time (web-django/social/queue.py
  // approve_template / unapprove_template, verbatim): the status precondition is in the WHERE,
  // the stamp is the database's clock, and a refusal is the same no-change envelope. A `draft`
  // template is not approvable. Nothing here creates a draft or sends anything.
  'POST /api/template-approve': async ({ id }) => one(
    `update templates set status = 'approved', approved_at = now() where id = $1 and status = 'waiting' returning id, status`, [id]),
  'POST /api/template-unapprove': async ({ id }) => one(
    `update templates set status = 'waiting', approved_at = null where id = $1 and status = 'approved' returning id, status`, [id]),
};

http.createServer(async (req, res) => {
  try {
    const key = `${req.method} ${req.url.split('?')[0]}`;
    if (key === 'GET /') { res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' }); return res.end(page); }
    const h = routes[key];
    if (!h) return json(res, 404, { error: 'no such route' });
    const result = await h(req.method === 'POST' ? await readBody(req) : {});
    json(res, 200, result ?? { error: 'nothing changed (wrong status)' });
  } catch (e) {
    json(res, 500, { error: e.message });
  }
}).listen(PORT, '127.0.0.1', () => console.log(`scout: http://127.0.0.1:${PORT}`));
