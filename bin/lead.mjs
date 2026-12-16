// Lead funnel management: list | add | stage.
import { q, one, close } from '../lib/db.mjs';
import { makeFlag, makeGuards } from '../lib/cli.mjs';

// --until must be a real calendar day (YYYY-MM-DD). JavaScript's Date rolls an impossible
// date over (2027-02-30 becomes March 2nd), so the parts are round-tripped against the
// parsed value, the same calendar check the soc CLI does for its ISO 8601 flags.
const calendarDate = v => {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v ?? '');
  if (!m) return null;
  const probe = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
  return probe.getUTCFullYear() === +m[1] && probe.getUTCMonth() === +m[2] - 1 && probe.getUTCDate() === +m[3]
    ? v : null;
};

const [cmd, ...rest] = process.argv.slice(2);
const flag = makeFlag(rest);
const { need, out } = makeGuards('throw');

try {
  if (cmd === 'list') {
    out(await q(`select l.id, p.name, p.network, l.stage, l.stage_at, l.deferred_until, l.pain, l.next_step, p.profile
                 from leads l join people p on p.id = l.person
                 order by case l.stage when 'talking' then 0 when 'connected' then 1
                 when 'invited' then 2 when 'commented' then 3 when 'candidate' then 4 else 5 end, l.id`));
  } else if (cmd === 'add') {
    const row = await one(
      `insert into leads (person, stage, source_url, pain, next_step) values ($1,$2,$3,$4,$5)
       on conflict (person) do update set stage = excluded.stage, pain = coalesce(excluded.pain, leads.pain),
       next_step = coalesce(excluded.next_step, leads.next_step), updated_at = now() returning id, person, stage`,
      [need(flag('person'), '--person'), flag('stage', 'candidate'), flag('url'), flag('pain'), flag('next')]);
    out(row);
  } else if (cmd === 'stage') {
    const id = need(rest[0], 'lead id');
    const stage = need(flag('stage', flag('to')), '--stage');
    // --until belongs to the deferred stage and must be a real calendar date, both checked
    // here so a typo is a clean refusal below, not a database error.
    let until = null;
    if (rest.includes('--until')) {
      if (stage !== 'deferred') throw new Error('--until belongs to --stage deferred');
      const raw = flag('until');
      until = calendarDate(raw);
      if (until === null) {
        throw new Error(raw == null
          ? 'required: --until a calendar date (YYYY-MM-DD)'
          : `--until "${raw}": expected a real calendar date (YYYY-MM-DD)`);
      }
    }
    const row = stage === 'deferred'
      // One UPDATE writes both: `deferred_until = $3::date` (null without --until), so the
      // date always states what this command was given, never what an earlier deferral left.
      ? await one(`update leads set stage = $2, deferred_until = $3::date, updated_at = now() where id = $1
                   returning id, stage, deferred_until`, [id, stage, until])
      // Another stage: the trigger clears the date, so the row leaves it here.
      : await one(`update leads set stage = $2, updated_at = now() where id = $1
                   returning id, stage, deferred_until`, [id, stage]);
    out(row);
  } else { out('node bin/lead.mjs list | add --person <id> [--stage --url --pain --next] | stage <id> --stage <stage> [--until YYYY-MM-DD, deferred only]'); }
} catch (e) {
  console.error('error:', e.message);
  process.exitCode = 1;
} finally { await close(); }
