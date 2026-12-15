"""The approval queue's guarded transitions, and the add-on pause lever.

This module is the Django mirror of the four draft POST routes in
`web/server.mjs` (`/api/approve`, `/api/unapprove`, `/api/edit`, `/api/skip`),
which remain the behavioural source of truth. Each function issues exactly
ONE guarded UPDATE: the status precondition lives in the `WHERE` clause, as it
does in every Node route, so the check and the write are a single statement. A
row is never loaded and then saved — that would read the status in one
statement and write in another, and nothing in the database enforces the
transition (`drafts.status` is a plain CHECK over the five legal values, with
no trigger; see `schema.sql`).

Each function returns the row when the write landed, and `None` when the status
precondition refused it — the equivalent of `one()` returning null in
`web/server.mjs`, which the server answers with `NO_CHANGE` and HTTP 200.

`pause_addon`, `resume_addon` and `set_addon_limits` at the bottom are the one
other writer here: the web twins of `soc addon --enabled false --reason` /
`--enabled true` (the operator's central stop for a misbehaving add-on) and of
`soc addon --daily-cap … --min-gap-min …`. They have no Node route to
mirror (`web/server.mjs` never touched `addons`); `bin/soc.mjs#commands.addon`
is their reference, and they follow the same one-guarded-UPDATE shape.

Three details below are parity with the Node routes rather than style:

* `approved_at` is stamped DB-side with `Now()`, because `server.mjs` uses SQL
  `now()`. It is deliberately not `timezone.now()`. (On PostgreSQL Django
  renders `Now()` as `STATEMENT_TIMESTAMP()`, the statement's own clock: a
  DB-side stamp like `now()`, and never a timestamp computed in Python.)
* `skip` with no reason stores NULL, not `''` — `reason || null` in
  `server.mjs`.
* `edit` de-approves: rewriting the body returns the row to `waiting` and
  clears `approved_at`, so text A cannot be approved and text B sent. That
  invariant is pinned on the Node side by `test/web-approval-gate.test.mjs`.

`approve_template` and `unapprove_template` at the bottom apply the same rules to a
`templates` row; their Node counterparts are `POST /api/template-approve` and
`/api/template-unapprove` in `web/server.mjs` (see them).

One deviation from a literal reading of the Node routes, and the reason it is
parity rather than a departure: `edit` normalises the submitted body's line
endings to LF before storing it. `web/index.html` posts `textarea.value` — the
DOM getter, which is LF-only — while this app's «Edit» posts the textarea
through a real form submission, and the HTML form payload rule rewrites every
newline to CRLF. Storing the payload raw therefore rewrites a draft on a save
that edited nothing, and the stored convention everywhere else in the project
is LF (`bin/soc.mjs` writes a file body, `bin/import.mjs` copies the backup).
The publisher in `scout-ext` compares the stored body against a DOM value
character-for-character and against a length limit, so a carriage return is not
cosmetic there. `_lf` lives here, with the write, so every caller of
`queue.edit` gets the rule — the same reason `skip` resolves `reason or None`
here instead of in the view.
"""

from django.db.models.functions import Now

from .models import Addons, Drafts, Templates

# The gate's own answer to a write its status precondition refused, verbatim
# from `web/server.mjs`: a refusal is not an error, it is "nothing changed".
NO_CHANGE = 'nothing changed (wrong status)'

# The statuses an operator can still act on: `edit` and `skip` accept both,
# mirroring `status in ('waiting','approved')` in the two Node routes.
OPEN_STATUSES = ('waiting', 'approved')


def _row(draft_id):
    """The draft as the UPDATE left it, or None when it is gone."""
    return Drafts.objects.filter(pk=draft_id).first()


def _lf(body):
    """`body` with every line ending collapsed to a single LF.

    A browser submits a `<textarea>` with CRLF line endings, so the payload is
    not the text the operator was shown; a non-browser caller of the same route
    (curl, a script) can post a lone CR instead, which is collapsed too, so
    "the stored body carries no carriage return" is one assertion rather than
    two.

    Deliberately NOT `.strip()`, even though `bin/soc.mjs` trims a file body:
    an empty body is a meaningful state on the publisher side — an invitation
    *without* a note — so turning a whitespace-only edit into an empty one
    would change what the save means.
    """
    return body.replace('\r\n', '\n').replace('\r', '\n')


def approve(draft_id):
    """`POST /api/approve`: `waiting` -> `approved`, stamping `approved_at`.

    Applies strictly to this one draft; no other row is touched.
    """
    changed = Drafts.objects.filter(pk=draft_id, status='waiting').update(
        status='approved', approved_at=Now()
    )
    return _row(draft_id) if changed else None


def unapprove(draft_id):
    """`POST /api/unapprove`: `approved` -> `waiting`, clearing `approved_at`."""
    changed = Drafts.objects.filter(pk=draft_id, status='approved').update(
        status='waiting', approved_at=None
    )
    return _row(draft_id) if changed else None


def edit(draft_id, body):
    """`POST /api/edit`: rewrite the body and return the row to `waiting`.

    The approval does not survive the edit: `status` goes back to `waiting` and
    `approved_at` is cleared, so the approver always approves the text that
    will actually be sent.

    The body is stored with LF line endings whatever the caller submitted; see
    `_lf` for why the form payload is not the text to store.
    """
    changed = Drafts.objects.filter(pk=draft_id, status__in=OPEN_STATUSES).update(
        body=_lf(body), status='waiting', approved_at=None
    )
    return _row(draft_id) if changed else None


