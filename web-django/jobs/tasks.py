"""Registered tasks: the smoke-test `scout.ping` and the scheduled inbox pass `scout.mail.inbox`."""

import os

from .app import app

# Five-field cron (an optional sixth column is seconds). One env var moves the schedule; the
# default is every 15 minutes. Read at import, i.e. when the worker starts.
INBOX_CRON = os.environ.get('SCOUT_MAIL_INBOX_CRON', '').strip() or '*/15 * * * *'

# One Scout database reads one mailbox (SCOUT_IMAP_*), so the lock is one fixed key. `lock`: no two
# passes run at the same time, a slow pass delays the next instead of overlapping it.
# `queueing_lock`: at most one pass waits in the queue, so a stopped worker does not come back to
# a backlog of ticks; a periodic tick that finds one waiting is skipped. Both are task defaults,
# which `@app.periodic` applies when it defers a tick.
INBOX_LOCK = 'scout.mail.inbox'


@app.task(name='scout.ping')
def ping():
    """Proves the queue, the worker and the tables work end to end."""
    return 'pong'


@app.periodic(cron=INBOX_CRON)
@app.task(name='scout.mail.inbox', lock=INBOX_LOCK, queueing_lock=INBOX_LOCK)
def inbox_pass(timestamp):
    """Read the mailbox, file replies to sent drafts, hold what cannot be filed (see `mailflow.inbox`)."""
    # Imported here so that importing the task module (the worker's task discovery, the web app)
    # does not import scout_mail or open a database connection.
    from django.db import connection

    from mailflow.inbox import run_inbox_pass

    try:
        connection.ensure_connection()
        result = run_inbox_pass(connection.connection)
    finally:
        # The worker runs this in a thread of its own: leave no connection behind.
        connection.close()
    return result
