// Shared helpers for the console tools (bin/soc.mjs, bin/lead.mjs). No imports.

// A real calendar day (YYYY-MM-DD), or null. JavaScript's Date rolls an impossible date over
// (2027-02-30 becomes March 2nd), so the parts are round-tripped against the parsed value, the
// same calendar check the soc CLI does for its ISO 8601 flags.
export const calendarDate = v => {
  const m = /^(\d{4})-(\d{2})-(\d{2})$/.exec(v ?? '');
  if (!m) return null;
  const probe = new Date(Date.UTC(+m[1], +m[2] - 1, +m[3]));
  return probe.getUTCFullYear() === +m[1] && probe.getUTCMonth() === +m[2] - 1 && probe.getUTCDate() === +m[3]
    ? v : null;
};

// Flag parsing: makeFlag(rest) -> flag(name, default = null).
// If --name is the last token, undefined is returned (not the default); both tools always behaved this way.
export const makeFlag = rest => (name, def = null) => {
  const i = rest.indexOf('--' + name);
  return i >= 0 ? rest[i + 1] : def;
};

// Failure/output semantics differ per tool, so the set is chosen by kind:
//   'exit'  (soc)  - need writes to stderr and exits the process with code 2; JSON indented by 2.
//   'throw' (lead) - need throws an Error (caught at the tool's top level); JSON indented by 1.
export function makeGuards(kind) {
  if (kind === 'exit') {
    return {
      need: (v, what) => { if (v == null || v === '') { console.error('required: ' + what); process.exit(2); } return v; },
      out: o => console.log(typeof o === 'string' ? o : JSON.stringify(o, null, 2)),
    };
  }
  if (kind === 'throw') {
    return {
      need: (v, w) => { if (!v) { throw new Error('required: ' + w); } return v; },
      out: o => console.log(typeof o === 'string' ? o : JSON.stringify(o, null, 1)),
    };
  }
  throw new Error('unknown dispatch kind: ' + kind);
}
