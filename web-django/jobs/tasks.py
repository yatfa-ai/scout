"""Registered tasks: the smoke-test `scout.ping`, the scheduled inbox pass `scout.mail.inbox`, the
Sent-folder pass `scout.mail.sent` and the send pass `scout.mail.send` (off unless
`SCOUT_MAIL_SEND_ENABLED=true`; the owner can pause it from `/queue/mail/`)."""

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

# The send pass: every five minutes by default. One Scout database sends through one relay and one
# mailbox, so its lock is one fixed key too, and for the same two reasons: passes never overlap (two
# of them could otherwise offer the same draft; the `mail_outbox` row would still stop a second
# letter), and a stopped worker does not come back to a backlog of ticks.
SEND_CRON = os.environ.get('SCOUT_MAIL_SEND_CRON', '').strip() or '*/5 * * * *'
SEND_LOCK = 'scout.mail.send'


# The Sent-folder pass: every 15 minutes by default, its own fixed lock and queueing lock for the same
# two reasons as the inbox pass (it reads the one mailbox of this database). It shares neither lock nor
# cursor with the inbox pass: the two never wait for each other.
SENT_CRON = os.environ.get('SCOUT_MAIL_SENT_CRON', '').strip() or '*/15 * * * *'
SENT_LOCK = 'scout.mail.sent'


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


@app.periodic(cron=SEND_CRON)
@app.task(name='scout.mail.send', lock=SEND_LOCK, queueing_lock=SEND_LOCK)
def send_pass(timestamp):
    """Send the approved email drafts the hand-out serves, once each (see `mailflow.send`).

    Off by default (`SCOUT_MAIL_SEND_ENABLED`); returns `{'status': 'paused'}` and sends nothing while
    the owner's Pause switch on `/queue/mail/` is on.
    """
    from django.db import connection

    from mailflow.send import run_mail_send_pass

    try:
        connection.ensure_connection()
        result = run_mail_send_pass(connection.connection)
    finally:
        connection.close()
    return result


@app.periodic(cron=SENT_CRON)
@app.task(name='scout.mail.sent', lock=SENT_LOCK, queueing_lock=SENT_LOCK)
def sent_pass(timestamp):
    """Read the Sent folder, file hand-sent messages, flag unrecorded sends, hold the rest (see `mailflow.sent`)."""
    from django.db import connection

    from mailflow.sent import run_sent_pass_for_base

    try:
        connection.ensure_connection()
        result = run_sent_pass_for_base(connection.connection)
    finally:
        connection.close()
    return result
