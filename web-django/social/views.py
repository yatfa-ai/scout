"""The approval queue page and its four write routes.

This is the Django counterpart of `web/index.html` plus the four draft POST
routes of `web/server.mjs` (its POST surface also carries the templates tab's
approve/unapprove pair, mirrored by the templates page in this module):
`GET /queue/` lists every `waiting` and `approved` draft, and each write route
calls the matching guarded transition in `queue.py` and redirects back to the
page.

Two decisions worth knowing, both reversible in one line:

* **Server-rendered forms with a redirect**, not a JSON API consumed by
  JavaScript: `web/index.html` is a JS client against `/api/*`, and the v2
  conventions (knowledge scout-3) rule out JS frameworks. The consequence is
  that «Edit» posts a textarea and re-renders the page instead of editing in
  place.
* **The queue is staff-only.** `web/server.mjs` has no auth at all — its
  loopback binding is its whole boundary — but the other write surface in this
  app (the admin) is already login-gated, and shipping the drafts write path
  less protected than the view-only admin would be odd. Drop
  `@staff_member_required` to get the Node app's zero-friction behaviour.

`require_POST` sits OUTSIDE `staff_member_required` on the write routes, so a
GET is 405 for every caller rather than 405 for staff and a login redirect for
everyone else. The auth gate still refuses the write itself: an anonymous POST
is redirected to the admin login and reaches no transition.

`GET /queue/` reads exactly two query parameters and ignores everything else:
`?campaign=<id>` narrows to one campaign and `?needs=me` to the drafts waiting
on the operator rather than on the agent. The four write routes carry the same
narrowing back, so a decision does not throw the operator out of the slice they
were working — `_queue_filter`, `_queue_query` and `_back_to_queue` below carry
the reasons, including why an unparseable value must not reach the ORM.

A refused transition must be visible: `queue.NO_CHANGE` — `server.mjs`'s own
sentence — goes into `django.contrib.messages`, and `queue.html` renders the
messages block. A silent refusal would leave the operator pressing a button
that does nothing.

The card also says WHO the draft is for and what happened with that person
before: the recipient, linked to their admin change page, and one line about
the earlier messages and the other open drafts to them. That too is
information for the approver and gates nothing — Approve is the same decision
it was — and `queue_page`'s docstring says what it costs.

One deliberate deviation from the parity reference: the card's «target» anchor is
minted only from a `target_url` that `links.web_href` accepts as one, and the
rejected value is shown as text instead. `web/index.html` escapes that column
but does not check its scheme, and three of the eleven drafts in the project's
own backup store prose there; `links.py` carries the rest of the reason.
"""

import re
from collections import Counter

from django.contrib import messages
from django.contrib.admin.utils import quote
from django.contrib.admin.views.decorators import staff_member_required
from django.db.models import Count, F, Max
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_GET, require_POST

from . import mail_queue, queue
from .admin import _contact_channels, _preview, _reached_on
from .campaign_pace import apply_pace_holds, pace_annotations
from .addon_figures import annotate_figures, handout_now, unattributed_figures
from .links import web_href
from .mail_figures import mail_figures
from .models import Addons, Drafts, Interactions, Templates
from .send_window import SendWindowClosed

# The query string's whole vocabulary. `?needs=me` is the only recognised
# value of `needs`, and anything else — a mistyped `?needs=mine`, an unknown
# parameter — narrows nothing: this page is the project's only write surface,
# so a stale or hand-edited URL must still show the operator their queue.
NEEDS_HUMAN_VALUE = 'me'

# What the card calls one group of earlier messages with a person, by
# `interactions.direction`: our own outgoing message was sent, theirs is a
# reply — the words the Node screen's panes already use («Sent» is the send
# log, «Replies to us» is `direction = 'in'`). Singular and plural, because a
# group is counted: «1 reply», «2 replies». «sent» does not inflect.
EARLIER_MESSAGE = {
    'out': ('sent', 'sent'),
    'in': ('reply', 'replies'),
}


def _draft_id(request):
    """The posted draft id as an int, or None when it is missing or not a number."""
    try:
        return int(request.POST.get('id', ''))
    except (TypeError, ValueError):
        return None


# The draft kinds written TO a person; one with no `target_person` gets the card's
# «names no person» notice (web/index.html `unaddressedNotice` lists the same four).
UNADDRESSED_NOTICE_KINDS = ('comment', 'reply', 'connect', 'dm')


