// The channel vocabulary is the `channels` table (schema.sql): rows, not literals. Every place
// that once listed the seed networks by hand -- `soc template`'s --network refusal and the
// importer's templates and interactions legs -- reads the table instead, so an operator's
// `soc channel` (or a plain `insert into channels`) is accepted with no code change and the client can never disagree with
// the database about what a channel is. `questions.network` and `ledger.network` are older
// free-text columns and stay unconstrained; `contact_points.channel` takes its key from the same
// table too (contact_points_channel_fkey), and `soc contact` and the importer's contact_points leg
// read it through this helper to refuse an unknown channel before a write.
//
// `query` is a rows-returning query function in the lib/db.mjs convention
// (`(text, params) => Promise<rows array>`): `soc` passes `q`, the importer passes a wrapper over
// its own transaction client, so each caller reads the answer its own connection sees -- on the
// importer that is the transaction the channels restore leg has already run in, which is what
// makes a channel that exists only in the dump's channels.jsonl valid for the operator rows
// written later in the same import.
export async function channelNames(query) {
  return (await query('select name from channels order by name')).map(r => r.name);
}
