"""Django admin: the ops surface for the `social` database.

Per the v2 conventions (knowledge scout-3) the admin is how people, leads,
questions, campaigns and the send log are maintained; only the approval queue
gets a custom UI, and it has one: `/queue/`. All twelve models are registered
here (twelve tables in the schema; the `channels` table, the `network`
vocabulary, is view-only — the operator's `soc channel` or
`insert into channels` is its writer, every `network` field's choices read it
through `network_choices` in `social/models.py`, and no `network` field is a
foreign key to it on the Django side — see `ChannelsAdmin`): `drafts` view-only
because that queue owns its writes (see
`DraftsAdmin`), `templates` view-only because their text is written by `soc template` and
approved on `/queue/templates/` (see `TemplatesAdmin`), `contact_points` view-only because
`soc contact` owns their rules (see `ContactPointsAdmin`), `posts` view-only because
`soc post` owns the upsert-on-url and add-on attribution rules (see `PostsAdmin`), and `addons` view-only because its
registrations belong to `soc addon` and its pause/resume lever and limits form to `/queue/addons/` —
though its health and last report, which no CLI command shows, are read here (see
`AddonsAdmin`).

The changelists carry the content the Node screen (`web/index.html`, the
parity reference) puts in front of the operator, so each of its panes is
readable here without opening a detail page: the reply text and the person's
name for 'Replies to us', the question and our answer for 'Market questions', the
headline and the message count for 'People', the headline and the pain for
'Leads'. 'Sent' is `LedgerAdmin` and 'Waiting on you' is the approval queue at
`/queue/`.

'People' carries one thing no Node pane does, because none could answer it:
whose turn it is with a person. A person who replied and was never answered
looked identical there to one we messaged who has not replied
(`PeopleAdmin.turn` and `WhoseTurnFilter`). Its sidebar also carries two network
questions: `network` ("filed on", `people.network` alone) and `reached on`
(`ContactChannelFilter`: filed on OR holding a contact point on that channel, as
`soc people --network` answers). `reached on` offers the channels of the `channels`
table, which every contact point's channel is a row of (`contact_points_channel_fkey`).
A third, `contact point` (`NoContactPointFilter`, "own network has none"), is the twin of
`soc people --no-contact-point`: the people with no contact point on their own network
(`people.network`), whatever the status of any other contact point, which is where a
shared-profile collision shows up.
A fourth, `same name` (`SameNameFilter`), is the twin of `soc same-person`: the people another
person row shares a normalised name with (on another network, or on any), so "same human,
different channel" candidates are listed. A match is a candidate only (names collide); nothing is
merged here and merging stays `soc merge-person`.
The People changelist also prints that same union per row in a read-only `reached on`
column beside `network` (`PeopleAdmin.reached_on`), and the Leads changelist carries the
same union (`LeadsAdmin.reached_on`) from the same function.

They also carry that screen's *click-through* (`_link`). The parity reference
puts six anchors in front of the operator, and five of them belong to tables
this admin owns: the person's profile in 'People' and 'Leads', the question's
source in 'Market questions', the thread a reply sits in for 'Replies to us', and
the publication in 'Sent'. (The sixth, the drafts pane's 'where to', is served by
`/queue/`.) The lead funnel's whole action is "comment on their post, then
connect with a note", so reaching the post or the profile must not cost a
detail page — and a changelist renders a `TextField` as text, which is why
`LedgerAdmin`'s plain `url` column was never clickable and why 'Sent' matched
that pane in its *values* rather than column for column.

The detail pages are the other half of the same surface, and one of them
carries the roadmap's headline question: opening a person asks "what happened
with them, in which campaign?" (`PeopleAdmin.history`). A person's own columns
answer none of it — the drafts addressed to them live in `drafts.target_person`
and the messages in `interactions.person`, which is plain text with no relation
to lean on — so the change page shows both as read-only tables under the form, with a
third for the person's contact points (`contact_points.person`). What we
learned about the person (`PERSON_RESEARCH_FIELDS`, written by `soc person`) is read-only
there too, above the history.

Long text is shown as one truncated line (`_preview`): a changelist cell is a
scanning surface, and the full value is one click away on the detail page.
"""

import re
from datetime import timedelta

from django import forms
from django.contrib import admin
from django.contrib.postgres.aggregates import StringAgg
from django.contrib.admin.utils import display_for_value
from django.core.exceptions import ValidationError
from django.db import connection
from django.db.models import (
    Count,
    DateField,
    DateTimeField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    Func,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    Subquery,
    TextField,
    Value,
)
from django.db.models.functions import Cast, Coalesce, Now
from django.urls import reverse
from django.utils import timezone
from django.utils.html import format_html, format_html_join
from django.utils.http import urlencode
from django.utils.text import smart_split, unescape_string_literal

from . import queue
from . import campaign_cap
from .addon_figures import annotate_figures
from .links import web_href
from .models import (
    Addons,
    Campaigns,
    Channels,
    ContactPoints,
    Drafts,
    Interactions,
    Leads,
    Ledger,
    People,
    Posts,
    Questions,
    Templates,
    network_choices,
)

admin.site.site_header = 'Yatfa Scout admin'
admin.site.site_title = 'Yatfa Scout'
admin.site.index_title = 'Social presence data'
# 'View site' in the admin header, the one outbound link the admin offers.
# Unset, it defaults to `/`, which this project did not serve at all until the
# root route landed beside this line — and even now `/` is only a redirect to
# the queue, so pointing straight at the queue saves the hop and says where
# the link goes. The stock `admin/base.html` renders whatever
# `AdminSite.each_context` puts here, so this one line replaces a custom
# `AdminSite` or a `base_site.html` override. The login page carries no such
# link: Django renders the site link only in the authenticated staff header.
admin.site.site_url = '/queue/'

# Long enough for the first sentence of a reply or a question, short enough to
# leave the scanning columns beside it readable.
PREVIEW_LIMIT = 90

# How many rows each of a person's three history tables shows. The change page
# is a summary, not an export: past this it says how many more there are
# rather than rendering them all, so a person with a thousand messages opens
# just as fast as one with two.
HISTORY_LIMIT = 50


def _campaign_name(row):
    """The name of the campaign `row` belongs to, or None when it names none.

    `row` is anything with a `campaign` foreign key: a draft (`drafts.campaign`)
    or an interaction (`interactions.campaign`, the message's own column, which
    every writer fills, so a reply and an imported past contact name their
    campaign without a draft to stand on). One hop either way, and one
    `select_related('campaign')` keeps it off the per-row path. None is the
    honest answer for a row that names no campaign — a draft written before
    campaigns existed, an unlinked reply, a history row imported with no
    `campaign` — and the caller decides what that reads as on its own surface
    (`InteractionsAdmin.campaign_name` leaves it to the admin's empty marker;
    the person's history renders `-`).

    One helper for both surfaces on purpose: the changelist column and the
    person's history answer the same "which campaign?", and two copies of the
    rule is how they drift apart.
    """
    if row is None or row.campaign is None:
        return None
    return row.campaign.name


def _history_table(title, headings, rows, hidden=0):
    """One small table for the person's change page.

    Every cell is free-form operator text — a campaign name, a status label, a
    message body — so each one goes through `format_html_join` rather than
    into a hand-built string: markup in a message must reach the page as text.
    The message text is a `_preview`, which is a plain string, so nothing
    handed in here is marked safe by mistake.

    `rows` is a list of tuples of strings, None already replaced by the
    caller's empty marker (`format_html` would render a None cell as the word
    "None"). An empty table says "none" in a spanning cell rather than
    rendering headers over nothing, and `hidden` is how many rows the cap cut,
    stated in a line under the table so a truncated table never reads as a
    complete one.
    """
    head = format_html_join('', '<th>{}</th>', ((heading,) for heading in headings))
    if rows:
        body = format_html_join(
            '',
            '<tr>{}</tr>',
            (
                (format_html_join('', '<td>{}</td>', ((cell,) for cell in row)),)
                for row in rows
            ),
        )
    else:
        body = format_html('<tr><td colspan="{}">none</td></tr>', len(headings))
    more = format_html('<p class="scout-history-more">{} more</p>', hidden) if hidden else ''
    return format_html(
        '<table class="scout-history-table"><caption>{}</caption>'
        '<thead><tr>{}</tr></thead><tbody>{}</tbody></table>{}',
        title,
        head,
        body,
        more,
    )


def _preview(value, limit=PREVIEW_LIMIT):
    """`value` as one line for a changelist cell, truncated at `limit`.

    Returns None for a missing value, so the admin renders its own empty
    marker instead of a blank cell — `interactions.text`, `questions
    .yatfa_answer`, `people.headline` and `leads.pain` are all nullable, and
    "nothing stored" must not look like "stored and empty".
    """
    if value is None:
        return None
    text = ' '.join(str(value).split())
    if len(text) <= limit:
        return text
    return text[:limit].rstrip() + '…'


def _link(url, label):
    """`label` as an anchor to `url`, or `url` as plain text if it is not one.

    Shares `_preview`'s convention: None for a missing value, so the admin
    renders its own empty marker rather than an empty or dead anchor —
    `people.profile`, `questions.url`, `interactions.post_url` and
    `ledger.url` are all nullable, and "nothing stored" must not look like
    "stored and clickable".

    Which values may become an `href` is `links.web_href`'s decision, not this
    module's: the queue card's 'where to' asks the same question about the same
    kind of free-form column, and the rule answering it twice is how the two
    surfaces drifted apart in the first place. That module's docstring carries
    the reason the check exists at all.

    What to render instead is this surface's own decision: anything
    `web_href` rejects falls through to `_preview`, which is the honest
    rendering for a value that is simply not a link, and keeps a long one from
    widening the scanning column. `format_html` does the escaping on top, so a
    value carrying a quote cannot close the attribute and open a second one.

    `label` is the column's own header, so the header and the link say the
    same word and the column needs no second vocabulary.
    """
    if url is None:
        return None
    href = web_href(url)
    if href is not None:
        return format_html('<a href="{}" target="_blank" rel="noopener">{}</a>', href, label)
    # `_preview` of a whitespace-only value is the empty string, which would
    # render as a blank cell; the empty marker is the honest cell there.
    return _preview(url) or None


# `people.attributes` keys follow the template placeholder syntax (schema.sql, `templates`), the
# same pattern `soc person --attr` checks in bin/soc.mjs.
ATTRIBUTE_KEY = re.compile(r'[a-z][a-z0-9_]*')


class AttributesField(forms.JSONField):
    """The admin box for `people.attributes`: a JSON object of string values.

    Two things the stock `forms.JSONField` gets wrong for this column. An empty
    box cleans to None, and `attributes` is NOT NULL (default `{}`), so an
    operator clearing the box would hit a database error on save; here an empty
    box is `{}`. And it accepts any JSON (a list, a number), where the column's
    CHECK allows only an object. The same two rules `soc person` applies are
    checked here, so the admin cannot store a key a placeholder could never name
    or a value that is not a string. Storage only: nothing reads the object.
    """

    def to_python(self, value):
        if value in self.empty_values:
            return {}
        parsed = super().to_python(value)
        if parsed is None:
            return {}
        if not isinstance(parsed, dict):
            raise ValidationError('Enter a JSON object, for example {"first_name": "Ann"}.', code='invalid')
        for key, item in parsed.items():
            if not ATTRIBUTE_KEY.fullmatch(key):
                raise ValidationError(
                    'Attribute key "%(key)s": a key is [a-z][a-z0-9_]*.', code='invalid', params={'key': key}
                )
            if not isinstance(item, str):
                raise ValidationError(
                    'Attribute "%(key)s": the value must be a string.', code='invalid', params={'key': key}
                )
        return parsed


class EmptyTextIsNullAdmin(admin.ModelAdmin):
    """An empty textarea over a nullable `text` column stores NULL, not `''`.

    A change form submits *every* field, so an operator correcting one column
    also rewrites the row's unset ones — and on origin/main each of those
    rewrites turned `NULL` into `''`. Measured on this project's own backup
    rows: submitting a change form exactly as it rendered, with nothing
    edited, changed two columns on a person (`followers`, `relevance`), one on
    a question (`yatfa_answer`), two on an interaction (`parent_url`, `note`)
    and one on a lead (`pain`). The add form did it too — a new person was
    born with all five optional columns `''`.

    `schema.sql` gives a nullable `text` column exactly one "no value" state,
    `NULL`, and the rest of the project agrees: `makeFlag` in `lib/cli.mjs`
    defaults an absent flag to `null`, `bin/import.mjs` binds `?? null` on
    every optional column, this project's own queue writes
    `skip_reason=reason or None` (`queue.skip`), and the backup carries zero
    empty strings. The admin was the only writer producing one.

    Why that is worth a guard, given a changelist cell renders the two
    identically (`admin.utils.display_for_field` returns `empty_value_display`
    for anything in `field.empty_values`): the machinery the operator
    *navigates by* is not identical.

      * `AllValuesFieldListFilter` offers "no value" as `?segment__isnull=
        True`, and `segment` is in `PeopleAdmin.list_filter`. Of the 24 people
        in the backup, six have no segment; that filter returned six rows
        before an unedited save of one of them and five after — the saved
        person moved behind a second choice, `?segment=`, whose rendered label
        is the empty string, an invisible link in the 'segment' sidebar. An
        operator filtering 'segment: Empty' to find the people still needing a
        segment silently stops seeing the ones they have already opened.
      * Postgres sorts NULLs last and `''` first, so ascending by 'segment'
        the saved row leads the changelist while the untouched ones sit at the
        bottom.

    The cause is a framework asymmetry rather than anything this project did.
    In Django 5.2.19 `CharField.formfield` carries

        if self.null and not connection.features.interprets_empty_strings_as_nulls:
            defaults['empty_value'] = None

    and `TextField.formfield` has no such line: it passes only `max_length`
    and the `Textarea` widget and spreads `**kwargs`. So a nullable
    `TextField` builds a `forms.CharField` whose `empty_value` is `''`, an
    empty textarea cleans to `''`, and the model stores it. `inspectdb` emits
    `TextField` for every `text` column, which is why this project met the gap
    on 22 columns at once (People 5, Interactions 6, Questions 6, Ledger 2,
    Leads 3; `campaigns.purpose` joined the census later, with the campaign
    spine). This mixin passes for `TextField` exactly what Django already
    passes for `CharField`.

    Three details of the guard, each load-bearing:

      * `kwargs.setdefault`, not assignment — a per-field override elsewhere
        in this module must keep winning.
      * `db_field.null` — a non-null column's only "no value" state *is* `''`,
        so writing NULL there would be the defect rather than the fix. It is
        not behaviour-bearing on today's schema (every non-nullable
        `TextField` here is required, so an empty submission is a form error
        either way); it stays as a narrowing of intent.
      * `isinstance(..., TextField)` — the census is deliberately *not*
        "every field that cleans an empty submission to `''`". Asked that way
        across every writable admin's change form it answered 25, the three
        extras being `User.email`, `User.first_name` and `User.last_name`
        from `django.contrib.auth`: a `CharField` and an `EmailField`, and
        `null=False`, so `''` is the right stored value there and `UserAdmin`
        must not inherit this.

    `DraftsAdmin` deliberately does not inherit it either: it is view-only, so
    it builds no form and its seven nullable columns are unreachable from here —
    the approval queue (`social/queue.py`, `/queue/`) owns every write to
    `drafts`.

    Nothing rendered changes: this decides only what a form field *cleans* on
    submit. Clearing a field now means "nothing stored" rather than "stored
    and empty", which is the answer the CLI already gives; a whitespace-only
    submission lands there too, because `forms.CharField` strips before
    testing emptiness — the same answer `links.web_href` gives a
    whitespace-only URL.

    Inherited explicitly at each writable admin — beside
    `FrozenPrimaryKeyAdmin` on the five adopted ones, and alone on
    `CampaignsAdmin`, whose surrogate key reaches no form so that mixin would
    have nothing to freeze — rather than folded into it, so the rule is
    visible where it applies, `drafts` cannot acquire it by accident, and
    neither mixin drags the other along.
    """

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if isinstance(db_field, TextField) and db_field.null and db_field.choices is None:
            kwargs.setdefault('empty_value', None)
        return super().formfield_for_dbfield(db_field, request, **kwargs)