def _queue_filter(request):
    """The queue's narrowing, as `(campaign id or None, needs_human)`.

    ⚠️ The value is checked before it is parsed, rather than with a
    `try: int(...)` around the ORM call, because it must never reach a lookup
    unparsed: `Drafts.objects.filter(campaign_id=request.GET['campaign'])`
    with `?campaign=abc` raises `ValueError: Field 'id' expected a number but
    got 'abc'.`, which Django does NOT turn into a 404 — under `DEBUG = False`
    it is an HTTP 500 on the only surface where outgoing text is approved,
    reachable from any stale link. (The value never reaches SQL as text —
    psycopg parameterises — so that is a crash and not an injection.) The same
    defect class as the admin-delete 500 of scout-76/77.

    ⚠️ `isdecimal()` and not `isdigit()`: the guard has to admit exactly what
    `int()` accepts, and those two predicates are different sets. `isdigit()`
    is true for any Unicode digit, superscripts included, while `int()` takes
    decimal digits only — so `?campaign=²` passed an `isdigit()` guard and
    then raised `ValueError: invalid literal for int() with base 10: '²'`,
    i.e. the very 500 this guard exists to close, through a narrower hole
    (measured on this page, and on the write routes, which parse the same
    query AFTER the transition has run). `isdecimal()` rejects it and still
    accepts every decimal form `int()` does, fullwidth `１` and Arabic-Indic
    `١٢` among them.

    An unparseable or empty value therefore IGNORES the filter rather than
    refusing the page: a copied URL can never lock the operator out of the
    approval queue. Answering 404 instead is the stricter reading and is
    Roman's call, not this slice's.
    """
    wanted = request.GET.get('campaign', '')
    return (
        int(wanted) if wanted.isdecimal() else None,
        request.GET.get('needs') == NEEDS_HUMAN_VALUE,
    )


def _queue_query(campaign_id, needs_human):
    """The canonical query string for a narrowing: `''`, `'?campaign=1'`,
    `'?needs=me'` or `'?campaign=1&needs=me'`.

    Minted from the PARSED values, never by echoing `request.GET` back out, so
    an unrecognised parameter cannot survive a decision and an unparseable
    `campaign` cannot reach a link or a `Location` header.
    """
    parts = []
    if campaign_id is not None:
        parts.append(f'campaign={campaign_id}')
    if needs_human:
        parts.append(f'needs={NEEDS_HUMAN_VALUE}')
    return f'?{"&".join(parts)}' if parts else ''


def _queue_url(campaign_id, needs_human):
    """The queue's own path carrying that narrowing.

    An in-app path rather than a bare `?…`: every href on this page must start
    with `/` or a http(s) scheme, which
    `tests/test_queue_target_url_link.py::test_no_href_on_the_page_carries_a_scheme_the_rule_refuses`
    asserts over every link the page renders.
    """
    return f'{reverse("queue")}{_queue_query(campaign_id, needs_human)}'


def _back_to_queue(request, row):
    """Redirect to the queue — the FILTERED one the write came from — telling
    the operator when the write was refused.

    The narrowing is read back off the posted URL's own query string (the form
    actions in `queue.html` carry it), so an operator working one campaign
    stays in it across Approve, Skip, Edit and Return-to-waiting instead of
    being thrown back to the whole mixed queue after every decision. With no
    filter engaged `_queue_query` is empty and this is the bare `/queue/` the
    page has always redirected to.
    """
    if row is None:
        messages.error(request, queue.NO_CHANGE)
    return redirect(_queue_url(*_queue_filter(request)))


def _apply(request, transition, *args):
    draft_id = _draft_id(request)
    # An unusable id can change nothing, so it reads as a refusal rather than
    # as a server error.
    row = None if draft_id is None else transition(draft_id, *args)
    return _back_to_queue(request, row)


def _open_campaigns(drafts):
    """The campaigns that have an open draft, in page order, de-duplicated.

    Derived from the rows the page has already loaded rather than from a
    `Campaigns` query, for two reasons. The chip row and the cards then
    describe the SAME population by construction — a second query would be a
    second source of truth that can disagree under a concurrent change — and a
    campaign whose every draft is `sent` or `skipped` is absent from the row,
    which is what makes it a list of campaigns with open work rather than a
    list of campaigns. `select_related('campaign')` has already loaded each
    related row, so this costs no query.

    Derived BEFORE the narrowing below, so the chips stay put while a filter is
    active and the operator can switch campaigns from inside one.
    """
    found = {}
    for draft in drafts:
        campaign = draft.campaign
        if campaign is not None and campaign.id not in found:
            found[campaign.id] = campaign
    return list(found.values())


