// Restore from JSONL backups (channels, addons, people, posts, contact_points, campaigns, templates, drafts, interactions, questions, ledger, leads, unrecorded_sends) written by `soc export`,
// or load records an operator wrote themselves in the same shape (README: "Importing your own records"):
// people, posts, campaigns, drafts, templates and interactions may all arrive without an id (an interaction
// without one is past contact history: its id is derived, see lib/interaction-id.mjs).
// Reads SCOUT_DATA_DIR (default ./data) or --dir <path>. Safe to re-run: existing rows are kept.
import fs from 'node:fs';
import path from 'node:path';
import { pool, q, close, dataDir } from '../lib/db.mjs';
import { interactionId } from '../lib/interaction-id.mjs';
import { POST_KINDS } from '../lib/posts.mjs';
import { placeholderProblem, TEMPLATE_KINDS } from '../lib/template.mjs';
import { channelNames } from '../lib/channels.mjs';

const i = process.argv.indexOf('--dir');
const dir = i >= 0 ? process.argv[i + 1] : dataDir;

// Line numbers are the file's own (1-based), so a refusal can name the line a bad record sits on even
// when the file opens with a blank one: trim() eats that blank, so the first record's line is counted
// from the newlines trimStart() removed.
const readLines = f => {
  const file = path.join(dir, f + '.jsonl');
  if (!fs.existsSync(file)) { console.error(`no file ${file}, skipping`); return []; }
  const raw = fs.readFileSync(file, 'utf8');
  const text = raw.trim();
  if (!text) return [];
  const firstLine = (raw.slice(0, raw.length - raw.trimStart().length).match(/\n/g) ?? []).length + 1;
  return text.split('\n').map((l, n) => ({ line: firstLine + n, row: JSON.parse(l) }));
};
const read = f => readLines(f).map(x => x.row);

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

  // channels before people (and before drafts, interactions and templates): all four of those
  // `network` columns carry a foreign key to channels(name), so a person naming a custom channel
  // cannot come back until the channel does. Same terms as the addons leg: `soc export` is
  // `select *`, so every column is in the dump and this leg is the half that has to exist --
  // without it the dump's channels are simply never written: exit 0, the seeds the schema wrote
  // still there, and every channel that existed only in the dump gone, which the people leg then
  // rolls the whole import back over (measured: test/channels.test.mjs deletes a dump-only channel
  // before the restore). `on conflict (name) do nothing`: the restore stays re-runnable, and the
  // seed rows this schema wrote are kept -- a dump must not overwrite a label the operator has
  // since corrected here.
  for (const r of read('channels')) {
    await cli.query(
      `insert into channels (name,label,created_at)
       values ($1,$2,$3) on conflict (name) do nothing`,
      [r.name, r.label ?? null, r.created_at]);
  }

  // `attributes` rides in the explicit column list because `soc export` is `select *`: left out, a
  // restore would drop every person's per-target values with exit 0. It is bound as JSON text, as the
  // interactions leg binds `stats`, and an absent key (a dump written before the column existed, or
  // an operator-written record) restores as `{}`: the column is NOT NULL, so an explicit NULL would
  // roll the whole import back.
  //
  // `status` is the one other column the minimal operator record leaves out (README: "Importing your own
  // records"), and it is NOT NULL: an absent key arrives as an explicit NULL, which overrides the
  // column default and rolls the whole import back. So the default is written here, where the record
  // can actually take it; a record that carries a status is inserted exactly as before.
  //
  // `created_at` is the dump's own value, like the other legs (an absent key is now()); a re-run keeps an
  // existing row's, because the insert stays `on conflict (id) do nothing`.
  // The ids this run actually inserted (rowCount 1): a person already in the database is left alone, and
  // only a new one gets the network contact point filed after the contact_points leg below.
  const newPeople = [];
  for (const { line, row: p } of readLines('people')) {
    if (p.addon != null && !(await cli.query(`select 1 from addons where name = $1`, [p.addon])).rows.length) {
      throw new Error(`people.jsonl line ${line}: add-on "${p.addon}" is not in addons.jsonl and not in this database`);
    }
    const insertedPerson = await cli.query(
      `insert into people (id,name,network,profile,headline,followers,segment,relevance,first_seen,status,attributes,
                           location,timezone,role,company,job_hunting,researched_at,addon,created_at)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,$14,$15,$16,$17,$18,coalesce($19::timestamptz,now()))
       on conflict (id) do nothing`,
      [p.id, p.name, p.network, p.profile, p.headline, p.followers, p.segment, p.relevance, p.first_seen,
       p.status ?? 'watching', JSON.stringify(p.attributes ?? {}),
       // Person research (schema.sql): an absent key is NULL ("not researched"), and researched_at is
       // the dump's own value, never now(). A wrong JSON type (job_hunting "yes") is refused by
       // Postgres and rolls the whole import back.
       p.location, p.timezone, p.role, p.company, p.job_hunting, p.researched_at,
       // Add-on attribution (`people.addon`): in the explicit list because `soc export` is `select *`.
       // It must name an add-on from addons.jsonl (the first leg) or already registered here (checked
       // above), else the import rolls back naming the line, as the posts leg does for `posts.addon`.
       p.addon ?? null,
       // `created_at` is the dump's own value (when the person entered the ledger), never the restore
       // time: the People admin orders by it. It is NOT NULL, so an absent
       // key (an operator-written record) must reach the column as now() through coalesce, not as an
       // explicit NULL, which would roll the whole import back.
       p.created_at ?? null]);
    if (insertedPerson.rowCount === 1) newPeople.push(p.id);
  }

  // posts after people: posts.person points at them. STORAGE ONLY, like the table (schema.sql).
  // `soc export` is `select *`, so every column is in the dump and this EXPLICIT column list is the
  // half that has to name them all: a column left out is dropped on restore with exit 0 (the class
  // the ledger leg below enumerates). A post WITH an id is a restore: ids are kept, the sequence
  // moves past them, the stamps (`collected_at`, `published_at`) are the dump's own and
  // a NULL `published_at` stays NULL -- never now(). A post WITHOUT an id is one the operator wrote:
  // `person`, `url` and `kind` are required, everything else is optional (`collected_at` -> now), and
  // it is inserted by url. Both shapes are `on conflict (url) do nothing`, so a re-run inserts 0 and a
  // post already in this database is kept as it is. `addon` (who attributed the post, optional, NULL
  // when absent) must name an add-on in addons.jsonl (the first leg) or already in this database, else the
  // import rolls back naming the line. `person` must exist (people leg above, or already
  // in this database) and `kind` must be one of POST_KINDS: a bad record rolls the whole import back
  // naming the line, never a raw CHECK or foreign-key error.
  let skippedPosts = 0;
  const postText = ['person', 'url', 'kind', 'text', 'parent_url', 'addon'];
  for (const { line, row: r } of readLines('posts').sort((a, b) => (a.row.id == null) - (b.row.id == null))) {
    const where = `posts.jsonl line ${line}`;
    for (const k of ['person', 'url', 'kind']) {
      if (typeof r[k] !== 'string' || r[k].trim() === '') throw new Error(`${where}: a post needs a non-empty "${k}"`);
    }
    for (const k of postText) {
      if (r[k] != null && typeof r[k] !== 'string') throw new Error(`${where}: "${k}" must be a string`);
    }
    if (!POST_KINDS.includes(r.kind)) throw new Error(`${where}: kind "${r.kind}": expected ${POST_KINDS.join(', ')}`);
    for (const k of ['reactions', 'comments']) {
      if (r[k] != null && !(Number.isInteger(r[k]) && r[k] >= 0)) throw new Error(`${where}: "${k}" must be a non-negative whole number`);
    }
    if (!(await cli.query(`select 1 from people where id = $1`, [r.person])).rows.length) {
      throw new Error(`${where}: person "${r.person}" is not in people.jsonl and not in this database`);
    }
    if (r.addon != null && !(await cli.query(`select 1 from addons where name = $1`, [r.addon])).rows.length) {
      throw new Error(`${where}: add-on "${r.addon}" is not in addons.jsonl and not in this database`);
    }
    const cols = ['person', 'url', 'kind', 'text', 'published_at', 'reactions', 'comments', 'parent_url', 'addon'];
    const vals = [r.person, r.url, r.kind, r.text ?? null, r.published_at ?? null, r.reactions ?? null, r.comments ?? null, r.parent_url ?? null, r.addon ?? null];
    // Restore rows (with an id) are taken first (the sort above), and the sequence is moved past the
    // ids already here BEFORE an id-less row draws from it, so a file that mixes both shapes cannot
    // hand a new row an id a restore row carries.
    if (r.id == null) await cli.query(`select setval(pg_get_serial_sequence('posts','id'), max(id)) from posts having max(id) is not null`);
    const inserted = await cli.query(
      `insert into posts (${r.id != null ? 'id,' : ''}${cols},collected_at)
       values (${r.id != null ? '$11::bigint,' : ''}$1,$2,$3,$4,$5::timestamptz,$6,$7,$8,$9,coalesce($10::timestamptz,now()))
       on conflict (url) do nothing returning id`,
      [...vals, r.collected_at ?? null, ...(r.id != null ? [r.id] : [])]);
    if (!inserted.rows.length) skippedPosts++;
  }
  await cli.query(`select setval(pg_get_serial_sequence('posts','id'), max(id)) from posts having max(id) is not null`);

  // The channel vocabulary, read ONCE, before the contact_points leg, for it, the templates leg and the interactions leg
  // further down, through lib/channels.mjs#channelNames on the importer's own transaction client -- so the
  // answer carries every channel the channels leg above restored out of the dump, and a channel
  // that exists only in channels.jsonl is a valid `network` for the operator rows this run writes.
  // A row WITH an id is a restore and bypasses the list (the foreign key on the column is the
  // database's own word; the contact_points leg registers a channel it names that the list lacks, which
  // pushes it onto this array); the list below is what an operator-written row is checked against before
  // it is written, so a bad one is a readable rollback naming the line and never a raw FK error.
  const cliRows = async (text, params = []) => (await cli.query(text, params)).rows;
  const channels = await channelNames(cliRows);

  // contact points after people: contact_points.person points at them. A record WITH an id is a
  // restore: ids are kept, the sequence moves past them, and EVERY column rides in the explicit list
  // because `soc export` is `select *` -- a column left out here is dropped on restore with exit 0
  // (the class this file's other legs enumerate; `status_reason` is the one a hand-written leg
  // forgets). `created_at` is the dump's own. `on conflict (id) do nothing` keeps a re-run harmless.
  //
  // A record WITHOUT an id is one the operator wrote (README: "Importing your own records"): `person`,
  // `channel` and `address` are required, `status` defaults to active, label and reason to NULL. It
  // is checked BEFORE it is written and names its line: a channel that is not a row of `channels`
  // (nor in channels.jsonl) rolls the whole import back, listing the table's rows, as the templates and
  // interactions legs do; so does an unknown person (not in people.jsonl and
  // not in this database), and so does an address (channel plus
  // lower(address)) already owned by ANOTHER person, naming both. It is inserted by that key with
  // `do nothing`, so a re-run inserts 0 and a contact point already in this database is kept as the
  // operator has it. `addon` (an add-on name) must be in addons.jsonl (the first leg) or already
  // registered here, else the import rolls back naming the line, as the people and posts legs do.
  // A restore record whose address collides with another person's is refused by
  // the unique index and rolls the import back, like any other constraint.
  const CONTACT_STATUSES = ['active', 'bounced', 'opted_out'];
  let skippedContacts = 0;
  for (const { line, row: r } of readLines('contact_points')) {
    if (r.id != null) {
      // A restore record's channel must be a `channels` row (contact_points_channel_fkey). A dump
      // written under the old schema may hold a channel the dump's channels.jsonl lacks (`phone`, a
      // free token then), so it is registered first (label = name, as the schema's own upgrade does)
      // and an old backup restores whole. A shape the channels CHECK refuses still fails the import.
      if (typeof r.channel === 'string' && !channels.includes(r.channel)) {
        await cli.query(`insert into channels (name,label) values ($1,$1) on conflict (name) do nothing`, [r.channel]);
        channels.push(r.channel);
      }
      await cli.query(
        `insert into contact_points (id,person,channel,address,label,status,status_reason,created_at,addon)
         values ($1,$2,$3,$4,$5,$6,$7,coalesce($8::timestamptz,now()),$9) on conflict (id) do nothing`,
        [r.id, r.person, r.channel, r.address, r.label ?? null, r.status ?? 'active', r.status_reason ?? null, r.created_at ?? null,
         // `addon` rides in the explicit list (`soc export` is `select *`); an unknown name is refused by the FK.
         r.addon ?? null]);
      continue;
    }
    const where = `contact_points.jsonl line ${line}`;
    for (const k of ['person', 'channel', 'address']) {
      if (typeof r[k] !== 'string' || r[k].trim() === '') throw new Error(`${where}: a contact point without an id needs a non-empty "${k}"`);
    }
    for (const k of ['label', 'status_reason']) {
      if (r[k] != null && typeof r[k] !== 'string') throw new Error(`${where}: "${k}" must be a string`);
    }
    if (r.addon != null && typeof r.addon !== 'string') throw new Error(`${where}: "addon" must be a string`);
    if (r.addon != null && !(await cli.query(`select 1 from addons where name = $1`, [r.addon])).rows.length) {
      throw new Error(`${where}: add-on "${r.addon}" is not in addons.jsonl and not in this database`);
    }
    if (!/^[a-z][a-z0-9_-]*$/.test(r.channel)) throw new Error(`${where}: channel "${r.channel}": expected a lowercase token matching [a-z][a-z0-9_-]*`);
    if (!channels.includes(r.channel)) throw new Error(`${where}: channel "${r.channel}": expected ${channels.join(', ')}`);
    const status = r.status ?? 'active';
    if (!CONTACT_STATUSES.includes(status)) throw new Error(`${where}: status "${status}": expected ${CONTACT_STATUSES.join(', ')}`);
    if (!(await cli.query(`select 1 from people where id = $1`, [r.person])).rows.length) {
      throw new Error(`${where}: person "${r.person}" is not in people.jsonl and not in this database`);
    }
    const address = r.address.trim();
    const owner = (await cli.query(
      `select person from contact_points where channel = $1 and lower(address) = lower($2)`, [r.channel, address])).rows[0];
    if (owner && owner.person !== r.person) {
      throw new Error(`${where}: ${r.channel} address "${address}" already belongs to person ${owner.person}, not ${r.person}`);
    }
    const inserted = await cli.query(
      `insert into contact_points (person,channel,address,label,status,status_reason,created_at,addon)
       values ($1,$2,$3,$4,$5,$6,coalesce($7::timestamptz,now()),$8) on conflict (channel, lower(address)) do nothing returning id`,
      [r.person, r.channel, address, r.label ?? null, status, r.status_reason ?? null, r.created_at ?? null, r.addon ?? null]);
    if (!inserted.rows.length) skippedContacts++;
  }
  await cli.query(`select setval(pg_get_serial_sequence('contact_points','id'), max(id)) from contact_points having max(id) is not null`);

  // The network contact point of each person THIS run inserted, by the rule `soc migrate`'s backfill
  // (schema.sql) and `soc person` use: address = the trimmed profile, else the id; one per (person,
  // network); `active`, no label or add-on; created_at is the person's own. It runs AFTER the
  // contact_points leg on purpose: a restore's explicit-id row for that channel and address is already
  // there, NOT EXISTS skips, and the restore stays byte-faithful -- filed before it, this row would
  // collide with the dump's on contact_points_channel_address_uniq and roll the restore back. A person
  // whose profile is already another person's address on that channel is stored and gets no contact
  // point (ON CONFLICT DO NOTHING), exactly as in the backfill. A dump from which an operator had
  // deliberately removed a person's network contact point gets it back for a person this run inserts.
  if (newPeople.length) {
    await cli.query(
      `insert into contact_points (person, channel, address, created_at)
       select p.id, p.network, coalesce(nullif(btrim(p.profile), ''), p.id), p.created_at
       from people p
       where p.id = any($1::text[])
         and p.network ~ '^[a-z][a-z0-9_-]*$'
         and not exists (select 1 from contact_points cp where cp.person = p.id and cp.channel = p.network)
       order by p.created_at, p.id
       on conflict do nothing`, [newPeople]);
  }

  // campaigns before drafts: drafts.campaign_id points at them. Ids are kept (so each draft's
  // campaign_id still names the same campaign), the sequence moves past them. `created_at` is
  // carried from the dump rather than left to the column default, like the other restore legs:
  // a restored campaign keeps the day it was started.
  //
  // `daily_cap`, `min_gap_min`, `ramp_days` and the four send-window columns (`send_tz`, `send_from_hour`,
  // `send_until_hour`, `send_days`) ride in this explicit column list for the same reason the two
  // limit columns ride in the addons leg above: `soc export` is `select *`, so both are in every
  // dump, and a restore that left them out answered exit 0 with every campaign back to UNLIMITED
  // -- the direction that loses the operator's own ceiling. A dump written before the columns
  // existed restores them as NULL, the honest reading of a limit nobody set.
  // An operator's own campaign may arrive WITHOUT an id (README: "Importing your own records"): the
  // name is the key (campaigns_name_uniq), so the row is inserted by name and a re-run keeps the
  // campaign already in this database exactly as the operator has it -- the same `do nothing` the
  // addons leg above uses, and the reason a name-keyed insert cannot carry `on conflict (id)` as well.
  // A record WITH an id takes the restore path: ids are kept so each draft's campaign_id still names
  // the same campaign. `status` and `created_at` default to active / now in both shapes, which a full
  // dump never notices because it always carries both.
  for (const r of read('campaigns')) {
    if (r.id == null) {
      await cli.query(
        `insert into campaigns (name,purpose,status,created_at,daily_cap,min_gap_min,ramp_days,send_tz,send_from_hour,send_until_hour,send_days)
         values ($1,$2,coalesce($3::text,'active'),coalesce($4::timestamptz,now()),$5,$6,$7,$8,$9,$10,$11)
         on conflict (name) do nothing`,
        [r.name, r.purpose ?? null, r.status ?? null, r.created_at ?? null, r.daily_cap ?? null, r.min_gap_min ?? null, r.ramp_days ?? null,
         r.send_tz ?? null, r.send_from_hour ?? null, r.send_until_hour ?? null, r.send_days ?? null]);
    } else {
      await cli.query(
        `insert into campaigns (id,name,purpose,status,created_at,daily_cap,min_gap_min,ramp_days,send_tz,send_from_hour,send_until_hour,send_days)
         values ($1,$2,$3,coalesce($4::text,'active'),coalesce($5::timestamptz,now()),$6,$7,$8,$9,$10,$11,$12) on conflict (id) do nothing`,
        [r.id, r.name, r.purpose ?? null, r.status ?? null, r.created_at ?? null, r.daily_cap ?? null, r.min_gap_min ?? null, r.ramp_days ?? null,
         r.send_tz ?? null, r.send_from_hour ?? null, r.send_until_hour ?? null, r.send_days ?? null]);
    }
  }
  await cli.query(`select setval(pg_get_serial_sequence('campaigns','id'), max(id)) from campaigns having max(id) is not null`);

  // templates after campaigns: templates.campaign_id points at them.
  //
  // A template WITH an id is a restore, byte for byte as before: ids are kept and the sequence moves
  // past them, and every column rides in the explicit list because `soc export` is `select *` -- a
  // column left out here is dropped on restore with exit 0, `status` and `approved_at` included, so a
  // template restores in the review state the dump recorded and not silently back at the column
  // default. `created_at` is the dump's own, not the column default.
  //
  // A template WITHOUT an id is one the operator wrote (README: "Importing your own records"). It
  // names its campaign by NAME (`campaign`), resolved exactly as the drafts leg resolves it below
  // (against the campaigns file, read first, or what is already in this database); `campaign_id`
  // may ride beside it and must agree. It needs `campaign`, `name`, `network`, `kind` and `body`, and
  // is checked BEFORE it is written -- kind against the vocabulary lib/template.mjs shares with
  // `soc template`, network against the `channels` table (`channels`, read above, so a channel the
  // channels leg restored in this same run counts and one it did not never does), the body with
  // `placeholderProblem` -- so a bad row is a readable
  // rollback naming the line and not a raw CHECK error. Its status is `waiting` unless it says
  // `draft`; `approved` is refused, because the import is a bulk path and never manufactures an
  // approval (the drafts leg's rule). It is inserted by (campaign, name) with `do nothing`: a re-run
  // inserts 0, and a template the operator has since revised in the database is KEPT -- unlike
  // `soc template`, which upserts. In both shapes `on conflict do nothing` (the id key and the
  // (campaign, name) key alike) keeps the restore re-runnable and keeps a template already in this
  // database exactly as the operator has it.
  let skippedTemplates = 0;
  for (const { line, row: r } of readLines('templates')) {
    if (r.id != null) {
      await cli.query(
        `insert into templates (id,campaign_id,name,network,kind,body,status,approved_at,created_at)
         values ($1,$2,$3,$4,$5,$6,$7,$8,$9) on conflict do nothing`,
        [r.id, r.campaign_id, r.name, r.network, r.kind, r.body, r.status, r.approved_at ?? null, r.created_at]);
      continue;
    }
    const where = `templates.jsonl line ${line}`;
    for (const k of ['campaign', 'name', 'network', 'kind', 'body']) {
      if (typeof r[k] !== 'string' || r[k] === '') throw new Error(`${where}: a template without an id needs a non-empty "${k}"`);
    }
    const found = (await cli.query(`select id from campaigns where name = $1`, [r.campaign])).rows[0];
    if (!found) throw new Error(`${where}: campaign "${r.campaign}" is not in campaigns.jsonl and not in this database`);
    if (r.campaign_id != null && String(r.campaign_id) !== String(found.id)) {
      throw new Error(`${where}: campaign "${r.campaign}" is campaign ${found.id}, but campaign_id ${r.campaign_id} names another`);
    }
    if (!channels.includes(r.network)) throw new Error(`${where}: network "${r.network}": expected ${channels.join(', ')}`);
    if (!TEMPLATE_KINDS.includes(r.kind)) throw new Error(`${where}: kind "${r.kind}": expected ${TEMPLATE_KINDS.join(', ')}`);
    const bad = placeholderProblem(r.body);
    if (bad !== null) {
      throw new Error(`${where}: the body has a malformed placeholder "${bad}": a placeholder is {{field}} with field matching [a-z][a-z0-9_]*, and every {{ needs its }}`);
    }
    const status = r.status ?? 'waiting';
    if (!['draft', 'waiting'].includes(status)) {
      throw new Error(`${where}: a template without an id may only be "draft" or "waiting", not "${status}" -- approval is not something a bulk import manufactures`);
    }
    const inserted = await cli.query(
      `insert into templates (campaign_id,name,network,kind,body,status,created_at)
       values ($1,$2,$3,$4,$5,$6,coalesce($7::timestamptz,now())) on conflict (campaign_id, name) do nothing returning id`,
      [found.id, r.name, r.network, r.kind, r.body, status, r.created_at ?? null]);
    if (!inserted.rows.length) skippedTemplates++;
  }
  await cli.query(`select setval(pg_get_serial_sequence('templates','id'), max(id)) from templates having max(id) is not null`);

  // drafts before interactions: interactions.draft_id points at them, and drafts.fail_addon points
  // at addons (the first leg above). Ids are kept, the sequence moves past them. `fail_addon` is
  // in this explicit list because `soc export` is `select *`: left out, a restore would silently
  // return every attributed failure to NULL with exit 0 -- the dropped-column class the ledger leg
  // below enumerates. A dump written before the column existed restores it as NULL, the honest
  // reading of an author nobody recorded. One leg moves, same failure class: a dump missing
  // addons.jsonl whose drafts name add-ons used to pass this leg and roll back on
  // interactions_addon_fkey at the interactions leg; it now rolls back here on
  // drafts_fail_addon_fkey -- the whole restore still rolls back with exit 1 either way.
  //
  // The operator's own draft (README: "Importing your own records") may arrive WITHOUT an id and may
  // name its campaign by NAME (`campaign`), the way a person says it. The campaigns leg has already
  // run, so the name resolves here against that file's own rows and against what was already in this
  // database; an unknown name, or a `campaign` and a `campaign_id` that disagree, rolls the whole
  // import back with the line and the name in the message -- never the silent NULL this leg used to
  // write for a name it did not resolve (exit 0, campaign_id gone).
  //
  // A draft WITHOUT an id is a new row, not a restore: it is inserted when no draft with the same
  // (network, kind, target_person, body, campaign_id) exists -- null-safe, so a NULL campaign or
  // target matches a NULL -- and skipped when one does, which is what makes a re-run insert 0. Such
  // a draft may only be `draft` or `waiting`: the import is a bulk path and must not manufacture an
  // approval, so it can never arrive as approved or sent. A draft WITH an id keeps the restore path
  // byte for byte: its status and its timestamps are its own, whatever they are.
  const draftCols = ['id', 'network', 'kind', 'status', 'target_person', 'target_url', 'target_note', 'body', 'facts',
    'question', 'created_at', 'approved_at', 'sent_at', 'sent_url', 'skip_reason', 'campaign_id',
    'fail_reason', 'failed_at', 'fail_addon'];
  const newDraftCols = draftCols.filter(c => c !== 'id');
  const draftTypes = {
    network: 'text', kind: 'text', status: 'text', target_person: 'text', target_url: 'text', target_note: 'text',
    body: 'text', facts: 'text', question: 'text', created_at: 'timestamptz', approved_at: 'timestamptz',
    sent_at: 'timestamptz', sent_url: 'text', skip_reason: 'text', campaign_id: 'bigint',
    fail_reason: 'text', failed_at: 'timestamptz', fail_addon: 'text',
  };
  const dupCols = ['network', 'kind', 'target_person', 'body', 'campaign_id'];
  let skippedDuplicates = 0;
  for (const { line, row: r } of readLines('drafts')) {
    let campaignId = r.campaign_id ?? null;
    if (r.campaign != null) {
      const found = (await cli.query(`select id from campaigns where name = $1`, [r.campaign])).rows[0];
      if (!found) {
        throw new Error(`drafts.jsonl line ${line}: campaign "${r.campaign}" is not in campaigns.jsonl and not in this database`);
      }
      if (campaignId != null && String(campaignId) !== String(found.id)) {
        throw new Error(`drafts.jsonl line ${line}: campaign "${r.campaign}" is campaign ${found.id}, but campaign_id ${campaignId} names another`);
      }
      campaignId = found.id;
    }
    if (r.id == null) {
      const status = r.status ?? 'waiting';
      if (!['draft', 'waiting'].includes(status)) {
        throw new Error(`drafts.jsonl line ${line}: a draft without an id may only be "draft" or "waiting", not "${status}" -- approval happens one draft at a time in the queue`);
      }
      const inserted = await cli.query(
        `with incoming (${newDraftCols}) as (values (${newDraftCols.map((c, n) => '$' + (n + 1) + '::' + draftTypes[c]).join(',')}))
         insert into drafts (${newDraftCols})
         select ${newDraftCols} from incoming
         where not exists (select 1 from drafts d where ${dupCols.map(c => `d.${c} is not distinct from incoming.${c}`).join(' and ')})
         returning id`,
        newDraftCols.map(c => c === 'status' ? status
          : c === 'campaign_id' ? campaignId
          : c === 'created_at' ? (r.created_at ?? new Date().toISOString())
          : (r[c] ?? null)));
      if (!inserted.rows.length) skippedDuplicates++;
    } else {
      await cli.query(
        `insert into drafts (${draftCols}) values (${draftCols.map((_, n) => '$' + (n + 1))}) on conflict (id) do nothing`,
        draftCols.map(c => c === 'campaign_id' ? campaignId : (r[c] ?? null)));
    }
  }
  await cli.query(`select setval(pg_get_serial_sequence('drafts','id'), max(id)) from drafts having max(id) is not null`);

  // An interaction WITH an id is a restore, byte for byte as before. One WITHOUT an id is past contact
  // history the operator wrote (README: "Importing your own records"): `network` (a channel name from
  // the `channels` table -- the same `channels` array the templates leg read above, so a channel the
  // channels leg restored in this run counts and one it did not never does),
  // `direction` (in|out), `kind` and `ts` (kept as text, approximate stamps allowed) are required;
  // `person`, `post_url`, `parent_url`, `text` and `note` are optional, and a `person` must already
  // exist (the people leg above has run in this transaction). `campaign` (a campaign NAME) is optional: it
  // files the row under that campaign. `draft_id`, `in_reply_to`, `addon` and
  // `stats` are refused: they point at other rows or at an add-on's own reporting, and a hand-written
  // history row has none of them. Every check runs BEFORE the row is written and names the line, so a
  // bad row is a readable rollback and never a raw CHECK or NOT NULL error. The id is derived from the
  // row's content (lib/interaction-id.mjs), so an `in` row gets exactly the id `soc inbound` would give
  // the same reply, and `on conflict (id) do nothing` makes a re-run insert 0.
  const INTERACTION_DIRECTIONS = ['in', 'out'];
  const interactionRefused = ['draft_id', 'in_reply_to', 'addon', 'stats'];
  const interactionText = ['person', 'post_url', 'parent_url', 'text', 'note'];
  let skippedInteractions = 0;
  const inter = [];
  for (const { line, row: r } of readLines('interactions')) {
    if (r.id != null) {                // insert without in_reply_to first, so row order does not matter
      inter.push(r);
      await cli.query(
        `insert into interactions (id,ts,network,direction,kind,person,post_url,parent_url,text,draft_id,draft_ref,stats,note,addon,campaign_id)
         values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15) on conflict (id) do nothing`,
        [r.id, r.ts, r.network, r.direction, r.kind, r.person, r.post_url, r.parent_url ?? null, r.text,
         r.draft_id ?? null, r.draft_ref ?? r.draft ?? null, r.stats ? JSON.stringify(r.stats) : null, r.note ?? null,
         r.addon ?? null, r.campaign_id ?? null]);
      continue;
    }
    const where = `interactions.jsonl line ${line}`;
    for (const k of interactionRefused) {
      if (r[k] != null) throw new Error(`${where}: an interaction without an id does not take "${k}" -- it is accepted only on a row that carries an id (a restore)`);
    }
    for (const k of ['network', 'direction', 'kind', 'ts']) {
      if (typeof r[k] !== 'string' || r[k].trim() === '') throw new Error(`${where}: an interaction without an id needs a non-empty "${k}"`);
    }
    if (!channels.includes(r.network)) throw new Error(`${where}: network "${r.network}": expected ${channels.join(', ')}`);
    if (!INTERACTION_DIRECTIONS.includes(r.direction)) throw new Error(`${where}: direction "${r.direction}": expected ${INTERACTION_DIRECTIONS.join(', ')}`);
    for (const k of interactionText) {
      if (r[k] != null && typeof r[k] !== 'string') throw new Error(`${where}: "${k}" must be a string`);
    }
    // `campaign` is the campaign's NAME, resolved exactly as the drafts leg resolves it (the campaigns
    // leg has run, so a name from campaigns.jsonl or already in this database resolves); `campaign_id`
    // may ride beside it and must agree. An unknown name rolls the whole import back naming the line,
    // never a silent NULL.
    let campaignId = r.campaign_id ?? null;
    if (r.campaign != null) {
      const found = (await cli.query(`select id from campaigns where name = $1`, [r.campaign])).rows[0];
      if (!found) throw new Error(`${where}: campaign "${r.campaign}" is not in campaigns.jsonl and not in this database`);
      if (campaignId != null && String(campaignId) !== String(found.id)) {
        throw new Error(`${where}: campaign "${r.campaign}" is campaign ${found.id}, but campaign_id ${campaignId} names another`);
      }
      campaignId = found.id;
    }
    if (r.person != null && !(await cli.query(`select 1 from people where id = $1`, [r.person])).rows.length) {
      throw new Error(`${where}: person "${r.person}" is not in people.jsonl and not in this database`);
    }
    const id = interactionId({ direction: r.direction, network: r.network, ts: r.ts, kind: r.kind,
      person: r.person ?? null, url: r.post_url ?? null, replyTo: null, text: r.text ?? null });
    const inserted = await cli.query(
      `insert into interactions (id,ts,network,direction,kind,person,post_url,parent_url,text,note,campaign_id)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11) on conflict (id) do nothing returning id`,
      [id, r.ts, r.network, r.direction, r.kind, r.person ?? null, r.post_url ?? null, r.parent_url ?? null,
       r.text ?? null, r.note ?? null, campaignId]);
    if (!inserted.rows.length) skippedInteractions++;
  }
  for (const r of inter.filter(x => x.in_reply_to)) {
    await cli.query(`update interactions set in_reply_to = $2 where id = $1`, [r.id, r.in_reply_to]);
  }
  // A dump written before `interactions.campaign_id` existed restores every message with NULL there, so
  // the two idempotent steps schema.sql runs at migrate run here too: out rows from their draft, then
  // replies from their parent (in_reply_to is set just above). They touch only rows still NULL, so a
  // campaign the dump or the operator's row named is never overwritten, and a re-run changes nothing.
  await cli.query(
    `update interactions i set campaign_id = d.campaign_id from drafts d
      where i.campaign_id is null and i.direction = 'out' and i.draft_id = d.id and d.campaign_id is not null`);
  await cli.query(
    `update interactions i set campaign_id = p.campaign_id from interactions p
      where i.campaign_id is null and i.direction = 'in' and i.in_reply_to = p.id and p.campaign_id is not null`);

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
      `insert into leads (id,person,stage,source_url,pain,next_step,deferred_until,created_at,updated_at,stage_at)
       values ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10) on conflict do nothing`,
      [r.id, r.person, r.stage, r.source_url ?? null, r.pain ?? null, r.next_step ?? null, r.deferred_until ?? null,
       r.created_at, r.updated_at ?? r.created_at,
       r.stage_at ?? r.updated_at ?? r.created_at]);
  }
  await cli.query(`select setval(pg_get_serial_sequence('leads','id'), max(id)) from leads having max(id) is not null`);

  // unrecorded_sends: the id is the primary key, so a row already in the database (its status included:
  // a dismissed or filed one is never re-flagged by a restore) is kept as is. After `people`, which
  // candidate_person references. Both column lists are explicit, like every leg above.
  for (const r of read('unrecorded_sends')) {
    await cli.query(
      `insert into unrecorded_sends (id,message_id,to_addrs,subject,text,ts,candidate_person,status,created_at,decided_at)
       values ($1,$2,$3,$4,$5,$6,$7,$8,coalesce($9, now()),$10) on conflict (id) do nothing`,
      [r.id, r.message_id, r.to_addrs, r.subject ?? null, r.text ?? null, r.ts, r.candidate_person ?? null,
       r.status ?? 'flagged', r.created_at ?? null, r.decided_at ?? null]);
  }

  await cli.query('commit');
  const c = await q(`select (select count(*) from people) p, (select count(*) from interactions) i,
                            (select count(*) from questions) qn, (select count(*) from ledger) l,
                            (select count(*) from drafts) d, (select count(*) from leads) ld,
                            (select count(*) from campaigns) c, (select count(*) from addons) a,
                            (select count(*) from templates) t,
                            (select count(*) from posts) po,
                            (select count(*) from contact_points) cp`);
  console.log('imported:', JSON.stringify(c[0]));
  if (skippedDuplicates > 0) {
    console.log(`skipped ${skippedDuplicates} duplicate draft${skippedDuplicates === 1 ? '' : 's'} without an id `
      + `(same network, kind, target_person, body and campaign as a draft already in the database)`);
  }
  if (skippedInteractions > 0) {
    console.log(`skipped ${skippedInteractions} interaction${skippedInteractions === 1 ? '' : 's'} without an id `
      + `(already present)`);
  }
  if (skippedPosts > 0) {
    console.log(`skipped ${skippedPosts} post${skippedPosts === 1 ? '' : 's'} (a post with that url is already stored; the one in the database is kept)`);
  }
  if (skippedContacts > 0) {
    console.log(`skipped ${skippedContacts} contact point${skippedContacts === 1 ? '' : 's'} without an id `
      + `(that address is already stored for that person)`);
  }
  if (skippedTemplates > 0) {
    console.log(`skipped ${skippedTemplates} template${skippedTemplates === 1 ? '' : 's'} without an id `
      + `(a template of that name already exists in its campaign; the one in the database is kept)`);
  }
} catch (e) {
  await cli.query('rollback');
  console.error('rolled back:', e.message);
  process.exitCode = 1;
} finally {
  cli.release();
  await close();
}