class FrozenPrimaryKeyAdmin(admin.ModelAdmin):
    """Offers an existing row's primary key for reading, never for editing.

    `people`, `interactions` and `questions` declare an operator-supplied
    `text PRIMARY KEY`, so the key is an ordinary editable field — which is
    right on the *add* form, where the operator must supply it, and destructive
    on the *change* form, where editing it does not rename the row. Django runs
    no uniqueness check on a primary key once the instance exists
    (`Model._perform_unique_checks` skips the pk unless `_state.adding`), and
    `Model._save_table` then issues `UPDATE … WHERE id = <the submitted
    value>`: no row matches and the save falls through to an INSERT, copying
    the row under the new id and leaving every reference pointing at the
    original; a *different* row matches and that row's columns are overwritten
    with this form's values. The admin reports success either way, and in the
    overwrite case the row count does not move, so no count-based surface
    reveals it. Measured on this project's own data: `q-003` resubmitted as
    `q-004` — one slipped digit — replaced `q-004`'s recorded market question
    and left the table seven rows long.

    The id scheme here is what makes that a live hazard rather than a
    curiosity: `interactions` are hand-minted sequentials
    (`li-20261023-01`…), `questions` are `q-001`…`q-007`, and the three
    text-keyed tables hold 42 id pairs exactly one keystroke apart.

    So the key becomes readonly as soon as there is a row to protect. A
    readonly field is excluded from the generated form, so a submitted value
    cannot reach the instance at all — the guard is the absence of the field,
    not a validation that could be bypassed. The key still *renders* on the
    change page (as `<div class="readonly">li:anna</div>`), because the
    operator needs to see which row they are editing, and the add form is
    untouched, including its duplicate-key error.

    ⚠️ The discriminator is `pk.formfield() is None`, not `pk.editable`. Every
    one of this project's twelve models reports `editable = True` on its
    primary key, `BigAutoField` included — `AutoFieldMixin.formfield` returns
    None instead, which is how a generated id stays out of forms. Freezing on
    `editable` would therefore add a readonly `id` row to the `campaigns`,
    `drafts`, `leads`, `ledger`, `templates`, `contact_points` and `posts` detail pages,
    which never showed one; `formfield() is None` splits the twelve cleanly 5/7. Of the five
    on the text side, three are the writable admins that inherit this and the other two
    are `addons` and `channels`, whose admins are view-only and inherit nothing: they render no
    form, so there is no key to freeze. Both halves — the split, and the
    view-only exception — are pinned by
    `tests/test_admin_primary_key_frozen.py`.

    Renaming a row on purpose is not provided here, and this is not a
    substitute for one: it would have to re-point every referencing column
    (`interactions.person`, `questions.asker`, `leads.person`, …), several of
    which carry no foreign key in `schema.sql` at all. The honest answer today
    is a surface that refuses rather than one that silently corrupts.

    One rendering consequence, accepted rather than worked around: the key's
    row moves to the *bottom* of the change page's fieldset, because
    `ModelAdmin.get_fields` lays out the form's fields and then the readonly
    ones. Pinning its old position would mean declaring explicit
    `fields`/`fieldsets` on five admins, which trades one line of layout for
    five hand-maintained column lists that a new column would silently miss.
    """

    def get_readonly_fields(self, request, obj=None):
        readonly = tuple(super().get_readonly_fields(request, obj))
        if obj is None:
            # The add form: the operator supplies the key, so it must stay
            # editable and required there.
            return readonly
        pk = self.model._meta.pk
        if pk.formfield() is None or pk.name in readonly:
            # A database-generated key reaches no form in the first place, so
            # naming it here would only add a row to a detail page that never
            # had one.
            return readonly
        return readonly + (pk.name,)


def _figure_link(total, changelist, query):
    """`total` as an anchor to `changelist` filtered by `query`, or plain at zero.

    A figure is linked only where the target changelist can select exactly the
    rows the figure counts, so the list a click opens has as many rows as the
    number shown. On the add-ons pane that is `failed` and `replies`; `sent_24h`
    is deliberately NOT linked. It is a 24-hour window on `drafts.sent_at`,
    while `interactions.ts` is text and the Interactions changelist has no
    equivalent window, so a link would open a list larger than the number
    shown. On the campaigns pane it is `people contacted` and `needs a reply`
    (the People changelist's `campaign` and `turn` filters select exactly those
    people) and `skipped` (the Drafts changelist's `campaign` and `status`
    filters select exactly those drafts); `people replied` is NOT, because "has an inbound message attributed to this
    campaign" is not a filter People offers, and a link to a wider list would overstate it.

    Zero stays plain: a link to an empty list would promise rows that are not
    there. The query goes through `urlencode` and the anchor through
    `format_html`, the module's convention.
    """
    if not total:
        return total
    return format_html('<a href="{}?{}">{}</a>', reverse(changelist), urlencode(query), total)


def _last_direction():
    """The direction of a person's latest message, as an annotation expression.

    `interactions.person` carries no foreign key, so this is a correlated
    subquery over the outer `People` row. `-ts` is the order every surface that
    reads a person's messages already uses, and `-id` only breaks a tie between
    two rows that carry the same free-text stamp. The limit on reading it as a
    clock is `WhoseTurnFilter`'s docstring. NULL for a person nobody has
    written to or heard from.

    One definition: `PeopleAdmin.get_queryset` annotates it and
    `_awaiting_reply_people` filters on it, so the People column, its `turn`
    filter and the Campaigns `needs a reply` figure cannot disagree.
    """
    return Subquery(
        Interactions.objects.filter(person=OuterRef('pk'))
        .order_by('-ts', '-id')
        .values('direction')[:1],
        output_field=TextField(),
    )


def _has_open_draft():
    """Whether an open draft is addressed to the outer `People` row.

    "Open" is `queue.OPEN_STATUSES`, the queue's own definition, imported
    rather than re-spelled; `WhoseTurnFilter`'s docstring carries why `draft`
    is excluded.
    """
    return Exists(
        Drafts.objects.filter(target_person=OuterRef('pk'), status__in=queue.OPEN_STATUSES)
    )


def _last_sent_at():
    """When the newest SENT draft addressed to the outer `People` row went out.

    A correlated `Max` over `drafts.sent_at` for `status='sent'` drafts of the
    person (any campaign): one subquery, no join, so a person with several sent
    drafts is still one row and costs no query per row. `sent_at` is the one
    `timestamptz` clock in this chain; `interactions.ts` is free text and is
    never read as an age (`WhoseTurnFilter`'s docstring). NULL for a person with
    no sent draft: an unknown age, not zero and not today.

    One definition: `PeopleAdmin.get_queryset` annotates it, the `last sent`
    column shows it and `FollowUpDueFilter` ages by it.
    """
    return Subquery(
        Drafts.objects.filter(target_person=OuterRef('pk'), status='sent')
        .order_by()
        .values('target_person')
        .annotate(_latest=Max('sent_at'))
        .values('_latest'),
        output_field=DateTimeField(),
    )


def _contact_channels(outer='pk'):
    """The distinct channels of the outer row's person's contact points, comma-joined.

    A correlated `StringAgg(distinct=True)` over `contact_points.channel`: one subquery,
    no join, so a person with several contact points is still one row and costs no query
    per row. Any contact-point status counts (`bounced` and `opted_out` too), as in
    `ContactChannelFilter`. NULL for a person with no contact point. `_reached_on` splits it
    on the comma, which a channel name (a row of the `channels` table) never holds.

    `outer` names the outer column holding the person's id: `'pk'` for `People` (the
    default), `'person'` for `Leads`. Its two consumers are `PeopleAdmin.reached_on` and
    `LeadsAdmin.reached_on`.
    """
    return Subquery(
        ContactPoints.objects.filter(person=OuterRef(outer))
        .order_by()
        .values('person')
        .annotate(_channels=StringAgg('channel', ',', distinct=True))
        .values('_channels'),
        output_field=TextField(),
    )


def _reached_on(network, contact_channels):
    """Every channel a person is reached on: `people.network` UNION their contact points'.

    Distinct, sorted, comma-joined, names as stored; never empty while the person's network
    is set (the network they are filed on is always a member). `contact_channels` is the
    comma-joined `_contact_channels` annotation (None or empty for no contact point). The
    one function behind `PeopleAdmin.reached_on` and `LeadsAdmin.reached_on`, so the two
    columns cannot drift; it matches the Node screen's "Reached on" line.
    """
    channels = {c for c in (contact_channels or '').split(',') if c}
    if network:
        channels.add(network)
    return ', '.join(sorted(channels))


def _awaiting_reply_people():
    """The primary keys of everyone whose turn it is with us: "needs a reply".

    Their message is the latest and no open draft of ours is addressed to them
    — the rows `WhoseTurnFilter`'s `me` choice selects, built from the same two
    helpers `PeopleAdmin.get_queryset` annotates with, so "needs a reply" has
    one definition. A subquery of keys rather than a list, so it stays inside
    the one statement of whichever query embeds it.
    """
    return (
        People.objects.annotate(last_direction=_last_direction(), has_open_draft=_has_open_draft())
        .filter(last_direction='in', has_open_draft=False)
        .values('pk')
    )


def _contacted_in(campaign, person):
    """Whether `person` has been contacted in `campaign`: the one definition.

    True when EITHER a SENT draft of the campaign is addressed to the person
    (`drafts.target_person`) OR an outbound message names the campaign
    (`interactions.direction='out'`, `interactions.campaign_id`, `interactions.person`)
    — the second is how a past contact loaded by `bin/import.mjs` counts, since it
    has a message and no draft. `soc sent` writes both, and the person counts once:
    this is a condition on the person, not a count of rows.

    `campaign` and `person` are expressions: an integer id and `OuterRef('pk')` in
    `CampaignFilter` (the People row is the outer one), `OuterRef(OuterRef('pk'))`
    and `OuterRef('pk')` in `_people_contacted_count` (the campaign is two levels
    out). `interactions.person` carries no foreign key, so a message whose person
    is not a `people` row is counted by nothing: the People list cannot show it,
    and a figure must equal the rows its link opens.

    One definition: `CampaignFilter` filters on it and `CampaignsAdmin.get_queryset`
    counts over it, so the number on the Campaigns pane and the People list its
    link opens cannot disagree.
    """
    return Exists(
        Drafts.objects.filter(target_person=person, campaign_id=campaign, status='sent')
    ) | Exists(
        Interactions.objects.filter(person=person, direction='out', campaign_id=campaign)
    )


def _replied_in(campaign, person):
    """Whether `person` has REPLIED in `campaign`: the one definition.

    True when the person has an inbound message (`interactions.direction='in'`)
    that names the campaign (`interactions.campaign_id`, which `soc inbound`
    fills from the parent out-row) OR names no campaign at all. The NULL arm is
    deliberate: a reply that names no campaign — a legacy row, or an
    `--reply-to`-less `soc inbound` — keeps counting for every campaign its
    sender was contacted in, so no pre-existing figure drops. A reply naming
    some OTHER campaign does not count here. The person counts once however
    many replies match: this is a condition on the person, not a count of rows.

    It is a condition and not a contact: a reply naming a campaign its sender
    was never contacted in counts nowhere, because `_people_contacted_count`
    only ever applies it to the people `_contacted_in` selects (replied <=
    contacted).

    `campaign` and `person` are expressions, exactly as for `_contacted_in`:
    inside `_people_contacted_count` the campaign is two levels out
    (`OuterRef(OuterRef('pk'))`) and the person one (`OuterRef('pk')`), because
    this `Exists` sits in a condition over `People` which is itself the
    subquery of the `Campaigns` row.
    """
    return Exists(
        Interactions.objects.filter(person=person, direction='in').filter(
            Q(campaign_id=campaign) | Q(campaign_id__isnull=True)
        )
    )


def _people_contacted_count(*conditions):
    """A correlated count of the people contacted in the outer `Campaigns` row.

    A `Subquery` over `People` filtered by `_contacted_in` and by any further
    `conditions` (each a filter over the same `People` row), so the widened
    "contacted" set — which a join over `drafts` cannot express — stays inside
    the one statement of the changelist rather than costing a query per row.
    `People` is the counted relation, so the count is distinct by person by
    construction. `Coalesce` to 0: a grouped subquery over no rows is NULL, and
    a campaign nobody has been contacted in must read a real `0`.
    """
    contacted = People.objects.filter(
        _contacted_in(OuterRef(OuterRef('pk')), OuterRef('pk')), *conditions
    )
    return Coalesce(
        Subquery(
            contacted.order_by()
            .annotate(_group=Value(1))
            .values('_group')
            .annotate(_n=Count('pk'))
            .values('_n'),
            output_field=IntegerField(),
        ),
        0,
    )