def _campaign_chips(open_campaigns, campaign_id, needs_human):
    """The campaign half of the filter row — `All campaigns` plus one chip per
    campaign with open work — each as `{label, href, active}`.

    A radio group: exactly one chip is active, and «All campaigns» is the
    control that releases a campaign, so the active one needs no link of its
    own. Every href keeps `needs` engaged, so switching campaign does not
    silently widen the other half of the filter.

    Built here rather than in the template because every href must come out of
    `_queue_query`'s canonical minting (see `_queue_url`), and a Django
    template cannot call a function with an argument.
    """
    chips = [
        {
            'label': 'All campaigns',
            'href': _queue_url(None, needs_human),
            'active': campaign_id is None,
        }
    ]
    return chips + [
        {
            # The bare `name`, not `Campaigns.__str__`'s `name [status]` that
            # the card renders: the chip is a control rather than a reading
            # surface, and the card still says «paused» in front of the
            # approver. Roman's call, flagged on the ticket.
            'label': campaign.name,
            'href': _queue_url(campaign.id, needs_human),
            'active': campaign.id == campaign_id,
        }
        for campaign in open_campaigns
    ]


def _needs_chip(campaign_id, needs_human):
    """The «Needs you» chip: `{label, href, active}`.

    A toggle rather than a member of the group above, so it composes with a
    campaign — and its href always flips its OWN half, keeping the campaign.
    It stays a link while engaged, because nothing else in the row can release
    it: «All campaigns» drops the campaign, not this.
    """
    return {
        'label': 'Needs you',
        'href': _queue_url(campaign_id, not needs_human),
        'active': needs_human,
    }


def _person_href(person_id):
    """The admin change page of the person `person_id` names, as an in-app path.

    The id goes through `django.contrib.admin.utils.quote` — the admin's own
    escaping of a primary key for a URL segment — because `people.id` is
    free-form text: a `/` in it would otherwise end the path segment early
    and address another route, and a `_` would be read back as the escape
    itself (`od/d_id` becomes `od_2Fd_5Fid`). The admin's lookup `unquote`s
    the segment again, so the link opens the row it names.
    """
    return reverse('admin:social_people_change', args=[quote(person_id)])


def _earlier_segment(direction, campaign_name, count):
    """One group of earlier messages as the card words it: `1 sent (Alpha)`,
    `1 reply`, `2 replies (Beta)`."""
    singular, plural = EARLIER_MESSAGE.get(direction, (direction, direction))
    noun = singular if count == 1 else plural
    return f'{count} {noun}' + (f' ({campaign_name})' if campaign_name else '')


def _open_draft_segments(counts):
    """Open drafts to one person, by campaign name, as the card words them:
    `1 draft in Beta`, `2 drafts in Alpha, 1 draft with no campaign`.

    Ordered by name with the campaign-less group last, so a line reads the
    same on every card that carries it.
    """
    ordered = sorted(counts.items(), key=lambda item: (item[0] is None, item[0]))
    segments = []
    for name, count in ordered:
        if not count:
            continue
        where = f' in {name}' if name else ' with no campaign'
        segments.append(f'{count} draft' + ('' if count == 1 else 's') + where)
    return segments


