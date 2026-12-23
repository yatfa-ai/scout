"""The scheduled inbox pass: read the mailbox with `scout_mail`, file replies, hold the rest.

A plain module (no Django models, no migrations): raw SQL on a database connection the caller
hands in, against the tables `schema.sql` owns. `scout_mail` lives in the repo-root `mail/`
directory and is not packaged; `mailflow.pathsetup` puts that directory on `sys.path`, and is the
ONE place that does.

Public entry points: `inbox.run_inbox_pass` (one pass over one mailbox), `inbox.sent_records`
and `inbox.file_replies`. The Procrastinate task that calls them is `jobs.tasks.inbox_pass`.
"""

from . import pathsetup  # noqa: F401  (side effect: scout_mail becomes importable)
