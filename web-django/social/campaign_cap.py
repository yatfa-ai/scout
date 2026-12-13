"""The cap `soc approved` applies to a campaign right now.

`bin/soc.mjs#commands.approved` hands out a campaign's approved drafts only
while `row_number() <= effective_cap - sent_24h`, where `effective_cap` is the
campaign's `daily_cap` stepped up over its first `ramp_days` days:

    ceil(daily_cap * least(ramp_day, ramp_days) / ramp_days)

and `ramp_day` is the number of whole 24-hour steps (on the DATABASE clock)
since the campaign's first `sent` draft, plus one. A campaign that never sent is
on day 1. 30 over 5 days reads 6, 12, 18, 24, 30.

This module is that rule, once, for the Campaigns pane (`CampaignsAdmin.cap_now`)
and the tests. It is integer arithmetic throughout — no float rounding — and
takes the elapsed time as a value, never a clock: the admin's `get_queryset`
subtracts the database's `now()` from `min(drafts.sent_at)` in its one statement,
because a Django-host clock would drift from the hand-out's decision.
"""

from datetime import timedelta

DAY = timedelta(days=1)


def ramp_day(since_first_send):
    """The 1-based ramp day: whole 24h steps since the first send, plus one.

    `since_first_send` is the elapsed time since the campaign's first `sent`
    draft, or None when it has none (day 1). Never below 1: a first send stamped
    slightly in the future (clock skew) is still day 1.
    """
    if since_first_send is None:
        return 1
    return max(1, since_first_send // DAY + 1)


def cap_now(daily_cap, ramp_days, since_first_send):
    """The cap in force before `sent_24h` is subtracted, or None for no limit.

    - `daily_cap` NULL -> None (no limit, whatever the ramp says);
    - `ramp_days` NULL -> `daily_cap` itself (no ramp);
    - otherwise ceil(daily_cap * least(ramp_day, ramp_days) / ramp_days);
      `daily_cap` 0 stays 0, a measurement and not "no limit".
    """
    if daily_cap is None:
        return None
    if ramp_days is None:
        return daily_cap
    day = min(ramp_day(since_first_send), ramp_days)
    return (daily_cap * day + ramp_days - 1) // ramp_days