def _prior_contact(drafts):
    """What the card says about WHO each open draft is for, as
    `{person id: contact}` for every person an open draft names — `{}`, and no
    query, when none does.

    A `contact` is `{recipient, earlier, open_by_campaign}`:

    * `recipient` — `{label, href}`: `name (channels)` and the person's admin
      change page, where `channels` is every channel the person is reached on
      (`people.network` ∪ their contact points', any status — `admin._reached_on`,
      the Node card's rule), read off the `person_contact_channels` annotation
      `queue_page` puts on the drafts statement, so it costs no statement. A
      one-channel person with no contact point reads `name (network)`, as
      `People.__str__` does; `People.__str__` itself is not used here.
    * `earlier` — the messages already exchanged with that person, one string
      per (direction, campaign) group, oldest contact first.
    * `open_by_campaign` — how many open drafts are addressed to that person
      per campaign name (`None` for a campaign-less one), this page's own
      drafts INCLUDED: the card takes the one it is rendered on back out, and
      what is left is its «also open».

    `drafts` is the WHOLE open queue, before any narrowing: «also open» is a
    statement about the person and not about the slice the operator filtered
    to, and reading it off the rows already loaded is why it costs nothing.

    The messages cost ONE statement whatever the page holds.
    `interactions.person` carries no foreign key in `schema.sql` — plain text
    holding the `people.id` — so the page's recipients are matched on the
    column, the same join-less match as `PeopleAdmin.history` and the People
    changelist's message count. Grouped by person, direction and the campaign
    of the message's draft (`interactions.draft` → `drafts.campaign`, the rule
    `admin._campaign_name` states), the statement returns one row per shape
    the card counts, so its size follows the shapes and not the messages.

    ⚠️ `.values('draft__campaign__name')` is what joins `drafts` and
    `campaigns` — two LEFT OUTER JOINs, so a reply (no draft) and a
    pre-campaign message land in a campaign-less group instead of dropping
    out. A `select_related('draft__campaign')` on top of it would change
    nothing: under `.values()` Django selects exactly the named columns, and
    the two querysets compile to the same SQL (measured on this project).

    Ordered by each group's latest stamp, oldest first — the order the contact
    happened in, which is how one line about a person should read («1 sent
    (Alpha), 1 reply»). `interactions.ts` is free text — `soc` writes
    `YYYY-MM-DD HH:MM`, and older rows may carry a leading `~` — so this is a
    display order and not a clock: a text sort under the database's collation,
    where (measured on this project's `C.UTF-8`) an approximate stamp sorts
    after every plain one and so reads as the most recent. The remaining keys
    only make the order deterministic.
    """
    contacts = {}
    for draft in drafts:
        person = draft.target_person
        if person is None:
            continue
        contact = contacts.setdefault(
            person.pk,
            {
                'recipient': {
                    'label': f'{person.name} ({_reached_on(person.network, draft.person_contact_channels)})',
                    'href': _person_href(person.pk),
                },
                'earlier': [],
                'open_by_campaign': Counter(),
            },
        )
        campaign_name = draft.campaign.name if draft.campaign is not None else None
        contact['open_by_campaign'][campaign_name or None] += 1
    if not contacts:
        # Nobody to read about, so nothing is read. Stated here rather than
        # left to Django — which happens to elide an empty `IN ()` too —
        # because whether this page reads the history at all is the page's
        # own rule and not the ORM's.
        return contacts
    earlier = (
        Interactions.objects.filter(person__in=list(contacts))
        .values('person', 'direction', 'draft__campaign__name')
        .annotate(count=Count('id'), last=Max('ts'))
        .order_by('last', 'person', 'direction', 'draft__campaign__name')
    )
    for row in earlier:
        contacts[row['person']]['earlier'].append(
            _earlier_segment(row['direction'], row['draft__campaign__name'], row['count'])
        )
    return contacts


def _contact_for(draft, contacts):
    """`(recipient, earlier, also_open)` for one card — `(None, None, None)`
    for a draft that names no person.

    The last two are the halves of the card's one line about the person, and
    each is a string only when it has something to say BEYOND this draft:

    * `earlier` — the messages already exchanged with them, oldest contact
      first: `1 sent (Alpha), 1 reply`.
    * `also_open` — the OTHER open drafts addressed to them, by campaign:
      `1 draft in Beta, 1 draft with no campaign`. This draft is taken out of
      the open count it was counted into, so a person whose only open draft
      is this one says nothing here.

    A person never contacted whose single open draft is this card therefore
    gets no line at all.
    """
    contact = contacts.get(draft.target_person_id)
    if contact is None:
        return None, None, None
    others = contact['open_by_campaign'].copy()
    campaign_name = draft.campaign.name if draft.campaign is not None else None
    others[campaign_name or None] -= 1
    segments = _open_draft_segments(others)
    return (
        contact['recipient'],
        ', '.join(contact['earlier']) or None,
        ', '.join(segments) or None,
    )


