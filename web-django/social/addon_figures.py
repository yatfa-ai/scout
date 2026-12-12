"""The add-on figures: one definition, read by the admin pane and by `/queue/addons/`.

`AddonsAdmin.get_queryset` annotated these seven figures first; the page where an
operator edits an add-on's daily cap and minimum gap showed none of them. Both
surfaces now call `annotate_figures`, so the number beside a limit on the card is
the number on the admin changelist and the number `soc pace --addon` and the
daily-cap gate compute.

The annotations are `sent_24h_total`, `last_sent_at`, `mins_since_last`,
`failed_total`, `last_failed_at`, `last_fail_reason`, `replies_total` and
`last_reply_ts`. `handout_now` reads them (and the registry row) and says what
`soc approved --addon` would answer for the add-on right now.

`unattributed_figures` is the page's one line about the reports no card can
hold: the sends and failures filed with no `--addon`.
"""

from collections import namedtuple
from datetime import timedelta

from django.db.models import (
    Count,
    DateTimeField,
    DurationField,
    ExpressionWrapper,
    F,
    IntegerField,
    Max,
    OuterRef,
    Subquery,
    TextField,
)
from django.db.models.functions import Cast, Coalesce, Extract, Floor, Now

from .models import Drafts, Interactions


def annotate_figures(addons):
    """Annotate an `Addons` queryset with the eight figures, in one query.

    `mins_since_last` is the eighth: whole minutes, floored, between the
    database's clock and `last_sent_at` (NULL for an add-on that never sent),
    the very expression `ADDON_PACE_SQL` computes for the gap check. It is
    cut on the DATABASE clock, never Python's, so the card, the gate and
    `soc pace --addon` cannot disagree over a skewed host clock.

    Six of the admin pane's eleven columns stand on a registry row and none
    of them is the row's own: two on what the add-on SENT, two on the attempts it
    reported FAILED, two on the REPLIES it filed. Each is a correlated
    subquery riding the main query — the shape `bin/soc.mjs
    #ADDON_PACE_SQL` itself has (`where i.addon = $1`) — so the page costs
    the same statements at any number of add-ons and no figure is ever
    read per row.

    Why subqueries and not the join aggregates `CampaignsAdmin` uses one
    table over: these figures come from TWO reverse relations,
    `Interactions.addon` and `Drafts.fail_addon`, and two LEFT JOINs in
    one aggregate statement multiply each other's rows (an add-on with
    three sends and two failed drafts joins to six), so a plain `Count`
    over either side reads the product. `distinct=True` would repair the
    number and still pay the product; a subquery per figure never meets
    the other side.

    ⚠️ `sent_24h` and `last_sent` mirror `ADDON_PACE_SQL` EXACTLY, because
    those are the figures `soc approved` compares `daily_cap` and
    `min_gap_min` against, and a pane that disagreed with the gate on some
    row would be worse than no pane:

      * an OUT-direction interaction attributed to the add-on, joined
        through its draft to `drafts.sent_at` — never `interactions.ts` or
        `ledger.at`, the two text stamps a cast reads in the server's
        timezone (the rule `ADDON_PACE_SQL` states and `schema.sql`
        repeats), and never `ledger.addon`, which reaches no draft;
      * no `status = 'sent'` filter. This is where the pane deliberately
        differs from `CampaignsAdmin`: the gate reads the stamp alone, so
        a draft carrying a `sent_at` its status does not vouch for counts
        here exactly as it counts there.

    The window is cut on the DATABASE's clock (`Now()`, which renders as
    `STATEMENT_TIMESTAMP()` on PostgreSQL) for the reason
    `CampaignsAdmin.get_queryset` gives: it is the clock the gate reads.

    `failed` and `last_failed` read the THIRD report, `soc failed`, which
    writes no row of its own: it stamps the draft (`fail_reason`,
    `failed_at`) and names its author in `drafts.fail_addon`. So the count
    is of DRAFTS carrying this add-on's LAST-attempt record — one record
    per draft, overwritten by the next attempt and cleared by nothing, not
    even by a later successful send — and never a history of failures.
    The stamp and the full reason on the detail page (`last_failure`)
    come from one ordering, so they always name the same attempt.

    `replies` and `last_reply` read the IN-direction interactions the
    add-on filed (`soc inbound --addon`). `last_reply` is `interactions.ts`
    AS STORED — text, operator-supplied through `--ts`, sometimes with a
    leading `~` — which is why it is a column of its own beside the two
    timestamptz ones rather than merged with them: a `Max` over text orders
    bytewise, the same order the interactions changelist already sorts by
    (`-ts`), and says nothing about the instant.

    A row attributed to nobody (`addon IS NULL` — the honest reading for
    every report filed before attribution existed or without the flag)
    belongs to no add-on: it enters none of these subqueries, so it
    appears in no figure and the pane's figures fall short of the fleet's
    by exactly the unattributed reports. `unattributed_figures` counts those
    (sends and failures, 24h) and `/queue/addons/` states them in one line
    above the cards.

    `Coalesce` on the three counts: a subquery over no rows answers NULL,
    and "nothing sent in the window" is a measurement — `0` — not a
    missing value. The three `last_*` columns want the opposite: NULL
    means "never", which the admin renders as its empty marker.
    """

    sent = Interactions.objects.filter(addon=OuterRef('pk'), direction='out')
    received = Interactions.objects.filter(addon=OuterRef('pk'), direction='in')
    failed = Drafts.objects.filter(fail_addon=OuterRef('pk'))
    # NULLS LAST is load-bearing: PostgreSQL puts NULLs FIRST in a
    # descending sort, so without it a row whose `fail_addon` is set and
    # whose `failed_at` is not (nothing in this project writes one, a
    # hand edit can) would stand in as the latest attempt with no stamp.
    latest_failure = failed.order_by(F('failed_at').desc(nulls_last=True), '-pk')
    # `.order_by()` on each count and each `Max` clears any default
    # ordering, so the subquery groups by the attribution column alone.
    return (
        addons.annotate(
            sent_24h_total=Coalesce(
                Subquery(
                    sent.filter(draft__sent_at__gt=Now() - timedelta(hours=24))
                    .order_by()
                    .values('addon')
                    .annotate(n=Count('*'))
                    .values('n'),
                    output_field=IntegerField(),
                ),
                0,
                output_field=IntegerField(),
            ),
            last_sent_at=Subquery(
                sent.order_by()
                .values('addon')
                .annotate(latest=Max('draft__sent_at'))
                .values('latest'),
                output_field=DateTimeField(),
            ),
            failed_total=Coalesce(
                Subquery(
                    failed.order_by()
                    .values('fail_addon')
                    .annotate(n=Count('*'))
                    .values('n'),
                    output_field=IntegerField(),
                ),
                0,
                output_field=IntegerField(),
            ),
            last_failed_at=Subquery(
                latest_failure.values('failed_at')[:1],
                output_field=DateTimeField(),
            ),
            # The detail page's full reason (`last_failure`); it rides the
            # same query rather than costing the change page a second one.
            last_fail_reason=Subquery(
                latest_failure.values('fail_reason')[:1],
                output_field=TextField(),
            ),
            replies_total=Coalesce(
                Subquery(
                    received.order_by()
                    .values('addon')
                    .annotate(n=Count('*'))
                    .values('n'),
                    output_field=IntegerField(),
                ),
                0,
                output_field=IntegerField(),
            ),
            last_reply_ts=Subquery(
                received.order_by()
                .values('addon')
                .annotate(latest=Max('ts'))
                .values('latest'),
                output_field=TextField(),
            ),
        )
        .annotate(
            mins_since_last=Cast(
                Floor(
                    Extract(
                        ExpressionWrapper(
                            Now() - F('last_sent_at'), output_field=DurationField()
                        ),
                        'epoch',
                    )
                    / 60
                ),
                IntegerField(),
            ),
        )
    )


