"""Fill a message template with per-target fields (pure: no network, no file, no database).

Slice 10 of the email channel. The placeholder syntax is the ledger's (`lib/template.mjs`,
`placeholderProblem` / `renderTemplate`, pinned in `test/soc-template*.test.mjs`): `{{field}}` with
`field` matching `[a-z][a-z0-9_]*`. This module keeps the same rules so the two renderers stay aligned:

* a brace pair around anything but a valid field name is malformed (`{{Name}}`, `{{ name }}`,
  `{{}}`, `{{a-b}}`), a `{{` or `}}` left over once the pairs are taken out is unbalanced, and three
  or more braces in a row are refused (`{{{name}}}`). A lone `{` or `}` is fine;
* substitution is ONE pass: a value that itself contains `{{x}}` is inserted literally;
* any missing field gives no text at all, never a partly filled one.

One deliberate difference from `renderTemplate`: a field value must be a string (the Node renderer
stringifies numbers, booleans and objects). Errors (`TemplateError`, a `ValueError`) name field
NAMES and the malformed token of the template, never a field value.

`fill_spec` turns a `build_message` spec that carries placeholders plus one target's fields into a
plain spec. Whether the template was approved is the caller's attestation: this package reads no
ledger.
"""

import html
import re

PLACEHOLDER_PAIR = re.compile(r'\{\{[^{}]*\}\}')
PLACEHOLDER_OK = re.compile(r'\{\{[a-z][a-z0-9_]*\}\}')
FIELD_NAME = re.compile(r'[a-z][a-z0-9_]*')
_TRIPLE = re.compile(r'\S*(?:\{\{\{|\}\}\})\S*')
_STRAY = re.compile(r'\S*(?:\{\{|\}\})\S*')

# The spec keys whose placeholders are filled; the two HTML ones get the value HTML-escaped.
TEXT_KEYS = ('subject', 'body_text', 'signature_text')
HTML_KEYS = ('body_html', 'signature_html')
FILLED_KEYS = ('subject', 'body_text', 'body_html', 'signature_text', 'signature_html')


class TemplateError(ValueError):
    """The template cannot be filled: a malformed token, a missing field or a bad field value."""


def placeholder_problem(text):
    """The first offending token as written, or None when every `{{` / `}}` is a good placeholder."""
    triple = _TRIPLE.search(text)
    if triple:
        return triple.group(0)
    for match in PLACEHOLDER_PAIR.finditer(text):
        if not PLACEHOLDER_OK.fullmatch(match.group(0)):
            return match.group(0)
    stray = _STRAY.search(PLACEHOLDER_PAIR.sub(' ', text))
    return stray.group(0) if stray else None


def _check_fields(fields):
    if not isinstance(fields, dict):
        raise TemplateError('fields must be a JSON object')


def _names(text):
    """The field names of a well-formed text, in order of appearance."""
    return [m.group(0)[2:-2] for m in PLACEHOLDER_PAIR.finditer(text)]


def _problems(texts, fields):
    """Raise for the first malformed token, then for missing names, then for non-string values."""
    for text in texts:
        token = placeholder_problem(text)
        if token is not None:
            raise TemplateError('malformed placeholder %s' % token)
    missing, wrong = [], []
    for text in texts:
        for name in _names(text):
            if name not in fields:
                if name not in missing:
                    missing.append(name)
            elif not isinstance(fields[name], str) and name not in wrong:
                wrong.append(name)
    if missing:
        raise TemplateError('missing field(s): %s' % ', '.join(missing))
    if wrong:
        raise TemplateError('field value(s) must be strings: %s' % ', '.join(wrong))


def _substitute(text, fields, escape):
    def replace(match):
        value = fields[match.group(0)[2:-2]]
        return escape(value) if escape is not None else value

    return PLACEHOLDER_PAIR.sub(replace, text)


def fill(text, fields, escape=None):
    """Replace every `{{field}}` of `text` with `fields[field]` in one pass and return the text.

    `escape`, when given, is applied to each value as it goes in (not to the template text).
    """
    if not isinstance(text, str):
        raise TemplateError('the template text must be a string')
    _check_fields(fields)
    _problems([text], fields)
    return _substitute(text, fields, escape)


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, (list, tuple)):
        for entry in value:
            yield from _strings(entry)


def fill_spec(template, fields):
    """Return a `build_message` spec: `template` with its placeholders filled from `fields`.

    Only `subject`, `body_text`, `body_html`, `signature_text` and `signature_html` are filled;
    values going into the two HTML keys are `html.escape`d, the others are inserted as they are (a
    line break landing in the subject is refused by `build_message`). Every other key (`from`, `to`,
    `reply_to`, `attachments`, `in_reply_to`, `references`, ...) is copied as written, and a `{{` or
    `}}` in one is refused as malformed. The template is not changed.
    """
    if not isinstance(template, dict):
        raise TemplateError('the template must be a JSON object')
    _check_fields(fields)
    filled = [key for key in FILLED_KEYS if isinstance(template.get(key), str)]
    for key, value in template.items():
        if key in FILLED_KEYS:
            continue
        for text in _strings(value):
            if '{{' in text or '}}' in text:
                raise TemplateError('malformed placeholder: %s does not take placeholders' % key)
    _problems([template[key] for key in filled], fields)
    spec = dict(template)
    for key in filled:
        spec[key] = _substitute(template[key], fields, html.escape if key in HTML_KEYS else None)
    return spec