@staff_member_required
def queue_page(request):
    """The approval queue: every `waiting` and `approved` draft, ordered by id,
    narrowed by `?campaign=<id>` and `?needs=me`.

    Mirrors the `waiting` pane of `web/index.html`, which is fed by the same
    `status in ('waiting','approved') order by d.id` query in `server.mjs`.
    The `?needs=me` half has a counterpart there since scout-330: `needsYou()`
    and its «only those waiting on you» checkbox in `waiting()`, mirroring this
    view's own needs_human rule. The `?campaign=<id>` half still has none — the
    campaign chips on the Node pane stay deliberately unmirrored (the owner's
    control-shape decision, recorded on scout-329's out-of-scope) — so that
    half remains the declared parity deviation this slice's four predecessors
    recorded.

    ⚠️ The narrowing is applied to the already-materialised list, NOT in SQL.
    The page is unpaginated by design, so every open draft is the operator's
    working set and is loaded either way: filtering in Python costs the same
    statements in every filter state, where narrowing in SQL would need one
    more for the chip row — and the chips are then derived from the very rows
    the cards are built from (see `_open_campaigns`). `tests/test_queue_filter.py`
    pins the count: 4 while an open draft names a person, 3 while none does.
    SQL-side narrowing is the measured alternative at one more constant query.

    The card also says WHO the draft is for and what happened with that person
    before: the recipient, linked to their admin change page, and one line
    about earlier messages and other open drafts to them. Information for the
    approver and nothing more — Approve behaves exactly as it did without it.
    `_prior_contact` carries the cost and the reasons, and the statement it
    adds is the fourth above, skipped outright when no open draft names a
    person.
    """
    campaign_id, needs_human = _queue_filter(request)
    # `select_related('campaign')` because the card renders the campaign's own
    # label: `Campaigns.__str__` reads a row the draft only points at, so
    # without the join each draft that names a campaign costs one extra query
    # and the cost grows with the page — and this page is unpaginated, so the
    # page *is* every open draft. Measured by `tests/test_queue_campaign.py`
    # on a queue of 54 open drafts naming 53 distinct campaigns: 3 statements
    # with the join, 56 without it. The same reason, for the same column, as
    # `DraftsAdmin.list_select_related` in `social/admin.py`; that example is
    # what keeps it here.
    #
    # `'target_person'` for the same reason about the card's recipient: the
    # label reads the person's own `name` and `network`, so without the join
    # every card that names a person costs one more query. The person's other
    # channels (`person_contact_channels`, a correlated subquery over their
    # contact points) ride the same statement, so the label costs no query either.
    # `tests/test_queue_prior_contact.py` measures the whole card on a queue
    # of 8 open drafts naming 6 people and on one of 60 naming 58: the same
    # statements, the person included in the one that reads the drafts.
    #
    # `send_window_closed` is the third thing the same statement carries: whether
    # the draft's campaign has a send window that is shut right now, computed by
    # the database on its own clock with the hand-out's own rule
    # (`social/send_window.py`). An annotation on the join already made for the
    # campaign, so it is no statement of its own and does not grow with the page.
    drafts = list(
        Drafts.objects.select_related('campaign', 'target_person')
        .annotate(
            send_window_closed=SendWindowClosed(
                F('campaign__send_tz'),
                F('campaign__send_from_hour'),
                F('campaign__send_until_hour'),
                F('campaign__send_days'),
            ),
            person_contact_channels=_contact_channels('target_person'),
            **pace_annotations(),
        )
        .filter(status__in=queue.OPEN_STATUSES)
        .order_by('id')
    )
    # The campaign's PACE, judged on the whole open queue and BEFORE the
    # narrowing below: a draft's rank is among all its campaign's approved
    # drafts, so a `?campaign=` or `?needs=me` view must not miscount it. The
    # figures are annotations on the statement above; see `social/campaign_pace.py`.
    apply_pace_holds(drafts)
    open_campaigns = _open_campaigns(drafts)
    # Before the narrowing, from the whole open queue: «also open» is about the
    # person and not about the filtered slice, and whether to read the
    # messages at all is a property of the queue rather than of the filter.
    contacts = _prior_contact(drafts)
    if campaign_id is not None:
        drafts = [draft for draft in drafts if draft.campaign_id == campaign_id]
    if needs_human:
        # «Needs a human next» is the `waiting` half of the open queue: an
        # `approved` draft is waiting on the agent to send it, not on the
        # operator to decide anything.
        drafts = [draft for draft in drafts if draft.status == 'waiting']
    for draft in drafts:
        # The card's «target» anchor, or None when the stored value must not
        # become one — `links.web_href` carries the reason. Computed here
        # because a Django template cannot call a function with an argument,
        # and set on the already-materialised row, so it costs no query.
        draft.target_href = web_href(draft.target_url)
        # The card's recipient and its one line about them — all None for a
        # draft that names no person. Attached the same way, from rows the
        # page already holds, so they cost no query either.
        draft.recipient, draft.earlier, draft.also_open = _contact_for(draft, contacts)
        # The card's «names no person» notice: a kind that is written TO somebody
        # (`UNADDRESSED_NOTICE_KINDS`) whose `target_person` is NULL. A column of the row
        # already in hand, so it costs no query; `post` and `thread` name nobody by design.
        draft.names_no_person = (
            draft.target_person_id is None and draft.kind in UNADDRESSED_NOTICE_KINDS
        )
    return render(
        request,
        'social/queue.html',
        {
            'drafts': drafts,
            # The counts describe the PAGE, which is what the operator is
            # reading; the header names the active filter beside them so a
            # small number is never mistaken for the whole queue's size.
            'waiting_count': sum(1 for draft in drafts if draft.status == 'waiting'),
            'approved_count': sum(1 for draft in drafts if draft.status == 'approved'),
            'filter_chips': _campaign_chips(open_campaigns, campaign_id, needs_human),
            'needs_chip': _needs_chip(campaign_id, needs_human),
            'campaign_id': campaign_id,
            'needs_human': needs_human,
            # The filtered campaign as a row, so the header can name it. None
            # for a campaign id that exists but has no open draft: naming it
            # would cost a query this page refuses to grow.
            'active_campaign': next(
                (campaign for campaign in open_campaigns if campaign.id == campaign_id),
                None,
            ),
            'filtered': campaign_id is not None or needs_human,
            # Carried by the four form actions, so a decision comes back to
            # the page it was made on; see `_back_to_queue`.
            'queue_query': _queue_query(campaign_id, needs_human),
        },
    )