def skip(draft_id, reason):
    """`POST /api/skip`: hide the draft, storing the reason or NULL."""
    changed = Drafts.objects.filter(pk=draft_id, status__in=OPEN_STATUSES).update(
        status='skipped', skip_reason=reason or None
    )
    return _row(draft_id) if changed else None


def _template_row(template_id):
    """The template as the UPDATE left it, or None when it is gone."""
    return Templates.objects.filter(pk=template_id).first()


def approve_template(template_id):
    """`waiting` -> `approved` for ONE template, stamping `approved_at`.

    The same rules as `approve`: the status precondition is in the `WHERE`
    clause, the stamp is the database's `Now()`, the row is never loaded and
    then saved, and exactly one row moves. A `draft` template is not
    approvable — only the operator's own `waiting` state is.

    This approves the TEXT, once. It creates no draft and sends nothing: no
    code reads an approved template to build a `drafts` row, so "one text, one
    approval" for what is actually sent is still `approve` on a `drafts` row.
    """
    changed = Templates.objects.filter(pk=template_id, status='waiting').update(
        status='approved', approved_at=Now()
    )
    return _template_row(template_id) if changed else None


def unapprove_template(template_id):
    """`approved` -> `waiting` for ONE template, clearing `approved_at`."""
    changed = Templates.objects.filter(pk=template_id, status='approved').update(
        status='waiting', approved_at=None
    )
    return _template_row(template_id) if changed else None


def pause_addon(name, reason):
    """Pause the add-on `name`, storing `reason` (or NULL) and the stamp.

    The web twin of `soc addon --name <name> --enabled false --reason <reason>`
    (`commands.addon` in `bin/soc.mjs`): the same row result, `enabled` false,
    `disabled_reason` the operator's words and `disabled_at` the database's
    clock. A blank reason stores NULL, not `''`, the way `skip` does.

    ONE guarded UPDATE, the precondition `enabled = true` in its WHERE clause.
    Pausing an add-on that is ALREADY paused is a refusal, not a refresh: the
    CLI keeps the existing reason and stamp on a repeated pause unless a new
    reason is given, and a form that quietly rewrote either would erase the
    words of whoever paused it first. The operator who wants a different reason
    uses `soc addon --reason`. An unknown name changes nothing and registers
    nothing — registering is `soc addon`'s job, and an UPDATE cannot insert.

    Touches `enabled`, `disabled_reason` and `disabled_at` only: never `note`,
    `daily_cap`, `min_gap_min` or another add-on's row. Returns the row, or
    None when the precondition refused it (the caller answers `NO_CHANGE`).
    """
    changed = Addons.objects.filter(pk=name, enabled=True).update(
        enabled=False, disabled_reason=reason or None, disabled_at=Now()
    )
    return Addons.objects.filter(pk=name).first() if changed else None


def resume_addon(name):
    """Resume the add-on `name`, clearing the reason and the stamp.

    The web twin of `soc addon --name <name> --enabled true`: `enabled` true and
    both pause columns NULL, so a resumed add-on carries no stale explanation.
    ONE guarded UPDATE with `enabled = false` in its WHERE clause, so resuming
    an add-on that is already active is a refusal and changes nothing. Touches
    no other column and no other row. Returns the row, or None on a refusal.
    """
    changed = Addons.objects.filter(pk=name, enabled=False).update(
        enabled=True, disabled_reason=None, disabled_at=None
    )
    return Addons.objects.filter(pk=name).first() if changed else None


def set_addon_limits(name, daily_cap, min_gap_min):
    """Set BOTH limits of the add-on `name` together; `None` is "no limit".

    The web twin of `soc addon --name <name> --daily-cap <n>|none --min-gap-min
    <n>|none` with both flags given: NULL is no limit of that kind, `0` a
    measured zero, `n` the ceiling (the same three states as a campaign's).
    The caller has already parsed and validated both values; this function
    writes them as given and does not revalidate (the column's CHECK is the
    database's own backstop).

    ONE guarded UPDATE keyed on the primary key, touching `daily_cap` and
    `min_gap_min` only: never `enabled` (so it works on a paused add-on
    without resuming it), `note`, the pause pair, `created_at` or another
    row. An unknown name changes nothing and registers nothing — registering
    is `soc addon`'s job, and an UPDATE cannot insert. Returns the row, or
    None when no such add-on exists (the caller answers `NO_CHANGE`).
    """
    changed = Addons.objects.filter(pk=name).update(daily_cap=daily_cap, min_gap_min=min_gap_min)
    return Addons.objects.filter(pk=name).first() if changed else None


def set_addon_note(name, note):
    """Set the one-line `note` of the add-on `name`; `None` clears it to NULL.

    The web twin of `soc addon --name <name> --note "<text>"`, with the one
    thing the CLI cannot do: clear the note (`note = coalesce($3, addons.note)`
    keeps the old text when no value is given). The caller has already stripped
    and validated the text (one line, at most `views.ADDON_NOTE_MAX` characters)
    and passes `None` for a blank; this function writes it as given.

    ONE guarded UPDATE keyed on the primary key, touching `note` only: never
    `enabled` (so it works on a paused add-on without resuming it), the pause
    pair, `daily_cap`, `min_gap_min`, `created_at` or another row. An unknown
    name changes nothing and registers nothing, since an UPDATE cannot insert.
    Returns the row, or None when no such add-on exists (the caller answers
    `NO_CHANGE`).
    """
    changed = Addons.objects.filter(pk=name).update(note=note)
    return Addons.objects.filter(pk=name).first() if changed else None
