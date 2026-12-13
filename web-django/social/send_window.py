"""Is a campaign's send window shut right now — on the DATABASE clock.

`bin/soc.mjs#commands.approved` withholds an approved draft whose campaign has a
send window that is not open (`CAMPAIGN_SEND_WINDOW_SQL`), and
`soc pace --campaign` exposes the same predicate as `send_window_open`. The
approval queue has to say so, so this module is that one rule for the queue
page: the SAME SQL, with the campaign's four columns as its operands, evaluated
inside the page's existing `drafts` statement.

⚠️ The rule is SQL and not Python on purpose. `zoneinfo` on the Django host may
disagree with the database's `pg_timezone_names`, and the host's clock with the
database's `now()`; the hand-out judges the window on the database clock in the
database's zones, so the card must too. `tests/test_queue_send_window.py` reads
`CAMPAIGN_SEND_WINDOW_SQL` out of `bin/soc.mjs` and evaluates it beside this
fragment over the same rows, so a change to either side that the other does not
follow fails there.

The rule (read it in `bin/soc.mjs` for the reasons): a NULL `send_tz` is no
window. Otherwise, in `now() at time zone send_tz`, the local hour is in
[coalesce(send_from_hour, 0), coalesce(send_until_hour, 24)) AND (`send_days` is
NULL OR the local ISO weekday's three-letter name is in `send_days`). An empty
`send_days` array matches no day.
"""

from django.db.models import BooleanField, Func

# `{tz}`, `{from_hour}`, `{until_hour}` and `{days}` are the campaign's columns.
# The text is `bin/soc.mjs#CAMPAIGN_SEND_WINDOW_SQL` with `c.<column>` swapped
# for them, and nothing else.
SEND_WINDOW_OPEN_SQL = (
    "({tz} is null"
    " or ((extract(hour from now() at time zone {tz}) >= coalesce({from_hour}, 0)"
    " and extract(hour from now() at time zone {tz}) < coalesce({until_hour}, 24))"
    " and ({days} is null"
    " or (array['mon','tue','wed','thu','fri','sat','sun'])"
    "[extract(isodow from now() at time zone {tz})::int] = any({days}))))"
)

# CLOSED, as the queue words it: the campaign HAS a window and the hand-out
# would not pass it. A campaign with no `send_tz` — and a draft with no campaign,
# whose left join leaves the column NULL — is never closed. `coalesce(..., false)`
# because the hand-out's WHERE drops a row whose predicate is NULL, so a NULL
# answer is a withheld draft there and must be one here.
SEND_WINDOW_CLOSED_SQL = (
    '({tz} is not null and not coalesce(' + SEND_WINDOW_OPEN_SQL + ', false))'
)


class SendWindowClosed(Func):
    """True when the campaign named by the four operands has a send window that
    is shut at the database's `now()`. Operands, in order: `send_tz`,
    `send_from_hour`, `send_until_hour`, `send_days`."""

    arity = 4
    output_field = BooleanField()

    def as_sql(self, compiler, connection, **extra_context):
        compiled = [compiler.compile(source) for source in self.source_expressions]
        names = ('tz', 'from_hour', 'until_hour', 'days')
        sql = SEND_WINDOW_CLOSED_SQL.format(**{n: c[0] for n, c in zip(names, compiled)})
        # Columns carry no parameters; kept anyway so a future operand cannot
        # silently lose its own.
        return sql, [p for _, params in compiled for p in params]