@require_POST
@staff_member_required
def approve(request):
    return _apply(request, queue.approve)


@require_POST
@staff_member_required
def unapprove(request):
    return _apply(request, queue.unapprove)


@require_POST
@staff_member_required
def edit(request):
    return _apply(request, queue.edit, request.POST.get('body', ''))


@require_POST
@staff_member_required
def skip(request):
    return _apply(request, queue.skip, request.POST.get('reason', ''))


# --- templates --------------------------------------------------------------
#
# A template is the text of a message written once for a campaign. Approving it
# approves THAT TEXT, once: it creates no draft and sends nothing, and
# `soc template` revising an approved template returns it to `waiting`. The
# page is its own route rather than a section of `queue_page`, whose statement
# counts `tests/test_queue_filter.py` and `tests/test_queue_prior_contact.py`
# pin. The write routes mirror the draft ones: `require_POST` outside the auth
# gate, an int id guard, `queue.NO_CHANGE` on a refusal.


@staff_member_required
def templates_page(request):
    """`GET /queue/templates/`: every `waiting` and `approved` template, by id.

    `select_related('campaign')` because each card renders the campaign's own
    label, so without the join the statement count grows with the page
    (`tests/test_queue_templates.py` measures 3 templates against 30). A
    `draft` template is not listed: it is not yet offered for approval.
    """
    templates = list(
        Templates.objects.select_related('campaign')
        .filter(status__in=queue.OPEN_STATUSES)
        .order_by('id')
    )
    return render(
        request,
        'social/queue_templates.html',
        {
            'templates': templates,
            'waiting_count': sum(1 for template in templates if template.status == 'waiting'),
            'approved_count': sum(1 for template in templates if template.status == 'approved'),
        },
    )


def _apply_template(request, transition):
    template_id = _draft_id(request)
    row = None if template_id is None else transition(template_id)
    if row is None:
        messages.error(request, queue.NO_CHANGE)
    return redirect(reverse('queue_templates'))


# --- /queue/addons/ -----------------------------------------------------------
#
# The operator's central stop for a misbehaving add-on, from the web. Its own
# page and template rather than a section of `queue_page`, whose statement
# counts are pinned by tests. The page is a roster of the registry with a
# Pause / Resume lever and a "Set limits" form per row; it registers nothing
# (registering stays with `soc addon`), and a "Save note" form rewrites the one-line `note`.
# `social.queue.pause_addon` / `resume_addon` / `set_addon_limits` / `set_addon_note`
# carry the write rules.


