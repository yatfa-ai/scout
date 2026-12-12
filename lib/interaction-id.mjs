// The one derivation of an interaction's default id, shared by `soc inbound` (single and --file) and
// by bin/import.mjs for an operator-written interaction that arrives without an id.
//
// A short sha256 digest over the interaction's own content (network, ts, kind, person, url, reply-to
// -- a --draft counts as the interaction it resolves to -- text), NUL-joined so two fields cannot run
// together; an absent field digests as the empty string. The id is `<net2>-<dir>-<ts digits>-<digest>`
// with <dir> `in` or `out`. `addon` is deliberately NOT in it: who reported a row does not make it a
// different row. Both directions digest the same fields, so the two ids differ only by the direction
// segment, and an `in` id is exactly what `soc inbound` has always derived: an import of the same
// content and a later add-on report land on ONE row, the second a no-op.
import { createHash } from 'node:crypto';

export function interactionId({ direction = 'in', network, ts, kind, person, url, replyTo, text }) {
  if (direction !== 'in' && direction !== 'out') throw new Error(`interaction id: direction must be in or out, not "${direction}"`);
  const digest = createHash('sha256')
    .update([network, ts, kind, person, url, replyTo, text].map(v => v ?? '').join('\0'))
    .digest('hex').slice(0, 12);
  return `${network.slice(0, 2)}-${direction}-${ts.replace(/\D/g, '').slice(0, 12)}-${digest}`;
}

export const inboundId = fields => interactionId({ ...fields, direction: 'in' });