Unattributed = namedtuple('Unattributed', 'sent failed')


def unattributed_figures():
    """The sends and failures of the last 24 hours reported with no `--addon`.

    Two integers, `Unattributed(sent, failed)`, cut on the DATABASE clock
    (`Now()`), as the gate reads. `soc sent` / `soc failed` take `--addon`
    optionally, and a report without it writes `interactions.addon` /
    `drafts.fail_addon` NULL, so it counts against no add-on's daily cap or
    minimum gap and enters no card's figure.

      * `sent` counts OUT-direction interactions with `addon IS NULL`, joined
        through their draft to `drafts.sent_at` exactly as `annotate_figures`
        counts an add-on's sends (never `interactions.ts`, a text stamp). An
        out row with no draft (an import) has no `sent_at` and never counts.
      * `failed` counts DRAFTS with `fail_addon IS NULL` and `failed_at` in the
        window: the same "last-attempt record per draft" meaning the card's
        failed figure documents, not a history of failures.

    Replies are deliberately NOT counted: `interactions.ts` is operator-supplied
    text, not an instant the database can window on, and imports write NULL-addon
    in-rows that are not reports of an add-on at all.
    """
    window = Now() - timedelta(hours=24)
    sent = Interactions.objects.filter(
        direction='out', addon__isnull=True, draft__sent_at__gt=window
    ).count()
    failed = Drafts.objects.filter(fail_addon__isnull=True, failed_at__gt=window).count()
    return Unattributed(sent, failed)


Handout = namedtuple('Handout', 'key sentence')


def handout_now(addon):
    """What `soc approved --addon <name>` would answer for `addon` right now.

    Pure: reads the registry row and the figures `annotate_figures` put on it.
    The checks are `commands.approved`'s, in its order, and the first that
    refuses wins:

      1. paused (`enabled` false) -> `paused`, with the stored reason or
         "no reason recorded";
      2. `daily_cap` not NULL and `sent_24h_total >= daily_cap` -> `at_cap`
         (so a cap of 0 refuses before any send);
      3. `min_gap_min` not NULL, `mins_since_last` not NULL and
         `mins_since_last < min_gap_min` -> `in_gap`, with about
         `min_gap_min - mins_since_last` minutes to go (a gap is never
         applied to an add-on that has not sent);
      4. otherwise `open`.

    ⚠️ `open` says the GATE would not refuse the call. It says nothing about
    rows coming: an empty queue and each campaign's own paused / cap / gap
    rules still decide what an unrefused call returns.
    """
    if not addon.enabled:
        reason = addon.disabled_reason or 'no reason recorded'
        return Handout('paused', f'Paused ({reason}): the gate refuses every call.')
    if addon.daily_cap is not None and addon.sent_24h_total >= addon.daily_cap:
        return Handout(
            'at_cap',
            f'At its daily cap: {addon.sent_24h_total} sent in 24h, cap {addon.daily_cap}.',
        )
    if (
        addon.min_gap_min is not None
        and addon.mins_since_last is not None
        and addon.mins_since_last < addon.min_gap_min
    ):
        left = addon.min_gap_min - addon.mins_since_last
        return Handout(
            'in_gap',
            f'Inside its gap: sent {addon.mins_since_last} min ago, '
            f'gap {addon.min_gap_min} min: about {left} more.',
        )
    return Handout('open', 'The gate would not refuse a call.')