@staff_member_required
def addons_page(request):
    """`GET /queue/addons/`: one card per registry row, ordered by name.

    One statement however many add-ons there are: the registry's own columns
    and the eight figures of `social.addon_figures.annotate_figures` (sent in
    the last 24h, last sent, minutes since, failed drafts with the newest reason, replies) ride
    the same query as correlated subqueries, the very annotation the admin
    changelist uses. The card states them, plus one `handout_now` line: what the gate would answer.
    Two more statements, whatever the registry's size, count the sends and failures reported with
    no `--addon` (`unattributed_figures`); the page states them in one line above the cards.
    """
    addons = list(annotate_figures(Addons.objects.all()).order_by('name'))
    for addon in addons:
        addon.handout = handout_now(addon)
    unattributed = unattributed_figures()
    return render(
        request,
        'social/addons.html',
        {'addons': addons, 'unattributed': unattributed},
    )


# --- /queue/mail/ -------------------------------------------------------------
#
# What the native mail passes (`mailflow`) left behind, and the owner's decisions on it. Its own
# page and template like `/queue/addons/`; the figures come from `social.mail_figures` (plain
# SQL: the tables are not models). The page itself only reads (a POST to it is a 405); the
# decisions are guarded POST doors beside it (`social.mail_queue` carries the write rules):
# confirm or dismiss an unrecorded send, dismiss held mail or file a held reply onto a person, and settle a `sending` / `failed` outbox
# row ("it went out" / "it did not go out"), plus Pause / Resume of the send pass. Each redirects
# back to the page and says why on a refusal.


@require_GET
@staff_member_required
def mail_page(request):
    """`GET /queue/mail/`: passes, outbox, held mail and flagged unrecorded sends, each with its forms.

    A constant number of statements however many rows there are (see
    `social.mail_figures`). Free text from the mailbox (subjects, reasons, errors) is cut to
    one line by the admin's `_preview` and escaped by the template.
    """
    figures = mail_figures()
    for row in figures['outbox']:
        row['error'] = _preview(row['error'])
    for row in figures['held']:
        row['subject'] = _preview(row['subject'])
        row['reason'] = _preview(row['reason'])
        row['from_addr'] = _preview(row['from_addr'])
        row['candidate'] = row['candidates'][0] if len(row['candidates']) == 1 else None
    for row in figures['unrecorded']:
        row['subject'] = _preview(row['subject'])
        row['person_href'] = (
            _person_href(row['candidate_person']) if row['candidate_person'] else None
        )
    for row in figures['passes']:
        row['last_error'] = _preview(row['last_error'])
    if figures['send_pause'] is not None:
        figures['send_pause']['reason'] = _preview(figures['send_pause']['reason'])
    return render(request, 'social/mail.html', figures)


def _mail_decision(request, decide, *args):
    refusal = decide(*args)
    if refusal is not None:
        messages.error(request, refusal)
    return redirect('queue_mail')


def _posted_id(request):
    return request.POST.get('id', '')


@require_POST
@staff_member_required
def confirm_unrecorded_send(request):
    """`POST /queue/mail/unrecorded/confirm/` (`id`, optional `person`, optional `draft`).

    Without a draft: file it as an out-interaction. With one: record it as the send of that approved draft.
    """
    return _mail_decision(
        request,
        mail_queue.confirm_unrecorded,
        _posted_id(request),
        request.POST.get('person', ''),
        request.POST.get('draft', ''),
    )


@require_POST
@staff_member_required
def dismiss_unrecorded_send(request):
    """`POST /queue/mail/unrecorded/dismiss/` (`id`): dismiss a flagged unrecorded send."""
    return _mail_decision(request, mail_queue.dismiss_unrecorded, _posted_id(request))


@require_POST
@staff_member_required
def dismiss_held_mail(request):
    """`POST /queue/mail/held/dismiss/` (`id`): dismiss a held message."""
    return _mail_decision(request, mail_queue.dismiss_held, _posted_id(request))


@require_POST
@staff_member_required
def confirm_held_reply(request):
    """`POST /queue/mail/held/confirm/` (`id`, optional `person`, optional `draft`): file a held reply."""
    return _mail_decision(
        request,
        mail_queue.confirm_held_reply,
        _posted_id(request),
        request.POST.get('person', ''),
        request.POST.get('draft', ''),
    )


@require_POST
@staff_member_required
def confirm_outbox_sent(request):
    """`POST /queue/mail/outbox/sent/` (`draft_id`): the stuck message did go out; record the send."""
    return _mail_decision(request, mail_queue.outbox_confirm_sent, request.POST.get('draft_id', ''))


