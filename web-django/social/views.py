"""The approval queue page and its four write routes.

This is the Django counterpart of `web/index.html` plus the four POST routes of
`web/server.mjs`: `GET /queue/` lists every `waiting` and `approved` draft, and
each write route calls the matching guarded transition in `queue.py` and
redirects back to the page.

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

One deliberate deviation from the parity reference: the card's «target» anchor is
minted only from a `target_url` that `links.web_href` accepts as one, and the
rejected value is shown as text instead. `web/index.html` escapes that column
but does not check its scheme, and three of the eleven drafts in the project's
own backup store prose there; `links.py` carries the rest of the reason.
"""

from django.contrib import messages
from django.contrib.admin.views.decorators import staff_member_required
from django.shortcuts import redirect, render
from django.urls import reverse
from django.views.decorators.http import require_POST

from . import queue
from .links import web_href
from .models import Drafts

# The query string's whole vocabulary. `?needs=me` is the only recognised
# value of `needs`, and anything else — a mistyped `?needs=mine`, an unknown
# parameter — narrows nothing: this page is the project's only write surface,
# so a stale or hand-edited URL must still show the operator their queue.
NEEDS_HUMAN_VALUE = 'me'


def _draft_id(request):
    """The posted draft id as an int, or None when it is missing or not a number."""
    try:
        return int(request.POST.get('id', ''))
    except (TypeError, ValueError):
        return None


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


@staff_member_required
def queue_page(request):
    """The approval queue: every `waiting` and `approved` draft, ordered by id,
    narrowed by `?campaign=<id>` and `?needs=me`.

    Mirrors the `waiting` pane of `web/index.html`, which is fed by the same
    `status in ('waiting','approved') order by d.id` query in `server.mjs`.
    The narrowing has no counterpart there — `web/index.html` renders neither a
    filter nor the campaign — the declared parity deviation this slice's four
    predecessors already recorded.

    ⚠️ The narrowing is applied to the already-materialised list, NOT in SQL.
    The page is unpaginated by design, so every open draft is the operator's
    working set and is loaded either way: filtering in Python costs the same
    three queries in every filter state, where narrowing in SQL would need a
    fourth for the chip row — and the chips are then derived from the very rows
    the cards are built from (see `_open_campaigns`). `tests/test_queue_filter.py`
    pins the count. SQL-side narrowing is the measured alternative at one more
    constant query.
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
    drafts = list(
        Drafts.objects.select_related('campaign')
        .filter(status__in=queue.OPEN_STATUSES)
        .order_by('id')
    )
    open_campaigns = _open_campaigns(drafts)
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
            # would cost the fourth query this page refuses to grow.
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
