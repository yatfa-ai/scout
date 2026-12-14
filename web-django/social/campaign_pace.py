"""Does the hand-out withhold an approved draft for the campaign's PACE — on the DATABASE clock.

`bin/soc.mjs#commands.approved` withholds an approved draft of an active campaign
with an open send window for two pace reasons, both the trailing `where` of the
hand-out:

* the DAILY CAP BALANCE: `row_number() over (partition by campaign_id order by
  approved_at, id) <= effective_cap - coalesce(sent_24h, 0)`. The rank is among
  the campaign's approved drafts that already passed the status and window
  filters, oldest approval first, so a balance of 2 hands out the two oldest;
* the MINIMUM GAP: `mins_since_last >= min_gap_min`, where `mins_since_last` is
  the whole minutes (floored) since the campaign's last send, NULL (so skipped)
  for a campaign that never sent.

The approval queue has to say so, and this module is that rule for the queue
page. The figures come from three correlated subqueries over `drafts` where
`status = 'sent'`, grouped by campaign (`CAMPAIGN_PACE_SQL`'s own clock:
`drafts.sent_at`), annotated on the statement `queue_page` already runs — so no
statement of its own and none per card. Every ELAPSED figure is the database's
`Now()` minus a stored `sent_at`, never the Django host's clock; Python only
floors an interval it was handed and ranks rows it already holds.

The effective cap is `social.campaign_cap.cap_now` (the ramp), fed the interval
since the campaign's first send. `tests/test_queue_pace.py` uses `soc approved`
as the oracle: it returns exactly the approved drafts whose card carries no held
stamp.

A campaign-less draft, a NULL `daily_cap` and a NULL `min_gap_min` are never
held. `daily_cap = 0` holds everything: a measured zero, not "no limit".
"""

from datetime import timedelta

from django.db.models import Count, DurationField, ExpressionWrapper, IntegerField, Max, Min, OuterRef, Q, Subquery
from django.db.models.functions import Now

from . import campaign_cap

CAP = 'cap'
GAP = 'gap'

MINUTE = timedelta(minutes=1)


def _per_campaign(**aggregate):
    """A correlated subquery: one aggregate over the campaign's `sent` drafts.

    `.order_by()` clears the model's default ordering, which would otherwise put
    a column into the GROUP BY and break the one-row-per-campaign shape.
    """
    from .models import Drafts

    (name, expression), = aggregate.items()
    return (
        Drafts.objects.filter(campaign=OuterRef('campaign'), status='sent')
        .order_by()
        .values('campaign')
        .annotate(**{name: expression})
        .values(name)
    )


def pace_annotations():
    """The three per-campaign figures, as annotations for the drafts statement.

    `pace_sent_24h` (NULL when the campaign has no row: no sends), `pace_since_last`
    and `pace_since_first` (intervals from the database's `Now()`; NULL when the
    campaign never sent).
    """
    return {
        'pace_sent_24h': Subquery(
            _per_campaign(n=Count('pk', filter=Q(sent_at__gt=Now() - timedelta(hours=24)))),
            output_field=IntegerField(),
        ),
        'pace_since_last': Subquery(
            _per_campaign(
                v=ExpressionWrapper(Now() - Max('sent_at'), output_field=DurationField())
            ),
            output_field=DurationField(),
        ),
        'pace_since_first': Subquery(
            _per_campaign(
                v=ExpressionWrapper(Now() - Min('sent_at'), output_field=DurationField())
            ),
            output_field=DurationField(),
        ),
    }


def _rank_key(draft):
    # `order by approved_at, id`: ascending puts NULL last in Postgres.
    return (draft.approved_at is None, draft.approved_at or 0, draft.id)


def apply_pace_holds(drafts):
    """Set `pace_hold` (None, 'cap' or 'gap') and its figures on every draft.

    `drafts` must be the WHOLE open queue, before any narrowing: the rank is
    among all the campaign's approved drafts, so a filtered view would miscount.
    Only approved drafts of an ACTIVE campaign with an OPEN send window are ranked,
    because that is the set the hand-out numbers (its status and window filters
    come first). Sets, for a held draft: `pace_cap` (the effective cap),
    `pace_sent_24h`, `pace_gap_min` and `pace_mins_since_last`.
    """
    ranked = {}
    for draft in drafts:
        draft.pace_hold = None
        campaign = draft.campaign
        if (
            draft.status == 'approved'
            and campaign is not None
            and campaign.status == 'active'
            and not draft.send_window_closed
        ):
            ranked.setdefault(draft.campaign_id, []).append(draft)
    for group in ranked.values():
        group.sort(key=_rank_key)
        for rank, draft in enumerate(group, start=1):
            _judge(draft, rank)


def _judge(draft, rank):
    campaign = draft.campaign
    sent_24h = draft.pace_sent_24h or 0
    since_last = draft.pace_since_last
    mins_since_last = None if since_last is None else since_last // MINUTE
    effective_cap = campaign_cap.cap_now(campaign.daily_cap, campaign.ramp_days, draft.pace_since_first)
    draft.pace_cap = effective_cap
    draft.pace_sent_24h = sent_24h
    draft.pace_gap_min = campaign.min_gap_min
    draft.pace_mins_since_last = mins_since_last
    if effective_cap is not None and rank > effective_cap - sent_24h:
        draft.pace_hold = CAP
    elif (
        campaign.min_gap_min is not None
        and mins_since_last is not None
        and mins_since_last < campaign.min_gap_min
    ):
        draft.pace_hold = GAP