@require_POST
@staff_member_required
def release_outbox(request):
    """`POST /queue/mail/outbox/release/` (`draft_id`): it did not go out; let the next pass re-send it."""
    return _mail_decision(request, mail_queue.outbox_release, request.POST.get('draft_id', ''))


@require_POST
@staff_member_required
def pause_mail_send(request):
    """`POST /queue/mail/send/pause/` (optional `reason`): stop the send pass until it is resumed."""
    return _mail_decision(request, mail_queue.pause_mail_send, request.POST.get('reason', ''))


@require_POST
@staff_member_required
def resume_mail_send(request):
    """`POST /queue/mail/send/resume/`: let the send pass send again."""
    return _mail_decision(request, mail_queue.resume_mail_send)


def _addon_name(request):
    """The posted add-on name, or '' when none was posted."""
    return request.POST.get('name', '')


def _back_to_addons(request, row):
    if row is None:
        messages.error(request, queue.NO_CHANGE)
    return redirect('queue_addons')


@require_POST
@staff_member_required
def approve_template(request):
    return _apply_template(request, queue.approve_template)


@require_POST
@staff_member_required
def unapprove_template(request):
    return _apply_template(request, queue.unapprove_template)


@require_POST
@staff_member_required
def pause_addon(request):
    row = queue.pause_addon(_addon_name(request), request.POST.get('reason', ''))
    return _back_to_addons(request, row)


@require_POST
@staff_member_required
def resume_addon(request):
    return _back_to_addons(request, queue.resume_addon(_addon_name(request)))


_INT4_MAX = 2147483647
_LIMIT_FIELDS = (('daily_cap', 'daily cap'), ('min_gap_min', 'minimum gap'))


def _parse_limit(raw):
    """One posted limit as the CLI's `limitFlag` reads it.

    Blank or `none` is NULL ("no limit of this kind"); a non-negative whole
    number, `0` included (a measured zero), is that integer. Anything else —
    negative, decimal, text, or past the column's int4 range — raises
    ValueError. The digits are matched as ASCII `[0-9]`, the CLI's `^\\d+$`:
    a regex and not `isdecimal()`, which admits non-ASCII digits.
    """
    text = (raw or '').strip()
    if text == '' or text == 'none':
        return None
    if not re.fullmatch(r'[0-9]+', text):
        raise ValueError(text)
    value = int(text)
    if value > _INT4_MAX:
        raise ValueError(text)
    return value


@require_POST
@staff_member_required
def set_addon_limits(request):
    """`POST /queue/addons/limits/`: write both limits, or write neither.

    Both fields are parsed before anything is written, so one bad value leaves
    BOTH columns as they were and names every field that was wrong.
    """
    parsed = {}
    bad = []
    for field, label in _LIMIT_FIELDS:
        try:
            parsed[field] = _parse_limit(request.POST.get(field))
        except ValueError:
            bad.append(label)
    if bad:
        for label in bad:
            messages.error(
                request,
                f'{label}: expected a non-negative whole number up to {_INT4_MAX}, '
                'or blank / none for no limit — nothing was changed',
            )
        return redirect('queue_addons')
    row = queue.set_addon_limits(_addon_name(request), parsed['daily_cap'], parsed['min_gap_min'])
    return _back_to_addons(request, row)


ADDON_NOTE_MAX = 500


@require_POST
@staff_member_required
def set_addon_note(request):
    """`POST /queue/addons/note/`: rewrite the one-line note, or write nothing.

    The posted text is stripped; blank stores NULL (the way to clear a note,
    which `soc addon --note` cannot do). A value containing CR, LF or NUL, or
    longer than `ADDON_NOTE_MAX` characters, is refused with a message naming
    the field and nothing is written: it is never truncated.
    """
    note = request.POST.get('note', '').strip()
    if any(char in note for char in ('\r', '\n', '\x00')):
        messages.error(
            request, 'note: must be a single line without line breaks or NUL — nothing was changed'
        )
        return redirect('queue_addons')
    if len(note) > ADDON_NOTE_MAX:
        messages.error(
            request,
            f'note: at most {ADDON_NOTE_MAX} characters ({len(note)} given) — nothing was changed',
        )
        return redirect('queue_addons')
    row = queue.set_addon_note(_addon_name(request), note or None)
    return _back_to_addons(request, row)
