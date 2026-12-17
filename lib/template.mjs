// The template placeholder syntax and its renderer. No imports and no database: bin/soc.mjs runs
// its dispatch on import, so everything here that must be unit-testable lives in this module.

// The template's `kind` vocabulary is `drafts`' own (schema.sql), the same six kinds a draft
// takes. Shared by `soc template` and the importer, so the two cannot disagree about what a
// template may be. The `network` vocabulary is the `channels` table, read through
// lib/channels.mjs#channelNames by both callers: a channel is a row, so an operator adds one with
// `soc channel` (or one INSERT) and no code change, and a refusal names the table's own rows.
export const TEMPLATE_KINDS = ['post', 'comment', 'reply', 'thread', 'connect', 'dm'];

// THE TEMPLATE PLACEHOLDER SYNTAX (schema.sql, `templates`): `{{field}}`, `field` matching
// [a-z][a-z0-9_]*. `placeholderProblem` is the syntax check run by `soc template` before it
// writes; `renderTemplate` is the substitution `soc template render` previews with.
// `placeholderProblem` returns the first offending token as the operator typed it, or null for a
// body whose every `{{` / `}}` belongs to a well-formed placeholder (a body with no placeholder at
// all is fine, and so is a lone `{` or `}`).
//   * a brace pair around anything but a valid field name is malformed: `{{Name}}`, `{{ name }}`,
//     `{{}}`, `{{a-b}}`;
//   * a `{{` or `}}` left over once the pairs are taken out is unbalanced: `{{name`, `name}}`;
//   * three or more braces in a row are refused too (`{{{name}}}`), so no token is read two ways.
export const PLACEHOLDER_PAIR = /\{\{[^{}]*\}\}/g;
export const PLACEHOLDER_OK = /^\{\{[a-z][a-z0-9_]*\}\}$/;
export function placeholderProblem(body) {
  const triple = body.match(/\S*(?:\{\{\{|\}\}\})\S*/);
  if (triple) return triple[0];
  for (const m of body.matchAll(PLACEHOLDER_PAIR)) {
    if (!PLACEHOLDER_OK.test(m[0])) return m[0];
  }
  const leftover = body.replace(PLACEHOLDER_PAIR, ' ');
  const stray = leftover.match(/\S*(?:\{\{|\}\})\S*/);
  return stray ? stray[0] : null;
}

// Substitute every well-formed `{{field}}` of `body` with `attributes[field]`, in ONE pass: a value
// that itself contains `{{x}}` is inserted literally and never expanded again. Returns
// `{ text, missing }`:
//   * `missing` -- the field names `attributes` has no value for (absent or null), in order of
//     first appearance, each once. An empty string IS a value (`people.attributes->>field` is '');
//   * `text` -- the substituted body when nothing is missing, and null otherwise: a partly filled
//     text is never returned.
// A value is read the way `attributes->>field` reads it: a string as it is, a number or boolean as
// its text, a nested object or array as its JSON. Only own properties count (a field named
// `constructor` is missing, not Object's method). `body` is expected to have passed
// `placeholderProblem`; a malformed pair is left in the text untouched.
export function renderTemplate(body, attributes) {
  const attrs = attributes !== null && typeof attributes === 'object' ? attributes : {};
  const missing = [];
  const text = body.replace(PLACEHOLDER_PAIR, token => {
    if (!PLACEHOLDER_OK.test(token)) return token;
    const field = token.slice(2, -2);
    const v = Object.hasOwn(attrs, field) ? attrs[field] : null;
    if (v === null || v === undefined) {
      if (!missing.includes(field)) missing.push(field);
      return token;
    }
    return typeof v === 'object' ? JSON.stringify(v) : String(v);
  });
  return { text: missing.length === 0 ? text : null, missing };
}
