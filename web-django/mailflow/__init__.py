"""The scheduled mail passes: read the mailbox with `scout_mail`, file replies, hold the rest (`inbox`); send the
approved email drafts, once each (`send`).

A plain module (no Django models, no migrations): raw SQL on a database connection the caller
hands in, against the tables `schema.sql` owns. `scout_mail` lives in the repo-root `mail/`
directory and is not packaged; `mailflow.pathsetup` puts that directory on `sys.path`, and is the
ONE place that does.

Public entry points: `inbox.run_inbox_pass` (one pass over one mailbox), `inbox.sent_records`
and `inbox.file_replies`; `send.run_mail_send_pass` (one send pass). The Procrastinate tasks that call them are
`jobs.tasks.inbox_pass` and `jobs.tasks.send_pass`.
"""

from . import pathsetup  # noqa: F401  (side effect: scout_mail becomes importable)
