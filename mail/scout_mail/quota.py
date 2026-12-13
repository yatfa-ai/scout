"""Count what a send quota has already used, from timestamped `--sent-out` records (pure, stdlib only).

Slice 14 of the email channel. `send --sent-out FILE` records each real send as
`{"thread", "message_id", "to", "sent_at"}`, `sent_at` being UTC as `YYYY-MM-DDTHH:MM:SSZ`. This module
reads such a list and says how many sends fall in a trailing window and how many a quota still allows
(`sent_in_window`, `remaining`), and how long a minimum gap since the newest send still has to run
(`latest_sent_at`, `gap_wait`; slice 15, `send --gap-across-passes`), and how far a new mailbox's quota has
been warmed up (`earliest_sent_at`, `ramp_day`, `ramped_quota`; slice 19, `send --ramp-days`).
It reads no file, no clock (the caller passes `now`) and no database, and it raises on nothing:
an entry that is not an object, or has no `sent_at` of exactly that form, is simply not counted by
`sent_in_window` and is reported by `undated` so the caller can refuse to guess (the CLI does).
"""

import re
from datetime import datetime, timezone

SENT_AT_FORMAT = '%Y-%m-%dT%H:%M:%SZ'
_SENT_AT = re.compile(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z')

DEFAULT_WINDOW_SECONDS = 86400
RAMP_STEP_SECONDS = 86400  # a ramp day is always 24 hours, whatever the quota window is


def format_sent_at(moment):
    """`moment` (a datetime; naive means UTC) as `YYYY-MM-DDTHH:MM:SSZ` in UTC."""
    return _utc(moment).strftime(SENT_AT_FORMAT)


def parse_sent_at(value):
    """The UTC datetime of a `sent_at` string of exactly `YYYY-MM-DDTHH:MM:SSZ`, else None."""
    if not isinstance(value, str) or not _SENT_AT.fullmatch(value):
        return None
    try:
        return datetime.strptime(value, SENT_AT_FORMAT).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _utc(moment):
    if moment.tzinfo is None:
        return moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _sent_at_of(entry):
    return parse_sent_at(entry.get('sent_at')) if isinstance(entry, dict) else None


def undated(entries):
    """How many of `entries` have no parseable `sent_at` (not an object, missing, or another form)."""
    return sum(1 for entry in entries if _sent_at_of(entry) is None)


def sent_in_window(entries, now, window_seconds):
    """How many entries were sent in the `window_seconds` ending at `now`.

    An entry counts when its `sent_at` is later than `now - window_seconds`, so one exactly
    `window_seconds` old no longer counts and one a second younger still does. An entry stamped after
    `now` (a clock that stepped back) counts: the quota errs on the side of sending less. Entries
    without a parseable `sent_at` are not counted here (see `undated`).
    """
    edge = _utc(now).timestamp() - window_seconds
    count = 0
    for entry in entries:
        moment = _sent_at_of(entry)
        if moment is not None and moment.timestamp() > edge:
            count += 1
    return count


def latest_sent_at(entries):
    """The newest parseable `sent_at` among `entries` as a UTC datetime, or None when there is none.

    Entries without a parseable `sent_at` are ignored here (see `undated`).
    """
    moments = [moment for moment in map(_sent_at_of, entries) if moment is not None]
    return max(moments) if moments else None


def gap_wait(entries, now, min_gap_seconds):
    """Seconds still to wait before the next send so that `min_gap_seconds` have passed since the newest send.

    That is `max(0, min_gap_seconds - (now - newest sent_at))`, never more than `min_gap_seconds`: an
    entry stamped after `now` (a clock that stepped back) waits the full gap, not the gap plus the
    skew. No entry with a parseable `sent_at` means nothing to wait for: 0.
    """
    newest = latest_sent_at(entries)
    if newest is None:
        return 0
    elapsed = _utc(now).timestamp() - newest.timestamp()
    return min(min_gap_seconds, max(0, min_gap_seconds - elapsed))


def earliest_sent_at(entries):
    """The oldest parseable `sent_at` among `entries` as a UTC datetime, or None when there is none.

    Entries without a parseable `sent_at` are ignored here (see `undated`).
    """
    moments = [moment for moment in map(_sent_at_of, entries) if moment is not None]
    return min(moments) if moments else None


def ramp_day(now, earliest):
    """The ramp day at `now`: 1 + whole 24-hour steps since `earliest`, never below 1.

    No `earliest` (nothing sent yet), or one stamped after `now` (a clock that stepped back), is day 1.
    """
    if earliest is None:
        return 1
    elapsed = _utc(now).timestamp() - earliest.timestamp()
    return 1 + max(0, int(elapsed // RAMP_STEP_SECONDS))


def ramped_quota(quota, ramp_days, now, earliest):
    """The quota in force while warming up: `ceil(quota * min(day, ramp_days) / ramp_days)`.

    `day` is `ramp_day(now, earliest)`. Integer arithmetic throughout; `quota` is the ceiling and the
    ramp only lowers it, so 0 stays 0 and the result never exceeds `quota`.
    """
    day = min(ramp_day(now, earliest), ramp_days)
    return -(-quota * day // ramp_days)


def remaining(quota, in_window):
    """The sends a `quota` still allows after `in_window` sends: never negative."""
    return max(0, quota - in_window)
