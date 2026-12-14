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

const routes = {
  'GET /api/state': async () => ({
    waiting: await q(`select d.*, p.name as person_name from drafts d left join people p on p.id = d.target_person
                      where d.status in ('waiting','approved') order by d.id`),
    sent: await q(`select d.id, d.network, d.kind, d.body, d.sent_at, d.sent_url, d.target_note from drafts d
                   where d.status = 'sent' order by d.sent_at desc limit 50`),
    ledger: await q(`select * from ledger order by id desc limit 80`),
    questions: await q(`select qn.*, p.name as asker_name from questions qn left join people p on p.id = qn.asker order by qn.date desc, qn.id desc`),
    people: await q(`select p.*, (select count(*) from interactions i where i.person = p.id) as n from people p order by p.first_seen desc, p.name`),
    leads: await q(`select l.*, p.name, p.network, p.profile, p.headline,
                    floor(extract(epoch from now() - l.stage_at) / 86400)::int as days_in_stage
                    from leads l join people p on p.id = l.person
                    order by case l.stage when 'talking' then 0 when 'connected' then 1 when 'invited' then 2
                    when 'commented' then 3 when 'candidate' then 4 else 5 end, l.id`),
    inbound: await q(`select i.*, p.name as person_name from interactions i left join people p on p.id = i.person
                      where i.direction = 'in' order by i.ts desc limit 30`),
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
