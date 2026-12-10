// Restore from JSONL backups (addons, people, campaigns, drafts, interactions, questions, ledger, leads) written by `soc export`.
// Reads SCOUT_DATA_DIR (default ./data) or --dir <path>. Safe to re-run: existing rows are kept.
import fs from 'node:fs';
import path from 'node:path';
import { pool, q, close, dataDir } from '../lib/db.mjs';

const i = process.argv.indexOf('--dir');
const dir = i >= 0 ? process.argv[i + 1] : dataDir;

const read = f => {
  const file = path.join(dir, f + '.jsonl');
  if (!fs.existsSync(file)) { console.error(`no file ${file}, skipping`); return []; }
  const text = fs.readFileSync(file, 'utf8').trim();
  return text ? text.split('\n').map(l => JSON.parse(l)) : [];
};

const cli = await pool.connect();
try {
  await cli.query('begin');

  // addons first: the registry is the add-on's identity plus the operator's stop, and nothing
  // else in the dump points at it, so it restores before anything that could be handed out.
  // `soc export` is `select *`, so a new table or column rides out for free; a restore leg is the
  // half that has to be written, and without it the registry came back EMPTY with exit 0 (the
  // dropped-column class the ledger leg below enumerates). `enabled`, the reason and the stamp are
  // carried verbatim, so a paused add-on is still paused after a restore -- and so are `daily_cap`
  // and `min_gap_min`, which are that same class once more: measured with the two columns left out
  // of this explicit list, the restore exited 0 and silently returned every add-on to UNLIMITED,
  // the direction that loses the operator's own ceiling. `created_at` comes from the dump rather
  // than the column default, like the other legs. `on conflict (name) do nothing`: the restore
  // stays re-runnable, and an add-on already registered in this database keeps its current flag
  // and limits -- a dump must not resume an add-on the operator has since paused here, nor raise
  // a cap they have since lowered.
  for (const r of read('addons')) {
    await cli.query(
      `insert into addons (name,enabled,note,disabled_reason,disabled_at,created_at,daily_cap,min_gap_min)
       values ($1,$2,$3,$4,$5,$6,$7,$8) on conflict (name) do nothing`,
      [r.name, r.enabled, r.note ?? null, r.disabled_reason ?? null, r.disabled_at ?? null, r.created_at,
       r.daily_cap ?? null, r.min_gap_min ?? null]);
  }

  for (const p of read('people')) {
    await cli.query(
      `insert into people (id,name,network,profile,headline,followers,segment,relevance,first_seen,status)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) on conflict (id) do nothing`,
      [p.id, p.name, p.network, p.profile, p.headline, p.followers, p.segment, p.relevance, p.first_seen, p.status]);
  }

  // campaigns before drafts: drafts.campaign_id points at them. Ids are kept (so each draft's
  // campaign_id still names the same campaign), the sequence moves past them. `created_at` is
  // carried from the dump rather than left to the column default, like the other restore legs:
  // a restored campaign keeps the day it was started.
  //
  // `daily_cap` and `min_gap_min` ride in this explicit column list for the same reason the two
  // limit columns ride in the addons leg above: `soc export` is `select *`, so both are in every
  // dump, and a restore that left them out answered exit 0 with every campaign back to UNLIMITED
  // -- the direction that loses the operator's own ceiling. A dump written before the columns
  // existed restores them as NULL, the honest reading of a limit nobody set.
  for (const r of read('campaigns')) {
    await cli.query(
      `insert into campaigns (id,name,purpose,status,created_at,daily_cap,min_gap_min) values ($1,$2,$3,$4,$5,$6,$7) on conflict (id) do nothing`,
      [r.id, r.name, r.purpose ?? null, r.status, r.created_at, r.daily_cap ?? null, r.min_gap_min ?? null]);
  }
  await cli.query(`select setval(pg_get_serial_sequence('campaigns','id'), max(id)) from campaigns having max(id) is not null`);

  // drafts before interactions: interactions.draft_id points at them, and drafts.fail_addon points
  // at addons (the first leg above). Ids are kept, the sequence moves past them. `fail_addon` is
  // in this explicit list because `soc export` is `select *`: left out, a restore would silently
  // return every attributed failure to NULL with exit 0 -- the dropped-column class the ledger leg
  // below enumerates. A dump written before the column existed restores it as NULL, the honest
  // reading of an author nobody recorded. One leg moves, same failure class: a dump missing
  // addons.jsonl whose drafts name add-ons used to pass this leg and roll back on
  // interactions_addon_fkey at the interactions leg; it now rolls back here on
  // drafts_fail_addon_fkey -- the whole restore still rolls back with exit 1 either way.
  const draftCols = ['id', 'network', 'kind', 'status', 'target_person', 'target_url', 'target_note', 'body', 'facts',
    'question', 'created_at', 'approved_at', 'sent_at', 'sent_url', 'skip_reason', 'campaign_id',
    'fail_reason', 'failed_at', 'fail_addon'];
  for (const r of read('drafts')) {
    await cli.query(
      `insert into drafts (${draftCols}) values (${draftCols.map((_, n) => '$' + (n + 1))}) on conflict (id) do nothing`,
      draftCols.map(c => r[c] ?? null));
  }
  await cli.query(`select setval(pg_get_serial_sequence('drafts','id'), max(id)) from drafts having max(id) is not null`);

  const inter = read('interactions');
  for (const r of inter) {           // insert without in_reply_to first, so row order does not matter
    await cli.query(
      `insert into interactions (id,ts,network,direction,kind,person,post_url,parent_url,text,draft_id,draft_ref,stats,note,addon)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14) on conflict (id) do nothing`,
      [r.id, r.ts, r.network, r.direction, r.kind, r.person, r.post_url, r.parent_url ?? null, r.text,
       r.draft_id ?? null, r.draft_ref ?? r.draft ?? null, r.stats ? JSON.stringify(r.stats) : null, r.note ?? null,
       r.addon ?? null]);
  }
  for (const r of inter.filter(x => x.in_reply_to)) {
    await cli.query(`update interactions set in_reply_to = $2 where id = $1`, [r.id, r.in_reply_to]);
  }

  for (const r of read('questions')) {
    await cli.query(
      `insert into questions (id,date,network,asker,asker_role,to_us,question,context,source,url,topic,yatfa_answer,status)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13) on conflict (id) do nothing`,
      [r.id, r.date, r.network, r.asker, r.asker_role, r.to_us, r.question, r.context, r.source, r.url, r.topic, r.yatfa_answer, r.status]);
  }

  // ledger rows keep their ids; the serial sequence is moved past them so the next `soc sent` does not collide.
  // `addon` rides in both column lists here and above: both legs are EXPLICIT, so a column left out of
  // them is dropped on restore with exit 0 and no warning — the class this project has paid for six
  // times (scout-20/34 ledger, scout-57/62 drafts, scout-14/61 leads, scout-99 campaigns, scout-110,
  // scout-119 addons.daily_cap/min_gap_min).
  // The `addons` leg above runs first, so the foreign key on the name is already satisfied.
  for (const r of read('ledger')) {
    await cli.query(
      `insert into ledger (id,at,network,topic,url,outcome,addon) values ($1,$2,$3,$4,$5,$6,$7) on conflict (id) do nothing`,
      [r.id, r.at, r.network, r.topic, r.url, r.outcome, r.addon ?? null]);
  }
  await cli.query(`select setval(pg_get_serial_sequence('ledger','id'), max(id)) from ledger having max(id) is not null`);

  // leads: one per person (leads_person_uniq), so a lead already in the database is kept as is.
  for (const r of read('leads')) {
    await cli.query(
      `insert into leads (id,person,stage,source_url,pain,next_step,created_at,updated_at)
       values ($1,$2,$3,$4,$5,$6,$7,$8) on conflict do nothing`,
      [r.id, r.person, r.stage, r.source_url ?? null, r.pain ?? null, r.next_step ?? null, r.created_at, r.updated_at ?? r.created_at]);
  }
  await cli.query(`select setval(pg_get_serial_sequence('leads','id'), max(id)) from leads having max(id) is not null`);

  await cli.query('commit');
  const c = await q(`select (select count(*) from people) p, (select count(*) from interactions) i,
                            (select count(*) from questions) qn, (select count(*) from ledger) l,
                            (select count(*) from drafts) d, (select count(*) from leads) ld,
                            (select count(*) from campaigns) c, (select count(*) from addons) a`);
  console.log('imported:', JSON.stringify(c[0]));
} catch (e) {
  await cli.query('rollback');
  console.error('rolled back:', e.message);
  process.exitCode = 1;
} finally {
  cli.release();
  await close();
}