class WhoseTurnFilter(admin.SimpleListFilter):
    """Whose move it is with a person — the 'turn' column, as a sidebar filter.

    Four choices, one per state the column shows, and each choice selects
    exactly the rows the column labels that way. Both read the two annotations
    `PeopleAdmin.get_queryset` adds — `last_direction` and `has_open_draft` —
    so the cell and the filter selecting it cannot disagree: there is one
    definition of "whose turn", not a SQL one and a Python one.

      * **needs a reply** — their message is the latest and no open draft of
        ours is addressed to them: nothing is in the pipeline, and this is the
        operator's worklist.
      * **reply being written** — their message is the latest and an open
        draft exists: the work is on its way and sits in `/queue/`.
      * **waiting on them** — our message is the latest.
      * **no messages yet** — no message in either direction, whatever drafts
        may be queued for them: a draft is not a message.

    "Open draft" is `queue.OPEN_STATUSES` (`waiting`, `approved`) and nothing
    else — deliberately, not by omission. The approval queue is the operator's
    view of what can be acted on, and this column is the same view: a draft
    still in `draft` status is the agent composing it, is not on `/queue/`,
    and can be neither approved nor skipped from there, so counting it would
    mark a person "reply being written" while the queue holds nothing for
    them. `soc add --status draft` mints exactly such a row
    (`test/soc-add-status-guard.test.mjs`), and it stays out until the agent
    hands it over. The constant is imported rather than re-spelled so this
    definition and the queue's cannot drift apart.

    ⚠️ "Latest" is a DISPLAY order, not a clock. `interactions.ts` is free text
    — `soc` writes `YYYY-MM-DD HH:MM`, and older rows may carry a leading `~`
    for an approximate stamp — so `-ts` is a text sort under the database's
    collation, where (measured on this project's `C.UTF-8`) an approximate
    stamp sorts after every plain one and so reads as the most recent. The
    same order, with the same limit, as `PeopleAdmin.history` and
    `InteractionsAdmin.ordering`; `views._prior_contact`'s docstring carries
    the measurement. The column is deliberately NOT casting `ts` to
    `timestamptz` to sort by a real instant: the column holds a UTC-naive
    stamp, so a cast reads it in the SERVER's timezone and one stamp becomes
    two different instants under two server settings — the trap `schema.sql`
    documents on the add-on limits, which is why those read `drafts.sent_at`.

    An unknown value — a stale bookmark, a hand-edited URL, `?turn=mine` —
    narrows nothing and the changelist still renders with every row. The
    parameter is claimed whatever its value, which is what keeps it out of
    Django's `DisallowedModelAdminLookup` (its answer to a parameter no filter
    owns is a redirect, not a page), and no choice reads as selected; `?turn=`
    (empty) is the same case.
    """

    title = 'whose turn'
    parameter_name = 'turn'

    def lookups(self, request, model_admin):
        return (
            ('me', 'needs a reply'),
            ('writing', 'reply being written'),
            ('them', 'waiting on them'),
            ('none', 'no messages yet'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'me':
            return queryset.filter(last_direction='in', has_open_draft=False)
        if value == 'writing':
            return queryset.filter(last_direction='in', has_open_draft=True)
        if value == 'them':
            return queryset.filter(last_direction='out')
        if value == 'none':
            return queryset.filter(last_direction__isnull=True)
        return queryset


class FollowUpDueFilter(admin.SimpleListFilter):
    """People we wrote to who have gone quiet: a follow-up is due, aged by `sent_at`.

    The People changelist's answer to `soc waiting-on-them [--quiet-days N]`
    (`bin/soc.mjs`, `commands['waiting-on-them']`, pinned by
    `test/soc-waiting-on-them.test.mjs`): the same population, from the same
    definition. It is deliberately WIDER than the ageless «waiting on them»
    choice of `WhoseTurnFilter` (left untouched), which has no age, keeps a
    person whose follow-up is already queued and ignores contact points. Here a
    person is listed when

      * their latest message is ours (`last_direction='out'`),
      * no open draft is addressed to them (`has_open_draft` is false: `waiting`
        or `approved` hides a person, `draft` does not), and
      * none of their contact points is `bounced` or `opted_out`: chasing an
        opt-out must never be invited.

    Choices: `any` (any age) and `7`, `14`, `30` (quiet that many days or more).
    A number additionally needs `last_sent_at <= now() - N days`, INCLUSIVE, on
    the DATABASE clock (`Now()`), never Python's `timezone.now()` and never
    `interactions.ts`, which is free text. A person with an out message but no
    sent draft has an unknown age: `any` keeps them, a number excludes them.

    An unknown value — `?due=abc`, `?due=` — narrows nothing and the changelist
    still renders with every row. The parameter is claimed whatever its value,
    which is what keeps it out of Django's `DisallowedModelAdminLookup` (a
    redirect, not a page), the rule `WhoseTurnFilter` and `CampaignFilter` follow.
    """

    title = 'follow-up due'
    parameter_name = 'due'

    DAYS = {'7': 7, '14': 14, '30': 30}

    def lookups(self, request, model_admin):
        return (
            ('any', 'any age'),
            ('7', 'quiet 7+ days'),
            ('14', 'quiet 14+ days'),
            ('30', 'quiet 30+ days'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value != 'any' and value not in self.DAYS:
            return queryset
        queryset = queryset.filter(last_direction='out', has_open_draft=False).exclude(
            Exists(
                ContactPoints.objects.filter(
                    person=OuterRef('pk'), status__in=('bounced', 'opted_out')
                )
            )
        )
        if value in self.DAYS:
            queryset = queryset.filter(
                last_sent_at__lte=Now() - timedelta(days=self.DAYS[value])
            )
        return queryset


class _ReachedOnFilter(admin.SimpleListFilter):
    """Shared base of the "reached on" filters: filed on a network OR holding a contact point on it.

    A subclass names the two lookups that differ per changelist: `network_lookup`, the model's
    path to `people.network` (`network` on People, `person__network` on Leads), and
    `person_ref`, the outer column holding the person's id (`pk` on People, `person` on Leads).
    Everything else is the one rule the CLI states as `people.network = $1 OR EXISTS (a
    contact_points row on that channel)`.
    """

    title = 'reached on'
    parameter_name = 'channel'
    network_lookup = 'network'
    person_ref = 'pk'

    def lookups(self, request, model_admin):
        return tuple((name, label) for name, label in network_choices())

    def queryset(self, request, queryset):
        value = self.value()
        if not value or value not in {name for name, _ in network_choices()}:
            return queryset
        return queryset.filter(
            Q(**{self.network_lookup: value})
            | Exists(
                ContactPoints.objects.filter(
                    person=OuterRef(self.person_ref), channel=value
                )
            )
        )


class ContactChannelFilter(_ReachedOnFilter):
    """People reachable on a channel: filed on it OR holding a contact point on it.

    The People changelist's answer to `soc people|needs-reply|waiting-on-them
    --network` (`bin/soc.mjs`), which match `people.network = $1 OR EXISTS (a
    contact_points row on that channel)`. The plain `network` filter beside it
    reads `people.network` alone, so a person filed on linkedin who also holds an
    email contact point was listed under linkedin here and under email in the CLI;
    this filter is the same question with the same answer, and `network` is kept
    as it was for the question "filed on".

    The choices are `network_choices()` — the `channels` table, cached, the
    vocabulary every other `network` field offers. A contact point whose channel
    is not a row there (`contact_points.channel` is a foreign key to `channels`, so
    that cannot happen on a database migrated from schema.sql) would NOT be offered:
    the choices stay the one `channels` vocabulary.

    The contact-point half is an EXISTS, so a person with two matching contact
    points is one row. Any contact-point status counts, `bounced` and `opted_out`
    included, exactly as the CLI counts them: this filter says where a person
    can be found, not whether to write to them.

    An unknown value — a stale bookmark, `?channel=nonsense`, `?channel=` —
    narrows nothing and the changelist still renders with every row. The
    parameter is claimed whatever its value, which keeps it out of Django's
    `DisallowedModelAdminLookup` (a redirect, not a page), the rule
    `WhoseTurnFilter` and `FollowUpDueFilter` follow.
    """

    network_lookup = 'network'
    person_ref = 'pk'


class LeadReachedOnFilter(_ReachedOnFilter):
    """Leads whose person is reachable on a channel: the Leads twin of `soc leads|due-back --network`.

    `soc leads` and `soc due-back` (`bin/soc.mjs`) keep a lead when its person is filed on
    that network (`people.network`) OR holds a contact point on that channel, any status. This
    is `ContactChannelFilter`'s rule through the lead's `person` (`person__network`, and the
    EXISTS correlated on `leads.person`), so a lead filed on linkedin whose person also holds
    an email contact point is listed under both, once, `bounced` and `opted_out` included.
    The same channel the read-only `reached on` column prints.

    An unknown, empty or stale value narrows nothing and the page renders, as for
    `ContactChannelFilter`.
    """

    network_lookup = 'person__network'
    person_ref = 'person'


class NoContactPointFilter(admin.SimpleListFilter):
    """People with no contact point on their own network: `soc people --no-contact-point`.

    The People changelist's answer to `soc people --no-contact-point` (`bin/soc.mjs`),
    which keeps `NOT EXISTS (a contact_points row where cp.person = p.id and cp.channel
    = p.network)`. These are the people the contact-point backfill could not file for
    because two people share a profile and the later one collided on the unique
    address; the collision is found here, where it is fixed.

    Any contact-point status counts as present, `bounced` and `opted_out` included, as
    the console counts them; a contact point on ANOTHER channel does not. The test is an
    EXISTS, so there are no duplicates and no DISTINCT.

    One choice, `missing`. Any other value — a stale bookmark, `?own_contact_point=`
    — narrows nothing and the changelist still renders. The parameter is claimed
    whatever its value, which keeps it out of Django's `DisallowedModelAdminLookup` (a
    redirect, not a page), the rule `WhoseTurnFilter` and `ContactChannelFilter` follow.
    """

    title = 'contact point'
    parameter_name = 'own_contact_point'

    def lookups(self, request, model_admin):
        return (('missing', 'own network has none'),)

    def queryset(self, request, queryset):
        if self.value() != 'missing':
            return queryset
        return queryset.filter(
            ~Exists(
                ContactPoints.objects.filter(
                    person=OuterRef('pk'), channel=OuterRef('network')
                )
            )
        )


def _normalised_name(expression):
    """`lower(regexp_replace(btrim(name), '\\s+', ' ', 'g'))`: `soc same-person`'s grouping key.

    Written as the console writes it (case folded, the ends trimmed, every run of
    whitespace collapsed to one space) so the admin and the console agree on which
    names are equal. Nothing fuzzier: no initials, no diacritics, no company.
    """
    trimmed = Func(expression, function='btrim', output_field=TextField())
    collapsed = Func(
        trimmed, Value(r'\s+'), Value(' '), Value('g'),
        function='regexp_replace', output_field=TextField(),
    )
    return Func(collapsed, function='lower', output_field=TextField())


class SameNameFilter(admin.SimpleListFilter):
    """People another person row shares a name with: the twin of `soc same-person`.

    The People changelist's answer to `soc same-person` (`bin/soc.mjs`), which groups
    `people` by the normalised name (`_normalised_name`) and lists the groups of two or
    more rows. A match is a CANDIDATE only: names collide between different humans, so
    nothing is merged here and the filter writes nothing; merging stays
    `soc merge-person`.

    Two choices:

      * `other_network` ("on another network"): another person has the same normalised
        name AND a different `people.network`, the console's default (one human filed from
        two channels);
      * `any` ("on any network"): another person has the same normalised name, whatever
        its network, as `soc same-person --include-same-network` (one human filed twice
        on one channel).

    Both are an EXISTS over `People` that excludes the row itself, so a person matched by
    two or three namesakes is still one row and there is no DISTINCT. Every member of a
    group is listed, not one per group; sort by `name` to see the groups together.

    Any other value — a stale bookmark, `?same_name=`, `?same_name=nonsense` — narrows
    nothing and the changelist still renders. The parameter is claimed whatever its
    value, which keeps it out of Django's `DisallowedModelAdminLookup` (a redirect, not
    a page), the rule `NoContactPointFilter` and `ContactChannelFilter` follow.
    """

    title = 'same name'
    parameter_name = 'same_name'

    def lookups(self, request, model_admin):
        return (
            ('other_network', 'on another network'),
            ('any', 'on any network'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value not in ('other_network', 'any'):
            return queryset
        namesakes = People.objects.annotate(
            normalised_name=_normalised_name(F('name'))
        ).filter(
            ~Q(pk=OuterRef('pk')),
            normalised_name=_normalised_name(OuterRef('name')),
        )
        if value == 'other_network':
            namesakes = namesakes.filter(~Q(network=OuterRef('network')))
        return queryset.filter(Exists(namesakes))


class DueBackFilter(admin.SimpleListFilter):
    """Deferred leads by when they are due back: the Leads pane's answer to `soc due-back`.

    Buckets, all against the DATABASE's current day (the `due_back_in` annotation
    `LeadsAdmin.get_queryset` computes):

      * `due`   — `deferred_until <= today`: due today or overdue, `soc due-back`'s default
        window;
      * `soon`  — 1 to 30 days ahead;
      * `later` — more than 30 days ahead;
      * `nodate` — stage `deferred` with no date, the population `soc due-back` does not list.

    Only a deferred lead with a date can match the first three (the CHECK keeps the date off
    every other stage). An unknown value narrows nothing; the parameter is claimed whatever
    its value, like `FollowUpDueFilter`, so a stale bookmark renders the list, not a redirect.
    """

    title = 'due back'
    parameter_name = 'due_back'

    def lookups(self, request, model_admin):
        return (
            ('due', 'due today or overdue'),
            ('soon', 'due in the next 30 days'),
            ('later', 'later'),
            ('nodate', 'deferred, no date'),
        )

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'due':
            return queryset.filter(due_back_in__lte=timedelta(0))
        if value == 'soon':
            return queryset.filter(
                due_back_in__gt=timedelta(0), due_back_in__lte=timedelta(days=30)
            )
        if value == 'later':
            return queryset.filter(due_back_in__gt=timedelta(days=30))
        if value == 'nodate':
            return queryset.filter(stage='deferred', deferred_until__isnull=True)
        return queryset


class CampaignFilter(admin.SimpleListFilter):
    """People a campaign has addressed — contacted in it, as a filter.

    `?campaign=<id>` keeps the people `_contacted_in` selects: addressed by a
    SENT draft of that campaign OR by an outbound message that names it (an
    imported past contact has the message and no draft), exactly the set
    `CampaignsAdmin.people_contacted` counts, so the number on the Campaigns
    pane and the rows this opens agree. A draft that has only been written or
    approved addresses nobody yet, so a person with only a `waiting` draft in
    the campaign is not in it, and nor is one whose only message naming the
    campaign is an inbound one. Combined with `turn=me` it is the campaign's
    reply worklist: who in this campaign is waiting on us.

    This is the CONTACTED set, attributed by PERSON: a person contacted in two
    campaigns appears under both. (`people_replied` narrows further by the
    campaign a reply names, `_replied_in`; this filter does not look at replies.)

    An unknown value — a stale bookmark, `?campaign=notanumber`, an id out of
    the key's range — narrows nothing and the changelist still renders with
    every row. The parameter is claimed whatever its value, which keeps it out
    of Django's `DisallowedModelAdminLookup` (a redirect, not a page), the same
    rule as `WhoseTurnFilter`. Only plain ASCII digits that fit a `bigint` are
    taken as an id, so a value Postgres would refuse never reaches it.
    """

    title = 'campaign'
    parameter_name = 'campaign'

    def lookups(self, request, model_admin):
        return [
            (str(pk), name)
            for pk, name in Campaigns.objects.order_by('name', 'id').values_list('id', 'name')
        ]

    def queryset(self, request, queryset):
        value = self.value()
        if value is None or not re.fullmatch(r'[0-9]{1,18}', value):
            return queryset
        return queryset.filter(_contacted_in(int(value), OuterRef('pk')))


# The seven `people` columns `soc person` writes: the six research columns (`People`'s comment
# names them) and `addon`, who filed the person (`soc person --addon`). The admin shows them and
# never writes them: `PeopleAdmin.get_readonly_fields` lays them out beside `history`, and
# `PeopleAdmin.save_model` keeps them out of the change form's UPDATE, so a stale form save cannot
# overwrite what `soc person` wrote after the page was opened.
PERSON_RESEARCH_FIELDS = (
    'location',
    'timezone',
    'role',
    'company',
    'job_hunting',
    'researched_at',
    'addon',
)


class ResearchedFilter(admin.SimpleListFilter):
    """People we have researched, or never have: `researched_at IS [NOT] NULL`.

    `researched_at` NULL is the column's one "never researched" state (`soc people
    --unresearched` selects the same rows), so this is the operator's worklist of who
    still needs looking at. An unknown value narrows nothing and the changelist still
    renders, the rule `WhoseTurnFilter` documents.
    """

    title = 'researched'
    parameter_name = 'researched'

    def lookups(self, request, model_admin):
        return (('yes', 'researched'), ('never', 'never researched'))

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'yes':
            return queryset.filter(researched_at__isnull=False)
        if value == 'never':
            return queryset.filter(researched_at__isnull=True)
        return queryset


class JobHuntingFilter(admin.SimpleListFilter):
    """Three states, because the column has three: hunting, looked and not hunting, never looked.

    `job_hunting` NULL means nobody has looked, which is a different fact from False
    ("looked, not job hunting"). The stock boolean filter would offer them too, but the
    choices here say what each one means; an unknown value narrows nothing.
    """

    title = 'job hunting'
    parameter_name = 'hunting'

    def lookups(self, request, model_admin):
        return (('yes', 'job hunting'), ('no', 'not job hunting'), ('unknown', 'not looked'))

    def queryset(self, request, queryset):
        value = self.value()
        if value == 'yes':
            return queryset.filter(job_hunting=True)
        if value == 'no':
            return queryset.filter(job_hunting=False)
        if value == 'unknown':
            return queryset.filter(job_hunting__isnull=True)
        return queryset


@admin.register(People)
class PeopleAdmin(EmptyTextIsNullAdmin, FrozenPrimaryKeyAdmin):
    """People: edited here, researched and attributed by `soc person`.

    The last changelist column is the add-on that filed the person (`addon_name`, no join,
    the empty marker when none was named) and `addon` is a filter beside it. The column is
    in `PERSON_RESEARCH_FIELDS`, so the change page shows it read-only and the form's UPDATE
    never writes it: a `soc person --addon` that lands while a form is open survives the save.

    The `reached on` column answers "where can we reach them" read-only: the person's
    `network` UNION the channels of their contact points (`reached_on`), one correlated
    subquery in `get_queryset` and no query per row; `network` stays the plain "filed on"
    column beside it.

    The search box also finds a person by the address or label of any of their contact
    points (`get_search_results`), so an email held only as a contact point is not a dead end.

    A person added on the add form is filed with their network contact point, like `soc person`
    and `bin/import.mjs` do (`save_model`); the change form files none.
    """

    list_display = (
        'id',
        'name',
        'profile_link',
        'network',
        'reached_on',
        'headline_preview',
        'segment',
        'status',
        'turn',
        'last_sent',
        'interaction_count',
        'first_seen',
        'researched_at',
        'job_hunting_state',
        'created_at',
        'addon_name',
    )
    # 'whose turn' first: "who is waiting on me" is the question the outreach
    # ledger exists to answer, and one click on it is worth more than the three
    # descriptive filters beside it. `WhoseTurnFilter` carries the states;
    # `CampaignFilter` narrows to the people contacted in one campaign, and the two
    # together are a campaign's reply worklist.
    list_filter = (
        WhoseTurnFilter,
        FollowUpDueFilter,
        CampaignFilter,
        'network',
        ContactChannelFilter,
        NoContactPointFilter,
        SameNameFilter,
        'status',
        'segment',
        ResearchedFilter,
        JobHuntingFilter,
        'addon',
    )
    # `profile` is here as well as in the listing: an operator who has the
    # LinkedIn URL and wants the person behind it had no way to search for it.
    # `location`, `company` and `role` are the research columns an operator searches by
    # ("who do we know at Acme"); `timezone` is an IANA name, not a thing one looks up by.
    search_fields = ('id', 'name', 'headline', 'relevance', 'profile', 'location', 'company', 'role')
    ordering = ('-created_at',)

    def get_search_results(self, request, queryset, search_term):
        """Django's search, plus a person's contact points' `address` and `label`.

        Whitespace-split terms are still ANDed and each term still matches ANY of
        `search_fields` — and now also a contact point of the person whose address or label
        contains it (case-insensitive, `%` and `_` literal). Each term is answered by
        Django's own `get_search_results` (so `search_fields` stays the single definition of
        the existing half, quoting rules included) ORed with an EXISTS over `contact_points`.

        EXISTS, not a join on `contactpoints__address`: a person with two matching contact
        points is one row, and the changelist needs no DISTINCT. Any contact-point status
        counts (`bounced` and `opted_out` too), as in `ContactChannelFilter`: this finds a
        person, it does not say whether to write to them. `may_have_duplicates` is whatever
        Django says about `search_fields`, which is False: the contact-point half adds none.
        """
        if not search_term or not search_term.strip():
            return super().get_search_results(request, queryset, search_term)
        may_have_duplicates = False
        for bit in smart_split(search_term):
            if bit.startswith(('"', "'")) and bit[0] == bit[-1]:
                bit = unescape_string_literal(bit)
            # Re-quote so Django treats the bit as one term, whatever whitespace it holds.
            quoted = '"' + bit.replace('\\', '\\\\').replace('"', '\\"') + '"'
            by_field, duplicates = super().get_search_results(
                request, self.model._default_manager.all(), quoted
            )
            may_have_duplicates |= duplicates
            queryset = queryset.filter(
                Q(pk__in=by_field.values('pk'))
                | Exists(
                    ContactPoints.objects.filter(person=OuterRef('pk')).filter(
                        Q(address__icontains=bit) | Q(label__icontains=bit)
                    )
                )
            )
        return queryset, may_have_duplicates

    def formfield_for_dbfield(self, db_field, request, **kwargs):
        if db_field.name == 'attributes':
            kwargs.setdefault('form_class', AttributesField)
        return super().formfield_for_dbfield(db_field, request, **kwargs)

    def get_readonly_fields(self, request, obj=None):
        """The frozen primary key plus, on the change form, the history row.

        `FrozenPrimaryKeyAdmin.get_readonly_fields` is what takes the key out
        of the change form, so this extends its answer rather than replacing
        it. `history` is appended only when there is a row to describe: it
        reads three querysets filtered on `obj`, and the add form has no person
        yet — without the guard Django renders the field anyway, with an
        unsaved instance whose `pk` is None, and the add form grows a History
        row of three empty tables over the key the operator is still typing. The
        add form's `readonly_fields` is pinned empty by
        `tests/test_admin_primary_key_frozen.py`, which is the regression that
        guard exists to prevent.
        """
        readonly = super().get_readonly_fields(request, obj)
        if obj is None:
            return readonly
        return readonly + PERSON_RESEARCH_FIELDS + ('history',)

    def save_model(self, request, obj, form, change):
        """On change, UPDATE only the columns the form can set, never the research columns.

        `Model.save()` UPDATEs every concrete column from the instance the form loaded
        when the page was opened. `editable=False` keeps the six research columns out of
        the form but not out of that UPDATE, so a `soc person --location ...` that landed
        between opening the page and pressing Save would be overwritten with the stale
        values and the research lost. `update_fields` names every concrete column except
        the six and the primary key (which `update_fields` refuses, and which the change
        form freezes anyway), so those are simply not in the statement. The add path is
        unchanged for the UPDATE question: a new row has nothing to lose, and its six columns
        are born NULL.

        A person ADDED here also gets their network contact point, by the rule `soc person` (its
        CTE), `bin/import.mjs` and the `schema.sql` backfill apply: channel is `people.network`,
        address is the trimmed `profile`, else the person's `id`, nothing fetched or normalised;
        `status` stays `active`, `label` and `addon` NULL, `created_at` is the table default. It
        is one `bulk_create(..., ignore_conflicts=True)` (ON CONFLICT DO NOTHING) because the
        unique index on (channel, lower(address)) is an expression index the model does not
        declare: a second person sharing a profile (or differing only in case) saves, keeps only
        `people.network`, and files nothing, the documented collision rule. A network that does
        not match the channel shape is skipped, as the CTE does. Only the add path files one:
        a change-form save never touches `contact_points`, and changing `network` on an existing
        person files nothing here either.

        The list is read off the model, so a column added later is saved by default
        rather than silently dropped; one that must also be kept out joins
        `PERSON_RESEARCH_FIELDS`.
        """
        if not change:
            super().save_model(request, obj, form, change)
            if re.fullmatch(r'[a-z][a-z0-9_-]*', obj.network or ''):
                ContactPoints.objects.bulk_create(
                    [
                        ContactPoints(
                            person=obj,
                            channel=obj.network,
                            address=(obj.profile or '').strip() or obj.id,
                        )
                    ],
                    ignore_conflicts=True,
                )
            return
        obj.save(
            update_fields=[
                field.name
                for field in obj._meta.concrete_fields
                if not field.primary_key and field.name not in PERSON_RESEARCH_FIELDS
            ]
        )

    @admin.display(description='add-on', ordering='addon')
    def addon_name(self, obj):
        # `addons.name` IS the primary key, so the raw column already reads as the name: no join
        # and no fetch per row (`addon` is not in `list_select_related`). None (a person filed
        # without `--addon`, or stored before attribution existed) renders the admin's empty marker.
        return obj.addon_id

    @admin.display(description='history')
    def history(self, obj):
        """What happened with this person, in which campaign.

        The roadmap's headline question ("what happened with this person, in
        which campaign?"), answered on the page an operator opens to ask it.
        Three small tables, all read-only and all capped:

          * **Drafts** addressed to them — campaign (`-` for one written
            before campaigns existed), type, status and the sent-or-created
            stamp, newest first, exactly as `DraftsAdmin` orders them.
          * **Messages** with them — when, direction, campaign (through the
            message's own `campaign` column, the same rule as
            `InteractionsAdmin.campaign_name`)
            and a one-line preview of the text, newest first.
          * **Contact points** — the channels they can be reached on:
            channel, address, status (`active`, `bounced`, `opted out`) and
            a one-line preview of the status reason (the empty marker when
            none was recorded), in the order they were filed. It follows
            Messages, so the two tables that answer "what happened" stay
            where they were. Reads only: `soc contact` owns every write to
            `contact_points`.

        `interactions.person` carries no foreign key in `schema.sql` (plain
        `text`), so the second table is a filter on the column rather than a
        relation, and there is no inline to declare — this is why the whole
        history is one readonly method rather than three `inlines`.

        Cost is bounded and independent of how much happened: one count and one
        page per table (`HISTORY_LIMIT` rows each), on top of the three queries
        a change page costs anyway — the session, the user and the person's own
        row — which is 9 at three rows and at sixty, measured in
        `tests/test_admin_person_history.py`. The count is what lets a cut
        table say *how many* more there are rather than "some more".
        """
        drafts = (
            Drafts.objects.filter(target_person=obj)
            .select_related('campaign')
            .order_by('-created_at')
        )
        draft_total = drafts.count()
        draft_rows = [
            (
                _campaign_name(draft) or self.get_empty_value_display(),
                draft.get_kind_display(),
                draft.get_status_display(),
                display_for_value(
                    draft.sent_at or draft.created_at, self.get_empty_value_display()
                ),
            )
            for draft in drafts[:HISTORY_LIMIT]
        ]

        messages = (
            Interactions.objects.filter(person=obj.pk)
            .select_related('campaign')
            .order_by('-ts')
        )
        message_total = messages.count()
        message_rows = [
            (
                _preview(message.ts) or self.get_empty_value_display(),
                message.get_direction_display(),
                _campaign_name(message) or self.get_empty_value_display(),
                _preview(message.text) or self.get_empty_value_display(),
            )
            for message in messages[:HISTORY_LIMIT]
        ]

        contact_points = ContactPoints.objects.filter(person=obj).order_by('id')
        contact_point_total = contact_points.count()
        contact_point_rows = [
            (
                point.channel,
                point.address,
                point.get_status_display(),
                _preview(point.status_reason) or self.get_empty_value_display(),
            )
            for point in contact_points[:HISTORY_LIMIT]
        ]

        return format_html(
            '<div class="scout-history">{}{}{}</div>',
            _history_table(
                'Drafts',
                ('campaign', 'type', 'status', 'sent or created'),
                draft_rows,
                max(draft_total - len(draft_rows), 0),
            ),
            _history_table(
                'Messages',
                ('when', 'direction', 'campaign', 'text'),
                message_rows,
                max(message_total - len(message_rows), 0),
            ),
            _history_table(
                'Contact points',
                ('channel', 'address', 'status', 'note'),
                contact_point_rows,
                max(contact_point_total - len(contact_point_rows), 0),
            ),
        )

    def get_queryset(self, request):
        """Annotate what the changelist reads per person: the message count,
        whose turn it is, and whether an open draft is addressed to them.

        `interactions.person` carries no foreign key in `schema.sql` (plain
        `text`), so there is no reverse relation to aggregate and none to join:
        the count is the correlated subquery `web/server.mjs` writes by hand,
        and the latest direction is a second one over the same rows. `Coalesce`
        keeps a person nobody has written to at 0 rather than NULL — while the
        direction stays NULL for them, because "no messages yet" is a state the
        column names and not a value to invent.

        `has_open_draft` is an `Exists` over `drafts.target_person`, which IS a
        real foreign key. Its status set is `queue.OPEN_STATUSES`, the queue's
        own definition of "open", imported rather than re-spelled so the two
        surfaces cannot drift; `WhoseTurnFilter`'s docstring carries why `draft`
        is excluded, and the same reason applies to the cell that reads it.

        All three ride the main query, so none of them costs a statement per
        row — measured at five people and at sixty in
        `tests/test_admin_whose_turn.py`.
        """
        counted = (
            Interactions.objects.filter(person=OuterRef('pk'))
            .values('person')
            .annotate(n=Count('*'))
            .values('n')
        )
        return (
            super()
            .get_queryset(request)
            .annotate(
                interaction_total=Coalesce(
                    Subquery(counted, output_field=IntegerField()),
                    0,
                    output_field=IntegerField(),
                ),
                # `-ts` is the order every surface that reads this person's
                # messages already uses, and `-id` only breaks a tie between
                # two rows that carry the same free-text stamp. The limit on
                # reading it as a clock is `WhoseTurnFilter`'s docstring.
                last_direction=_last_direction(),
                has_open_draft=_has_open_draft(),
                last_sent_at=_last_sent_at(),
                contact_channels=_contact_channels(),
            )
        )

    @admin.display(description='reached on')
    def reached_on(self, obj):
        """Every channel this person is reached on: `people.network` UNION their contact points'.

        Distinct, sorted, comma-joined, names as stored; never empty, because the network
        the person is filed on is always a member. Any contact-point status counts
        (`bounced` and `opted_out` too), matching `ContactChannelFilter`. The contact-point
        half is the `contact_channels` annotation (`_contact_channels`), so the column costs
        no query per row. Not sortable: it is a union of two sources, not a column. Shares
        `_reached_on` with `LeadsAdmin.reached_on`, so the People and Leads columns cannot drift.
        """
        return _reached_on(obj.network, getattr(obj, 'contact_channels', None))

    @admin.display(description='profile', ordering='profile')
    def profile_link(self, obj):
        """'People' anchors the person's name to `p.profile`; this is that link.

        A column of its own rather than the name turned into an anchor: the
        name stays a plain sortable cell, and the value is rendered once.
        `profile` is this row's own column, so the link costs no query.
        """
        return _link(obj.profile, 'profile')

    @admin.display(description='headline', ordering='headline')
    def headline_preview(self, obj):
        return _preview(obj.headline)

    @admin.display(description='job hunting', ordering='job_hunting')
    def job_hunting_state(self, obj):
        """Three states, none of them borrowed from another: yes, no, and not looked.

        `job_hunting` NULL is "nobody has looked" and False is "looked, not job
        hunting", so a cell that collapsed NULL into No would read an unresearched
        person as not hunting. NULL gets the admin's empty marker, the way every other
        unset column reads.
        """
        if obj.job_hunting is None:
            return self.get_empty_value_display()
        return 'yes' if obj.job_hunting else 'no'

    @admin.display(description='messages', ordering='interaction_total')
    def interaction_count(self, obj):
        return obj.interaction_total

    @admin.display(description='turn', ordering='last_direction')
    def turn(self, obj):
        """Whose move it is with this person, read off the row's two annotations.

        Four states, and the admin's empty marker is none of them: "no messages
        yet" is a measured state of a person nobody has written to, not a
        missing value, so it gets its own words rather than `-`.

          * **needs a reply** — their message is the latest and no open draft
            of ours is addressed to them: nothing is in the pipeline, and this
            is the operator's worklist.
          * **reply being written** — their message is the latest and an open
            draft exists: the work is on its way and sits in `/queue/`.
          * **waiting on them** — our message is the latest.
          * **no messages yet** — no message in either direction.

        "Open" is `queue.OPEN_STATUSES` and "latest" is the `-ts` display order;
        both, and the reason each is what it is, are `WhoseTurnFilter`'s
        docstring — the filter selects on the same two annotations, so a
        choice and the cell it selects read one definition.

        `interactions.direction` is CHECK-constrained to `out`/`in`, so the
        final branch is the `out` one. `ordering` is the `last_direction`
        annotation: sorting groups the two reply states together (both are
        `in`), then our own messages, then the people with none.
        """
        if obj.last_direction is None:
            return 'no messages yet'
        if obj.last_direction == 'in':
            return 'reply being written' if obj.has_open_draft else 'needs a reply'
        return 'waiting on them'

    @admin.display(description='last sent', ordering='last_sent_at')
    def last_sent(self, obj):
        """When we last SENT this person a draft, or the empty marker if never.

        Read off the row's `last_sent_at` annotation (`_last_sent_at`), the
        clock `FollowUpDueFilter` ages by. A person with no sent draft has an
        unknown age, so the cell is the admin's empty marker, never 0 or today.
        """
        return obj.last_sent_at


SEND_DAYS = ('mon', 'tue', 'wed', 'thu', 'fri', 'sat', 'sun')


def _timezone_is_known(name):
    """Whether the DATABASE knows `name` as a time zone (`pg_timezone_names`).

    The same check `soc campaign --send-tz` makes, for the same reason: the
    hand-out reads the zone with `at time zone`, and a name the database does
    not know would fail that query for the whole queue, not just this
    campaign. A CHECK cannot read a view, so the form is where it is asked.
    """
    with connection.cursor() as cursor:
        cursor.execute('select 1 from pg_timezone_names where name = %s', [name])
        return cursor.fetchone() is not None


def _send_days_text(days):
    """`days` (week order) as a cell: runs of three or more as `mon-fri`, the rest as names.

    `['mon', 'tue', 'wed', 'thu', 'fri']` reads `mon-fri`, `['mon', 'wed', 'fri']`
    reads `mon,wed,fri`, and a set that wraps the weekend reads as its two runs
    (`mon,fri-sun`), which is the stored set exactly.
    """
    runs = []
    for day in days:
        index = SEND_DAYS.index(day) if day in SEND_DAYS else None
        if runs and index is not None and runs[-1][1] == index - 1:
            runs[-1][1] = index
        else:
            runs.append([index if index is not None else day, index])
    parts = []
    for first, last in runs:
        if isinstance(first, str):  # a value outside mon..sun: shown as stored, never dropped
            parts.append(first)
        elif last - first >= 2:
            parts.append(f'{SEND_DAYS[first]}-{SEND_DAYS[last]}')
        else:
            parts.extend(SEND_DAYS[first : last + 1])
    return ','.join(parts)


class CampaignAdminForm(forms.ModelForm):
    """The campaign's change form: the send window's cross-field rules.

    `soc campaign` refuses a malformed window before it writes anything
    (`sendHoursFlag`, `sendDaysFlag` and the zone checks in `bin/soc.mjs`);
    this form refuses the same things as FORM errors, so a bad window never
    reaches the database's CHECKs as an `IntegrityError` page and never
    reaches the hand-out as a query that fails:

      * `send_tz` must be a zone the database knows (`_timezone_is_known`);
      * the hours are a pair — both or neither — and `from < until` (the
        window does not wrap midnight). The 0..23 / 1..24 ranges are the
        model's validators;
      * hours or days without a zone are refused, judged on what the row would
        hold AFTER this save, which is what the form submits in full.

    ⚠️ `send_days` is a checkbox set, and an EMPTY selection stores NULL, never
    an empty array: the hand-out tests `= any(send_days)`, which is false for
    `'{}'`, so an empty array would make the campaign never send, while NULL
    is every day. A change form submits every field, so without this an
    unedited save of any campaign with no window would rewrite its NULL as
    `'{}'`. `EmptyTextIsNullAdmin` covers the blank `send_tz` but not an array.
    The days are stored in week order, so the same set always reads the same.
    """

    send_days = forms.MultipleChoiceField(
        choices=[(day, day) for day in SEND_DAYS],
        widget=forms.CheckboxSelectMultiple,
        required=False,
        label='Send days',
        help_text='Days of the week, in the send time zone. None ticked is every day.',
    )

    class Meta:
        model = Campaigns
        fields = '__all__'

    def clean_send_days(self):
        picked = self.cleaned_data['send_days']
        days = [day for day in SEND_DAYS if day in picked]
        return days or None

    def clean(self):
        cleaned = super().clean()
        tz = cleaned.get('send_tz')
        start = cleaned.get('send_from_hour')
        end = cleaned.get('send_until_hour')
        days = cleaned.get('send_days')
        if tz and not _timezone_is_known(tz):
            self.add_error(
                'send_tz',
                'Not a time zone the database knows: use an IANA name such as Europe/Berlin.',
            )
        # Hours are a pair. A field that already failed its own check is absent
        # from `cleaned`, and then there is nothing more to say about the pair.
        if 'send_from_hour' in cleaned and 'send_until_hour' in cleaned:
            if (start is None) != (end is None):
                self.add_error(
                    'send_until_hour' if end is None else 'send_from_hour',
                    'Give both hours or neither: the window is from one hour until another.',
                )
            elif start is not None and 0 <= start <= 23 and 1 <= end <= 24 and start >= end:
                self.add_error(
                    'send_until_hour',
                    'The end hour must be after the start hour: a window does not wrap past midnight.',
                )
        if not tz and 'send_tz' in cleaned and (start is not None or end is not None or days):
            self.add_error(
                'send_tz',
                'Give a time zone: send hours and days are read in it, and mean nothing without one.',
            )
        return cleaned


@admin.register(Campaigns)
class CampaignsAdmin(EmptyTextIsNullAdmin):
    """Where campaigns are created and their lifecycle is moved.

    Three writers create a campaign: this changelist's add form, `soc
    campaign`'s upsert (which creates a campaign on the first use of a new
    name), and `bin/import.mjs`, reinstating exported rows on restore;
    `soc add --campaign <id>` creates nothing, it names one that exists — so
    this changelist is the whole of the campaign ops surface: the add form is
    one way a campaign comes into existence, `status` is how it is paused or
    closed, and `purpose` is the one or two lines saying what the campaign is
    for. Its two sending limits are set here too — `daily_cap` and
    `min_gap_min`, the campaign's own sending policy, which
    `bin/soc.mjs#commands.approved` enforces where approved work is handed
    out, and so is `ramp_days`, which steps the cap up over a campaign's first
    days. All three limits are columns here too, beside the send figures:
    `soc approved` refuses a campaign at its cap or inside its gap without
    saying so on any other surface, so `daily cap`, `ramp (days)`, `cap now`
    (the cap in force today, ramp applied, before the sends are subtracted),
    `minimum gap` and the rolling 24h send count are what make that refusal
    readable — a ramped campaign reading cap 30 with 6 sent is held by its
    `cap now` of 6.

    The campaign's send window — `send_tz`, `send_from_hour`, `send_until_hour`,
    `send_days`, which `soc approved` reads to decide WHEN it hands the
    campaign's drafts out — is set here too, as an alternative to
    `soc campaign --send-tz/--send-hours/--send-days`, and the one-cell `send
    window` column beside `min_gap_min` reads it back (`Europe/Berlin 09-17
    mon-fri`). `CampaignAdminForm` carries its rules: a zone the database
    knows, the hours as a pair with from before until, hours or days only with
    a zone, and an empty day selection stored as NULL, never `'{}'`.

    It is also where a campaign's *progress* is read. The three draft-first
    surfaces (the queue card, the drafts and interactions changelists) answer
    "which campaign is this draft part of?"; standing on a campaign, the
    reverse question is how much work it holds and how much of that waits on a
    person, and the figures beside `purpose` answer it — see `get_queryset`,
    which pays one query for all of them. `skipped` is how many drafts the
    approver declined; it links to the Drafts list, which shows each reason.

    `FrozenPrimaryKeyAdmin` is deliberately *not* inherited: its discriminator
    is `pk.formfield() is None`, which is true of a `BigAutoField`, so on a
    surrogate key it is a documented no-op (see its docstring). The campaign's
    editable identity is `name`, and correcting it is an ordinary column edit
    precisely because the key is a surrogate — every draft keeps pointing at
    the same row.
    """

    form = CampaignAdminForm
    list_display = (
        'id',
        'name',
        'status',
        'purpose_preview',
        'draft_count',
        'awaiting_decision_count',
        'sent_count',
        'skipped_count',
        'people_contacted',
        'people_replied',
        'people_needing_reply',
        'daily_cap',
        'ramp_days',
        'cap_now',
        'min_gap_min',
        'send_window',
        'sent_24h',
        'last_sent',
        'created_at',
    )
    list_filter = ('status',)
    search_fields = ('name', 'purpose')
    ordering = ('-created_at',)

    def get_queryset(self, request):
        """Annotate the campaign's figures, in one query.

        Standing on a campaign, the questions are how much work it is, how
        much of it needs a person next, how much has gone out, how much of
        that went out in the last day, and when the last of it left, and how
        much was declined. Those six, and the time since the first send that
        `cap now` needs, are aggregates over the ONE reverse relation `drafts` (the query
        name: `Drafts.campaign` declares no `related_name`), so Django reuses
        a single join and a campaign with three drafts reads 3 rather than 9.

        `contacted_total`, `replied_total` and `awaiting_reply_total` are NOT
        aggregates over that join: "contacted" also takes an outbound
        interaction that names the campaign (`_contacted_in`), which a join over
        `drafts` cannot express, so each is a correlated count of `People`
        (`_people_contacted_count`) — still inside the one statement, never a
        query per row. `replied_total` keeps the contacted people with an inbound
        message that `_replied_in` attributes to this campaign (it names it, or
        names none); `awaiting_reply_total` those `_awaiting_reply_people`
        selects (their message is the latest, no open draft of ours).

        Annotated rather than read per row: per-row reads cost a query per
        figure per row, and the count then grows with the page — the
        `scout-78`/`scout-79` defect class, whose fix covered the questions
        and drafts changelists only. Measured on a 61-row page: 5 queries
        before these columns and 5 with all five annotated; read per row the
        first three figures cost 188.

        No `Coalesce`, unlike `PeopleAdmin` above: `Count` of an empty
        relation is already 0, so a campaign nobody has written a draft for
        renders a real `0` rather than the admin's empty marker. (Its
        correlated `Subquery` is forced by `interactions.person` carrying no
        foreign key; this relation is a real one.)

        ⚠️ The 24h window's clock is the DATABASE's, not Django's: `Now()`
        renders as `STATEMENT_TIMESTAMP()` on PostgreSQL, which is what
        `bin/soc.mjs#commands.approved` reads too (`now()` against
        `drafts.sent_at`). Using the Django host clock (`timezone.now()`)
        would drift from the hand-out's decision whenever the two hosts
        disagree, and the text stamps on `ledger`/`interactions` are not
        `drafts.sent_at` at all. The same holds for `since_first_send`
        (`Now()` minus the campaign's first `sent` draft's `sent_at`), the
        ramp day behind `cap now`: it is computed in this statement, on the
        database's clock, and the rule itself is `social.campaign_cap`.
        """
        return (
            super()
            .get_queryset(request)
            .annotate(
                drafts_total=Count('drafts'),
                waiting_total=Count('drafts', filter=Q(drafts__status='waiting')),
                sent_total=Count('drafts', filter=Q(drafts__status='sent')),
                skipped_total=Count('drafts', filter=Q(drafts__status='skipped')),
                sent_24h_total=Count(
                    'drafts',
                    filter=Q(
                        drafts__status='sent',
                        drafts__sent_at__gt=Now() - timedelta(hours=24),
                    ),
                ),
                last_sent_at=Max('drafts__sent_at', filter=Q(drafts__status='sent')),
                since_first_send=ExpressionWrapper(
                    Now() - Min('drafts__sent_at', filter=Q(drafts__status='sent')),
                    output_field=DurationField(),
                ),
                contacted_total=_people_contacted_count(),
                replied_total=_people_contacted_count(
                    _replied_in(OuterRef(OuterRef('pk')), OuterRef('pk'))
                ),
                awaiting_reply_total=_people_contacted_count(Q(pk__in=_awaiting_reply_people())),
            )
        )

    @admin.display(description='purpose', ordering='purpose')
    def purpose_preview(self, obj):
        return _preview(obj.purpose)

    @admin.display(description='drafts', ordering='drafts_total')
    def draft_count(self, obj):
        return obj.drafts_total

    @admin.display(description='awaiting decision', ordering='waiting_total')
    def awaiting_decision_count(self, obj):
        """Drafts waiting on a *person*, which is strictly `status='waiting'`.

        `social/queue.py`'s `OPEN_STATUSES = ('waiting', 'approved')` is the
        pair of open states, but an `approved` draft is waiting on an add-on
        to send it rather than on a decision, so folding the two together
        would misname the column.
        """
        return obj.waiting_total

    @admin.display(description='sent', ordering='sent_total')
    def sent_count(self, obj):
        """Drafts this campaign has sent.

        The draft's own record of having gone out (`bin/soc.mjs`'s `sent`
        command writes it). Draft-based on purpose: an imported past contact
        has no draft, so it counts in `people contacted` (message-based, see
        `_contacted_in`) and not here.
        """
        return obj.sent_total

    @admin.display(description='skipped', ordering='skipped_total')
    def skipped_count(self, obj):
        """Drafts of this campaign the approver declined (`status = 'skipped'`).

        Draft-based and by status, like `sent`: a skipped draft stays counted
        in `drafts` (skipping moves the row, it deletes nothing), and an
        imported contact has no draft, so it never counts here. A positive
        figure links to the Drafts changelist filtered to this campaign and
        `status = skipped`, whose row count is the figure; zero stays a plain
        `0`. The reasons themselves are the Drafts list's `rejection reason`
        column.
        """
        return _figure_link(
            obj.skipped_total,
            'admin:social_drafts_changelist',
            {'campaign__id__exact': obj.pk, 'status__exact': 'skipped'},
        )

    @admin.display(description='people contacted', ordering='contacted_total')
    def people_contacted(self, obj):
        """Distinct people contacted in this campaign (`_contacted_in`).

        A person is contacted when a SENT draft of the campaign is addressed to
        them or an outbound interaction names the campaign (an imported past
        contact). Counted by person, not by message: five sent drafts, or a
        sent draft and the `soc sent` message it wrote, to one person read 1.
        A person contacted in two campaigns counts in both, a draft with no
        `target_person` counts for nobody, and neither does a message whose
        person is not a `people` row. Zero reads `0`, not the empty marker.

        A positive figure links to the People changelist filtered by this
        campaign (`CampaignFilter`), which selects exactly those people.
        """
        return _figure_link(
            obj.contacted_total, 'admin:social_people_changelist', {'campaign': obj.pk}
        )

    @admin.display(description='people replied', ordering='replied_total')
    def people_replied(self, obj):
        """Contacted people (see `people_contacted`) who replied in this campaign.

        ⚠️ Attributed by the reply's own `interactions.campaign_id` (`_replied_in`),
        which `soc inbound` fills from the parent out-row, not by thread: an
        inbound row naming this campaign counts here, and one naming ANOTHER
        campaign does not. A reply naming NO campaign (a legacy row, or
        `soc inbound` without `--reply-to`) counts in every campaign its sender
        was contacted in, so no older figure drops. A reply naming a campaign its
        sender was not contacted in counts nowhere (replied <= contacted). A reply
        that predates our first message still counts, because `interactions.ts`
        is free text and is not compared. An inbound row with no person matches
        nobody. A person with several replies counts once per campaign.

        ⚠️ Not a link, unlike `people_contacted` and `people_needing_reply`: the
        People changelist has no "has any inbound message" filter, so a link
        could only open a list wider than the number shown.
        """
        return obj.replied_total

    @admin.display(description='needs a reply', ordering='awaiting_reply_total')
    def people_needing_reply(self, obj):
        """Contacted people (see `people_contacted`) who are waiting on us.

        The campaign's reply worklist: people contacted in this campaign (a
        sent draft or an outbound message naming it) whose latest message is
        theirs and to whom no open draft of ours is addressed —
        `_awaiting_reply_people`, the one definition behind
        People's `needs a reply` turn state, so this figure is the row count of
        the list it links to (`?campaign=<id>&turn=me`).

        ⚠️ Still attributed by PERSON, unlike `people_replied` (which follows the
        reply's own campaign): `_awaiting_reply_people` looks at the person's
        latest message whichever campaign it names, so a person contacted in two
        campaigns who wrote once needs a reply in both. Making this per
        campaign is a separate decision. "Latest" is the free-text `ts`
        display order documented on `WhoseTurnFilter`, not a clock. Zero reads
        a plain `0`; a positive figure links to the People changelist.
        """
        return _figure_link(
            obj.awaiting_reply_total,
            'admin:social_people_changelist',
            {'campaign': obj.pk, 'turn': 'me'},
        )

    @admin.display(description='cap now')
    def cap_now(self, obj):
        """The cap `soc approved` applies to this campaign now, before `sent, last 24h`.

        `daily_cap` stepped up over the campaign's first `ramp (days)` days
        (`social.campaign_cap.cap_now`, the one statement of the rule, which
        mirrors `bin/soc.mjs#commands.approved`): 30 over 5 days reads 6, 12,
        18, 24, 30, counted in whole 24h steps from the campaign's first
        `sent` draft, and a campaign that never sent is on day 1. No ramp reads
        `daily_cap` itself; no `daily_cap` reads the empty marker (no limit);
        a cap of `0` reads `0`. It is the cap, not the balance: the hand-out
        trims on this minus `sent, last 24h`. Not sortable.

        The elapsed time is the `since_first_send` annotation, taken against the
        DATABASE's clock in `get_queryset`'s one statement (see there).
        """
        return campaign_cap.cap_now(obj.daily_cap, obj.ramp_days, obj.since_first_send)

    @admin.display(description='send window')
    def send_window(self, obj):
        """When this campaign may send: `Europe/Berlin 09-17 mon-fri`.

        Zone, then the local hours `from-until` (until exclusive, so `09-17` is
        open to 16:59), then the days. The empty marker when `send_tz` is NULL:
        no window, no default zone, the campaign sends at any hour. Under a
        zone a NULL half reads `any hour` / `every day`; a stored empty day
        array (which the form never writes) reads `no day`, because that is
        what the hand-out does with it. A state, not a verdict: whether the
        window is open right now is `soc pace --campaign`'s `send_window_open`.
        Not sortable.
        """
        if obj.send_tz is None:
            return None
        if obj.send_from_hour is None or obj.send_until_hour is None:
            hours = 'any hour'
        else:
            hours = f'{obj.send_from_hour:02d}-{obj.send_until_hour:02d}'
        if obj.send_days is None:
            days = 'every day'
        else:
            days = _send_days_text(obj.send_days) or 'no day'
        return f'{obj.send_tz} {hours} {days}'

    @admin.display(description='sent, last 24h', ordering='sent_24h_total')
    def sent_24h(self, obj):
        """Drafts sent in the last 24 hours — the figure a daily cap counts.

        The same window and the same clock as the hand-out's own count
        (`bin/soc.mjs#commands.approved`), so the number the operator reads
        here is the number `soc approved` will compare against `daily_cap`.
        """
        return obj.sent_24h_total

    @admin.display(description='last sent', ordering='last_sent_at')
    def last_sent(self, obj):
        """When this campaign last sent a draft, or the empty marker if never.

        Shown whether the campaign is paused or not: the hand-out's minimum
        gap is measured back from this instant (`min_gap_min`), so it stays
        readable exactly when an operator is wondering why nothing went out.
        """
        return obj.last_sent_at


@admin.register(Templates)
class TemplatesAdmin(admin.ModelAdmin):
    """View-only: a stored template is read here and written by `soc template`.

    A template is the text of an outreach message written once for a campaign,
    with `{{field}}` placeholders. It is STORAGE ONLY (`social.models
    .Templates`): nothing renders a draft from it, nothing fills a
    placeholder. A human approves a template's TEXT on `/queue/templates/`
    (`queue.approve_template`, one guarded UPDATE), not here — so this pane
    has no approve button and, on the `DraftsAdmin` and `AddonsAdmin`
    precedent, no add, change or delete either. `soc template` is the one
    writer of the text (it creates and revises as `draft` or `waiting` and
    puts a revised `approved` template back to `waiting`), and a generic
    change form would write none of those rules. Approving a template creates
    no draft: the queue's approve still moves exactly one `drafts` row.

    The changelist is the operator's scan: which campaign, which template,
    for which network and kind, in which review state and, once it is
    approved, since when. `campaign` renders the related
    row's own label, so it is loaded with the template (`list_select_related`)
    instead of costing one query per row. The body is on the detail page.
    """

    list_display = ('id', 'campaign', 'name', 'network', 'kind', 'status', 'approved_at')
    list_filter = ('status', 'network', 'kind', 'campaign')
    search_fields = ('name', 'body')
    list_select_related = ('campaign',)
    # `created_at` is `editable=False`, so it is in no default fieldset; the
    # detail page is where the stamp is read, as on `AddonsAdmin`.
    readonly_fields = ('created_at',)
    ordering = ('id',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(ContactPoints)
class ContactPointsAdmin(admin.ModelAdmin):
    """View-only: a person's contact points are read here and written by `soc contact`.

    A contact point is a channel and an address that belongs to one person
    (`social.models.ContactPoints`). `soc contact` owns the rules that go with
    writing one — the duplicate-address guard, the status values and the
    reason that goes with a non-active status — and a generic change form
    would write none of them, so this pane has no add, change or delete, on
    the `TemplatesAdmin` precedent. The model's `PROTECT` is what makes
    deleting a person who still has a contact point a refusal that names the
    rows instead of a database error.

    The changelist is the operator's scan: whose address, on which channel,
    and whether it still works. `person` renders the related row's own label,
    so it is loaded with the contact point (`list_select_related`) instead of
    costing one query per row. The full status reason is on the detail page.
    The last column is the add-on that filed the contact point (`addon_name`, no
    join, the empty marker when none was named), and `addon` is a filter.
    """

    list_display = (
        'id', 'person', 'channel', 'address', 'label', 'status', 'status_reason_preview',
        'addon_name',
    )
    list_filter = ('status', 'channel', 'addon')
    search_fields = ('address', 'label', 'person__name')
    list_select_related = ('person',)
    # `created_at` is `editable=False`, so it is in no default fieldset; the
    # detail page is where the stamp is read, as on `TemplatesAdmin`.
    readonly_fields = ('created_at',)
    ordering = ('id',)

    @admin.display(description='status reason', ordering='status_reason')
    def status_reason_preview(self, obj):
        return _preview(obj.status_reason)

    @admin.display(description='add-on', ordering='addon')
    def addon_name(self, obj):
        # `addons.name` IS the primary key, so the raw column reads as the name with no join
        # (`addon` stays out of `list_select_related`). None renders the admin's empty marker.
        return obj.addon_id

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Posts)
class PostsAdmin(admin.ModelAdmin):
    """View-only: a person's stored posts are read here and written by `soc post`.

    A post is a post, comment or repost stored for one person
    (`social.models.Posts`). `soc post` owns the rules that go with writing
    one — the upsert on `url` and the add-on last-writer rule (a re-run naming
    another registered add-on re-attributes, one naming none keeps the stored
    name) — and a generic change form would write neither, so this pane has no
    add, change or delete, on the `ContactPointsAdmin` precedent. The model's
    `PROTECT` is what makes deleting a person who still has a post a refusal
    that names the rows instead of a database error.

    The changelist is the operator's scan. `published` is blank when the date
    was not observed (never "now": `collected` is when WE stored the row, a
    different fact) and `reactions` / `comments` are blank when the count was
    not observed, while a measured zero renders `0`; the admin's own empty
    marker does the blanking because the columns are plain nullable fields.
    `link` is the post's address as a click-through (http/https only, see
    `_link`). `person` renders the related row's own label, so it is loaded
    with the post (`list_select_related`) instead of costing a query per row;
    the add-on column reads `addon_id`, which already is the add-on's name, so
    it needs no join.

    Ordering is `-id` (newest stored first), not `-published_at`: Postgres
    sorts NULLs first on a descending order, so every post whose date was not
    observed would crowd the top of the list. The column header still sorts by
    `published_at` for an operator who asks for it.
    """

    list_display = (
        'id',
        'person',
        'kind',
        'published_at',
        'link',
        'text_preview',
        'reactions',
        'comments',
        'addon_name',
        'collected_at',
    )
    list_filter = ('kind', 'addon')
    search_fields = ('url', 'text', 'person__name')
    list_select_related = ('person',)
    # `collected_at` is `editable=False`, so it is in no default fieldset; it is
    # also a changelist column, and this puts it on the detail page too.
    readonly_fields = ('collected_at',)
    ordering = ('-id',)

    @admin.display(description='link', ordering='url')
    def link(self, obj):
        return _link(obj.url, 'link')

    @admin.display(description='text', ordering='text')
    def text_preview(self, obj):
        return _preview(obj.text)

    @admin.display(description='add-on', ordering='addon')
    def addon_name(self, obj):
        # `addons.name` IS the primary key, so the raw column already reads as
        # the name. None (a post filed without `--addon`, or stored before
        # attribution existed) renders the admin's empty marker.
        return obj.addon_id

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Addons)
class AddonsAdmin(admin.ModelAdmin):
    """View-only: the registry's health and last report, read; its levers written elsewhere.

    An add-on registers itself through `soc addon`
    (`bin/soc.mjs#commands.addon`), the one writer of this table's
    registrations, and the CLI side of its notes. The web's levers on the registry are NOT here but
    on `/queue/addons/` (`social.queue.pause_addon` / `resume_addon` /
    `set_addon_limits` / `set_addon_note`): Pause with a reason and Resume, the same row result
    as `soc addon --enabled false --reason` / `--enabled true`, and a
    Set limits form writing both limits like `--daily-cap` / `--min-gap-min`, and a Save note form rewriting the note like `--note`. Before the
    figures pane that CLI and `soc addons` were also the only way
    to READ it — and `soc addons` prints the eight registry columns with no
    figure, so "is it sending, when did it last report, has it been failing"
    had no answer anywhere. This pane is that answer, standing on the same
    rows `soc approved` enforces against: an operator who sees a paused add-on
    reads the reason and the stamp `soc addon --enabled false --reason`
    recorded, and one about to raise or lift a limit reads the very figure
    the gate compares it with.

    View-only on the `DraftsAdmin` precedent, for a different reason: there
    the queue owns every write, and here the levers are deliberately
    CLI-shaped — `--enabled false` records the reason and the stamp together,
    `--enabled true` clears both, an omitted flag leaves its field alone and
    `none` clears a limit. A generic change form would write those columns
    one at a time and none of those rules. So the listing and the detail page
    stay, for inspection, and nothing writes; `get_actions` empties with the
    delete permission, so the changelist offers no bulk action over the
    registry either.

    Neither mixin applies. `EmptyTextIsNullAdmin` guards what a form cleans
    and this admin builds none. `FrozenPrimaryKeyAdmin` would freeze `name` on
    a change form that cannot be reached — the key is `text`, so on *type* it
    does reach a form, which is why `tests/test_admin_primary_key_frozen.py`
    carries this admin as that census's view-only exception.
    """

    list_display = (
        'name',
        'state',
        'note_preview',
        'daily_cap',
        'min_gap_min',
        'sent_24h',
        'last_sent',
        'failed',
        'last_failed',
        'replies',
        'last_reply',
    )
    # `created_at` is `editable=False`, which takes it out of the default
    # detail-page fieldsets (`models.py` says why), and the changelist above
    # gives the row to the figures instead of to the stamp — so the detail
    # page is the one place on this surface where it is read.
    readonly_fields = ('created_at', 'last_failure')
    # `soc addons` prints the registry ordered by name, and the pane follows:
    # an alphabetical roster is the one an operator scans for a name.
    ordering = ('name',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        """Annotate every figure on the pane, in one query.

        The eight annotations are `social.addon_figures.annotate_figures`'s,
        shared with `/queue/addons/` so the page where an operator edits an
        add-on's limits and this pane read one definition of each figure; its
        docstring carries the reasoning.
        """
        return annotate_figures(super().get_queryset(request))

    @admin.display(description='state', ordering='enabled')
    def state(self, obj):
        """`active` or `paused`: the registry's own two words for its one flag.

        `soc approved` refuses a paused add-on as "paused" and `soc addon
        --enabled false` is what makes it one, so the column says what the CLI
        says rather than a third vocabulary of its own.
        """
        return 'active' if obj.enabled else 'paused'

    @admin.display(description='note', ordering='note')
    def note_preview(self, obj):
        return _preview(obj.note)

    @admin.display(description='sent, last 24h', ordering='sent_24h_total')
    def sent_24h(self, obj):
        """Sends in the last 24 hours — the figure an add-on's daily cap counts.

        The same window and the same clock as the gate's own count
        (`ADDON_PACE_SQL`), so the number the operator reads here is the
        number `soc approved` compares against `daily_cap`.

        ⚠️ Not a link, unlike `failed` and `replies`: this is a 24-hour window
        on `drafts.sent_at`, while `interactions.ts` is text and the
        Interactions changelist has no equivalent window, so a link would open
        a list larger than the number shown.
        """
        return obj.sent_24h_total

    @admin.display(description='last sent', ordering='last_sent_at')
    def last_sent(self, obj):
        """When this add-on last sent a draft, or the empty marker if never.

        The instant its minimum gap is measured back from (`ADDON_PACE_SQL`'s
        `mins_since_last`), so it stays readable exactly when an operator is
        wondering why nothing went out.
        """
        return obj.last_sent_at

    @admin.display(description='failed, last attempt', ordering='failed_total')
    def failed(self, obj):
        """Drafts whose LAST send attempt this add-on reported as failed.

        Not a history count. `soc failed` keeps one record per draft —
        `fail_reason`, `failed_at`, `fail_addon` — and the next attempt
        overwrites it, so this is how many drafts currently carry a failure
        with this add-on's name on it. Nothing clears the record on
        re-approval or on a later send, so a draft that failed and then went
        out is still counted: the column reads "these came back", and
        `last_failed` says when the newest one did.

        A positive count is a link to the drafts changelist filtered by
        `fail_addon` — the very column the count is taken over
        (`Drafts.filter(fail_addon=OuterRef('pk'))`) — so the list it opens has
        exactly as many rows as the figure shows. Zero stays a plain `0`: a link
        to an empty list would promise rows that are not there. The name goes
        through `urlencode`, so one with a space or an `&` survives the query
        string, and the anchor through `format_html`, the module's convention.
        """
        return _figure_link(
            obj.failed_total,
            'admin:social_drafts_changelist',
            {'fail_addon__name__exact': obj.name},
        )

    @admin.display(description='last failed', ordering='last_failed_at')
    def last_failed(self, obj):
        """When the newest of those attempts was reported, or the empty marker."""
        return obj.last_failed_at

    @admin.display(description='replies', ordering='replies_total')
    def replies(self, obj):
        """The in-direction interactions this add-on filed (`soc inbound`).

        A positive count links to the interactions changelist filtered by this
        add-on and `direction=in`, which selects the same rows the count does
        (`Interactions.filter(addon=..., direction='in')`). Zero stays plain.
        """
        return _figure_link(
            obj.replies_total,
            'admin:social_interactions_changelist',
            {'addon__name__exact': obj.name, 'direction__exact': 'in'},
        )

    @admin.display(description='last reply', ordering='last_reply_ts')
    def last_reply(self, obj):
        """The `ts` of the newest reply this add-on filed, AS STORED.

        Text, not an instant: `interactions.ts` is whatever the report passed
        to `--ts`, sometimes with a leading `~`, and it is never cast (the
        reason `ADDON_PACE_SQL` keeps its window off it). It is therefore
        sorted and shown beside the two `timestamptz` columns rather than
        merged with them — "last reply" cannot be compared with "last sent".
        """
        return obj.last_reply_ts

    @admin.display(description='last failure')
    def last_failure(self, obj):
        """The full reason of the newest failure this add-on reported.

        The changelist's `last_failed` is that attempt's stamp; this is its
        reason whole, because `soc failed` stores what the add-on said (a
        rate limit, a login wall) and that sentence is what explains a
        paused add-on. Both come from one ordering (`get_queryset`), so they
        always describe the same attempt.

        Only a saved row can reach this — the admin is view-only, so no add
        form exists — but an unsaved instance is still answered honestly
        rather than trusted not to arrive. A missing reason is answered as
        the admin's own empty marker because a readonly METHOD that returns
        None renders as the word "None", where a readonly *field* does not.
        """
        reason = None if obj is None or obj.pk is None else obj.last_fail_reason
        if reason is None:
            return self.get_empty_value_display()
        return reason


class FailureOnRecordFilter(admin.SimpleListFilter):
    """"Last attempt" on the Drafts changelist: a failure is on record.

    One choice, `a failure on record`, selecting `failed_at IS NOT NULL` — the
    same condition the `last failure` column renders a value for, so the cell
    and the filter selecting it cannot disagree.

    ⚠️ It is a LAST-ATTEMPT record, not a state. `soc failed` stamps
    `fail_reason`/`failed_at`/`fail_addon` and returns the draft to `waiting`;
    nothing clears them on re-approval, so a draft that failed once and then
    went out reads "a failure on record" for good. The label says what is
    stored and never "currently failing".

    An unknown value (`?failure=nonsense`, `?failure=`) narrows nothing and the
    changelist still renders every row: the parameter is claimed whatever its
    value, which keeps it out of Django's redirect for a parameter no filter
    owns, and no choice reads as selected.
    """

    title = 'last attempt'
    parameter_name = 'failure'

    def lookups(self, request, model_admin):
        return (('recorded', 'a failure on record'),)

    def queryset(self, request, queryset):
        if self.value() == 'recorded':
            return queryset.filter(failed_at__isnull=False)
        return queryset


def _rows_on_channel(model, column):
    """A correlated count of `model` rows whose `column` names the outer channel.

    `Channels` carries no Django-side relation to the four `network` fields or
    to `contact_points.channel` (they stay plain text; `schema.sql` holds the
    foreign keys), so `Count('reverse_name')` is unavailable and each count is
    a subquery on the column itself. `Coalesce(..., 0)` is what makes a channel
    with nothing on it read a measured `0` instead of the empty marker, and
    `order_by()` clears any model ordering so the `GROUP BY` is on the column
    alone.
    """
    return Coalesce(
        Subquery(
            model.objects.filter(**{column: OuterRef('name')})
            .order_by()
            .values(column)
            .annotate(n=Count('*'))
            .values('n'),
            output_field=IntegerField(),
        ),
        Value(0),
    )


@admin.register(Channels)
class ChannelsAdmin(admin.ModelAdmin):
    """View-only: which channels exist and what rides on each.

    A channel is a row of the `channels` table, written by `soc channel`, by
    SQL (`insert into channels`) or by the backup restore; nothing sends on
    one. This pane has no add, change or delete, on the `AddonsAdmin`
    precedent, so the changelist offers no bulk action either
    (`get_actions` empties with the delete permission).

    Beside the name, label and created stamp, five columns count what sits on
    the channel: people, contact points (`contact_points.channel`), drafts,
    interactions and templates (the `network` column of each). Each is an
    annotated correlated subquery in `get_queryset` — `Channels` has no
    Django-side relation to count through — so the whole page costs the same
    statements at any number of channels, and a channel with nothing on it
    shows real zeros. Each count column sorts by its own figure.
    """

    list_display = (
        'name',
        'label',
        'created_at',
        'people_count',
        'contact_points_count',
        'drafts_count',
        'interactions_count',
        'templates_count',
    )
    search_fields = ('name', 'label')
    # `created_at` is `editable=False`, which takes it out of the detail page's
    # default fieldsets (`models.py` says why); the changelist carries it as a
    # column and this puts it on the detail page too.
    readonly_fields = ('created_at',)
    ordering = ('name',)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).annotate(
            people_total=_rows_on_channel(People, 'network'),
            contact_points_total=_rows_on_channel(ContactPoints, 'channel'),
            drafts_total=_rows_on_channel(Drafts, 'network'),
            interactions_total=_rows_on_channel(Interactions, 'network'),
            templates_total=_rows_on_channel(Templates, 'network'),
        )

    @admin.display(description='people', ordering='people_total')
    def people_count(self, obj):
        return obj.people_total

    @admin.display(description='contact points', ordering='contact_points_total')
    def contact_points_count(self, obj):
        return obj.contact_points_total

    @admin.display(description='drafts', ordering='drafts_total')
    def drafts_count(self, obj):
        return obj.drafts_total

    @admin.display(description='interactions', ordering='interactions_total')
    def interactions_count(self, obj):
        return obj.interactions_total

    @admin.display(description='templates', ordering='templates_total')
    def templates_count(self, obj):
        return obj.templates_total


@admin.register(Drafts)
class DraftsAdmin(admin.ModelAdmin):
    """View-only: the approval queue owns every write to `drafts`.

    `drafts` is the approval queue, and each of its transitions carries a
    consequence a generic change form cannot express — `sent` is refused
    unless the row is `approved`, approving moves exactly one `waiting` row,
    and editing a body resets the row to `waiting` and clears its approval.
    The queue is the only surface that holds those together: `web/server.mjs`
    and this project's own `/queue/` page (knowledge scout-3 decisions 3
    and 4 — the admin is the ops surface for people, leads, questions and the
    ledger, and the queue gets a custom UI).

    So the listing and detail page stay, for inspection, and nothing writes:
    removing the three write permissions also empties `get_actions`, because
    Django filters `delete_selected` on `has_delete_permission`.
    """

    list_display = (
        'id', 'network', 'kind', 'status', 'campaign', 'target_person', 'created_at', 'sent_at',
        'last_failure', 'rejection_reason',
    )
    # `fail_addon` and the "last attempt" filter last: "which add-on reported
    # this failure" is what makes `AddonsAdmin`'s "N failures" traceable to the
    # drafts behind it, the way `InteractionsAdmin` filters on `addon`.
    list_filter = ('status', 'network', 'kind', 'campaign', 'fail_addon', FailureOnRecordFilter)
    search_fields = ('body', 'target_note', 'target_url', 'skip_reason')
    # `campaign` and `target_person` each render the related row's own label,
    # so load both with the draft: without this each column costs one query
    # per row that names one, and the cost grows with the page (100 rows by
    # default).
    list_select_related = ('campaign', 'target_person')
    ordering = ('-created_at',)

    @admin.display(description='last failure', ordering='failed_at')
    def last_failure(self, obj):
        """The last send attempt that did not go out, and who reported it.

        `AddonsAdmin` says "runner-a: 1 failure"; those reports are rows HERE,
        and a failed draft returns to `waiting` looking exactly like a
        never-attempted one, so this is the only place the figure traces to a
        message. Reads `failed_at` plus `obj.fail_addon_id` — `addons.name` IS
        the key, so the raw column already reads as the name and
        `fail_addon` stays out of `list_select_related` (no join, no fetch per
        row).

          * "2026-12-10 14:02 by runner-a" — a failure attributed to an add-on;
          * "2026-12-10 14:02 (no add-on)" — reported without `--addon`;
          * the admin's empty marker — no failure on record.

        ⚠️ A LAST-ATTEMPT record, never "currently failing": nothing clears it
        on re-approval, so an approved or sent draft can still carry one. The
        attribution is a claim the add-on makes about itself, as on the model.
        """
        if obj.failed_at is None:
            return self.get_empty_value_display()
        when = timezone.localtime(obj.failed_at).strftime('%Y-%m-%d %H:%M')
        if obj.fail_addon_id is None:
            return f'{when} (no add-on)'
        return f'{when} by {obj.fail_addon_id}'

    @admin.display(description='rejection reason', ordering='skip_reason')
    def rejection_reason(self, obj):
        """Why the approver declined this draft, as one truncated line.

        `drafts.skip_reason` is free text the queue writes when a draft is
        skipped (`queue.skip`), NULL when no reason was given or the draft was
        never skipped; NULL renders the admin's empty marker (`_preview`),
        which is "nothing stored". It is also searchable from this changelist.
        """
        return _preview(obj.skip_reason)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(Interactions)
class InteractionsAdmin(EmptyTextIsNullAdmin, FrozenPrimaryKeyAdmin):
    list_display = (
        'id',
        'ts',
        'network',
        'direction',
        'kind',
        'person_name',
        'post_url_link',
        'in_reply_to_name',
        'draft',
        'campaign_name',
        'addon_name',
        'text_preview',
    )
    # `direction` first: 'Replies to us' is `direction = 'in'`, so the pane the
    # Node screen gives its own tab is one click away here.
    #
    # `campaign`, the message's OWN column (not `draft__campaign`: a reply and
    # an imported past contact have no draft, and are exactly the rows that
    # answer "what came back, in which campaign"), mirroring `DraftsAdmin`'s own
    # campaign filter: this changelist is the record of what went out and what
    # came back, so "which campaign was this under" is a question asked of it,
    # and on a changelist that is a filter rather than a column. The filter and
    # the `campaign_name` column read the same column, so they select the rows
    # the column names.
    #
    # `addon` last: "which add-on filed this report" is what makes
    # `AddonsAdmin`'s figures traceable, and it is a question about these rows
    # — the figures count reports, and the reports are here. It is a filter
    # because the column beside it answers one row at a time; `direction`
    # stays first, because one click to the replies is the older question.
    list_filter = ('direction', 'network', 'kind', 'campaign', 'addon')
    search_fields = ('id', 'person', 'text', 'post_url')
    # `draft` renders the related draft's own label, `campaign_name` reads the
    # row's own `campaign`, and `in_reply_to_name` renders the parent row a
    # reply threads to — three foreign keys, each a separate join and none
    # covering another, so load all three with the interaction. Dropping one
    # turns that column's read into a fetch Django resolves per instance,
    # growing a full page of rows by a query per row (`NoQueryPerRowTest`,
    # which measures exactly that; without the `campaign` join it measured a
    # full page at 107 queries instead of 8).
    list_select_related = ('draft', 'campaign', 'in_reply_to')
    ordering = ('-ts',)

    def get_queryset(self, request):
        """Resolve the person's name without a relation to lean on.

        `schema.sql` declares `interactions.person` as plain `text` with no
        `REFERENCES`, and the column is free-form, so `web/server.mjs` reaches
        the name with `left join people p on p.id = i.person`. The ORM
        equivalent is a correlated subquery; it rides the main query, so the
        name costs no query per row.
        """
        return (
            super()
            .get_queryset(request)
            .annotate(
                person_label=Subquery(
                    People.objects.filter(pk=OuterRef('person')).values('name')[:1]
                )
            )
        )

    @admin.display(description='person', ordering='person_label')
    def person_name(self, obj):
        """The `people` row's name, falling back to the stored id.

        An id with no `people` row is real in this data (an interaction can
        name someone nobody has recorded yet), and showing the raw id is what
        the Node pane does with `person_name || person`.
        """
        if obj.person_label is None:
            return obj.person
        return obj.person_label

    @admin.display(description='link', ordering='post_url')
    def post_url_link(self, obj):
        """'Replies to us' renders 'thread' → `i.post_url`; this is that link.

        The pane's whole purpose is answering a reply, and answering it means
        opening the thread it sits in. `post_url` is this row's own column, so
        the link costs no query.
        """
        return _link(obj.post_url, 'link')

    @admin.display(description='in reply to', ordering='in_reply_to__ts')
    def in_reply_to_name(self, obj):
        """Which of our messages this reply answers, read from the thread link.

        `interactions.in_reply_to` is that link, and every writer fills it
        (`soc inbound --reply-to/--draft` resolves a draft to the
        out-interaction's id, the import carries it in a second pass): a reply
        names the message it sits under. The `draft` column beside this one
        names only our own half of the correspondence, and a reply carries no
        draft, so until this column the record could not say which of our
        messages a reply answers — the same question `campaign_name` answers
        on the campaign axis. The cell renders the parent row's own
        `Interactions.__str__` label ("2026-11-20 10:00 linkedin out/comment"),
        ts included, so the parent is locatable in this same list (ordered
        `-ts`) without a row-link.

        Returns None, so the admin renders its own empty marker, for a message
        that threads to nothing — every out row, an unlinked reply, a row
        imported before threading was written. `list_select_related` carries
        the foreign key, so the cell costs no query per row.

        A custom method rather than the bare `in_reply_to` field, which would
        render through the admin's own FK machinery: the cell must be the
        parent's label — the same string the change form's select shows for
        this column — and no second vocabulary gets minted.
        """
        return str(obj.in_reply_to) if obj.in_reply_to_id is not None else None

    @admin.display(description='campaign', ordering='campaign__name')
    def campaign_name(self, obj):
        """Which campaign the message belongs to, read from its own column.

        The `draft` column beside this one renders `Drafts.__str__` ("#9
        linkedin/comment [sent]"), which names the draft and not its campaign,
        so the record could not say which campaign a message belonged to — the
        question the campaign spine exists to answer. It is read from
        `interactions.campaign`, which every writer fills (`soc sent` from the
        draft, `soc inbound` from the out-row a reply answers, the import from
        the row's `campaign`), so a reply and an imported past contact name
        theirs too; the sidebar filter is on the same column, so the cell and
        the filter always agree.

        Returns None, so the admin renders its own empty marker, for a message
        that honestly names no campaign: a reply that links nothing, a row from
        before campaigns existed, an imported history row with no `campaign`.
        `list_select_related` carries the foreign key, so the cell costs no
        query per row.

        It cannot be called `campaign`: that is the model field, which the
        admin would render as the related row's `__str__`.
        """
        return _campaign_name(obj)

    @admin.display(description='add-on', ordering='addon')
    def addon_name(self, obj):
        """Which add-on filed the report, read from the row's own column.

        `AddonsAdmin` says "runner-a: 1 send, 1 reply", and those two reports
        are rows HERE — so until this column and the filter beside it, a figure
        read there could not be traced to the message behind it. The cell and
        the filter answer the same question at two grains, and they must agree:
        the filter is on the column this renders.

        `obj.addon_id`, not `obj.addon`: `addons.name` IS the primary key (an
        add-on identifies itself by the name it passes to `soc approved
        --addon`), so the raw column already reads as the name — no join, and
        no fetch per row. The related object would cost exactly that fetch,
        because `addon` is deliberately NOT in `list_select_related`: the draft,
        the message's campaign and the reply's parent are loaded with the row
        since three columns render them, while this one column reads its value
        off the row it already has.

        None for the rows that honestly name nobody — every report written
        before attribution existed, and every one filed without `--addon` — so
        the admin renders its own empty marker rather than a blank cell.

        A CLAIM the add-on states about itself, exactly as the model says: this
        column shows what was filed, never who authenticated anything.
        """
        return obj.addon_id

    @admin.display(description='text', ordering='text')
    def text_preview(self, obj):
        return _preview(obj.text)


@admin.register(Questions)
class QuestionsAdmin(EmptyTextIsNullAdmin, FrozenPrimaryKeyAdmin):
    list_display = (
        'id',
        'date',
        'network',
        'question_preview',
        'url_link',
        'asker_or_role',
        'to_us',
        'topic',
        'answer_preview',
        'status',
    )
    list_filter = ('to_us', 'network', 'status')
    search_fields = ('id', 'question', 'context', 'yatfa_answer')
    # `asker` renders the related person's own label, so load it with the
    # question: without this the column costs one query per row that names
    # someone, and the cost grows with the page (100 rows by default).
    list_select_related = ('asker',)
    ordering = ('-date',)

    @admin.display(description='question', ordering='question')
    def question_preview(self, obj):
        return _preview(obj.question)

    @admin.display(description='link', ordering='url')
    def url_link(self, obj):
        """'Market questions' anchors the question to `q.url`; this is that link.

        A column of its own rather than the question text turned into an
        anchor, for the same reason `PeopleAdmin.profile_link` is one: the
        question stays a plain sortable preview. `url` is this row's own
        column, so the link costs no query.
        """
        return _link(obj.url, 'link')

    @admin.display(description='asked by', ordering='asker')
    def asker_or_role(self, obj):
        """The `people` row, falling back to the stored role.

        `questions.asker` is nullable and `asker_role` is free text beside it,
        which is why the pane renders `q.asker_name || q.asker_role`: a
        question asked by someone nobody has recorded still says who asked it.
        The bare `asker` column dropped that role and showed the empty marker
        instead — `InteractionsAdmin.person_name` has had the same
        person-else-fallback shape one table over all along, and the
        asymmetry was the defect.

        A set asker renders exactly what the bare column did (the row's own
        label), so only the NULL case changes; `list_select_related` loads the
        person with the question, so neither branch costs a query.
        """
        if obj.asker is not None:
            return obj.asker
        return _preview(obj.asker_role)

    @admin.display(description='our answer', ordering='yatfa_answer')
    def answer_preview(self, obj):
        return _preview(obj.yatfa_answer)


@admin.register(Ledger)
class LedgerAdmin(EmptyTextIsNullAdmin, FrozenPrimaryKeyAdmin):
    # `url_link` *replaces* the plain `url` column rather than sitting beside
    # it: 'Sent' anchors the topic to `l.url`, and `Ledger.url` is a
    # `TextField`, so the column rendered the address as escaped text. The
    # accepted consequence is that the raw URL is no longer copyable out of a
    # changelist cell; it stays searchable below and on the detail page.
    list_display = ('id', 'at', 'network', 'topic', 'url_link', 'outcome')
    list_filter = ('network', 'outcome')
    search_fields = ('topic', 'url', 'outcome')
    ordering = ('-at',)

    @admin.display(description='link', ordering='url')
    def url_link(self, obj):
        """The publication itself: 'Sent' anchors `l.topic` to `l.url`.

        `topic` is its own sortable column here, so the anchor is this cell
        rather than that one. `url` is this row's own column, so the link
        costs no query.
        """
        return _link(obj.url, 'link')


@admin.register(Leads)
class LeadsAdmin(EmptyTextIsNullAdmin, FrozenPrimaryKeyAdmin):
    list_display = (
        'id',
        'person',
        'person_profile_link',
        'reached_on',
        'stage',
        'in_stage',
        'due_back',
        'person_headline',
        'pain_preview',
        'next_step',
        'created_at',
        'updated_at',
    )
    list_filter = ('stage', DueBackFilter, LeadReachedOnFilter)
    search_fields = ('pain', 'next_step', 'source_url')
    # `stage_at` and `deferred_until` are `editable=False` (the `leads_stage_at` trigger owns
    # the first, `lead.mjs stage --until` and that trigger own the second), so they are in no
    # default fieldset; naming them here is what puts the dates on the change page, read-only.
    readonly_fields = ('stage_at', 'deferred_until')
    # The headline comes off the related `people` row, so load it with the
    # lead instead of once per row.
    list_select_related = ('person',)
    # Left as it is on purpose: the Node pane orders by stage priority, and an
    # annotated ordering here would override the operator's own column clicks.
    # Stage is a filter and every column is sortable instead.
    ordering = ('-updated_at',)

    def get_queryset(self, request):
        """Annotate how long each lead has been at its stage, and how far off it is due back.

        `time_in_stage` is `Now() - stage_at` computed in the same statement, the figure
        `soc leads` and the `soc dossier` lead key derive as
        `floor(extract(epoch from now() - stage_at) / 86400)`. It is never `timezone.now()`:
        the stamp is set by the database's `now()`, so the age is read against that clock too.
        An annotation, not a per-row lookup, so the changelist costs no extra query.

        `due_back_in` is `deferred_until - CAST(now() AS date)`, the same arithmetic as
        `soc due-back`'s `days_until_due`, on the database clock and calendar day (the
        connection runs in UTC), NULL when the lead has no date. Positive is in the future.

        `contact_channels` is the person's contact-point channels, comma-joined (`_contact_channels`
        correlated on the lead's `person` column), read by the `reached_on` column in the same statement.
        """
        return (
            super()
            .get_queryset(request)
            .annotate(
                time_in_stage=ExpressionWrapper(
                    Now() - F('stage_at'), output_field=DurationField()
                ),
                due_back_in=ExpressionWrapper(
                    F('deferred_until') - Cast(Now(), DateField()),
                    output_field=DurationField(),
                ),
                contact_channels=_contact_channels('person'),
            )
        )

    @admin.display(description='due back', ordering='deferred_until')
    def due_back(self, obj):
        """'<date>, in N d' / '<date>, N d overdue' / '<date>, today'; empty with no date.

        Whole days between the stored calendar day and the DATABASE's current day (the
        `due_back_in` annotation), never Python's clock.
        """
        if obj.deferred_until is None or obj.due_back_in is None:
            return self.get_empty_value_display()
        days = obj.due_back_in.days
        if days > 0:
            relative = f'in {days} d'
        elif days < 0:
            relative = f'{-days} d overdue'
        else:
            relative = 'today'
        return f'{obj.deferred_until.isoformat()}, {relative}'

    @admin.display(description='in stage', ordering='stage_at')
    def in_stage(self, obj):
        """'<date>, <n> d': since when the lead is at its stage, and whole days since.

        Whole days are the interval's day count (floored, so a lead 23h in stage is `0 d`),
        read off the annotation `get_queryset` computed on the database clock.
        """
        days = obj.time_in_stage.days
        return f'{timezone.localtime(obj.stage_at).date().isoformat()}, {days} d'

    @admin.display(description='profile', ordering='person__profile')
    def person_profile_link(self, obj):
        """'Leads' renders a 'profile' anchor → `l.profile`; this is that link.

        The funnel's own action is "comment on their post, then connect with a
        note", and from this changelist the profile was three pages and a
        copied text field away (lead detail, where the person widget shows a
        name and no URL, then the people changelist, then the person's own
        detail page). The profile comes off the related `people` row, which
        `list_select_related` already loads with the lead, so the link rides
        what is loaded rather than adding a fetch.

        The lead's own `source_url` ('found at') gets no anchor: the pane
        anchors the person's profile and nothing else.
        """
        return _link(obj.person.profile, 'profile')

    @admin.display(description='reached on')
    def reached_on(self, obj):
        """Every channel the lead's person is reached on: their network UNION their contact points'.

        The Node Leads tab's "Reached on" line: distinct, sorted, comma-joined, any contact-point
        status counted. The network comes off the related `people` row (`list_select_related`) and
        the contact-point half is the `contact_channels` annotation, so no query per row. Not
        sortable. Shares `_reached_on` with `PeopleAdmin.reached_on`.
        """
        return _reached_on(obj.person.network, getattr(obj, 'contact_channels', None))

    @admin.display(description='headline', ordering='person__headline')
    def person_headline(self, obj):
        return _preview(obj.person.headline)

    @admin.display(description='pain', ordering='pain')
    def pain_preview(self, obj):
        return _preview(obj.pain)
