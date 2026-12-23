"""The one Procrastinate application: a Postgres-backed job queue.

The queue and (later) the schedule live in the same database as the rest of
Scout, in the `procrastinate_*` tables that `schema.sql` creates. The web app
never needs a worker running: deferring a job is one INSERT.

The connector reads the database the settings already require
(`DATABASES['default']`, built from `DATABASE_URL`), so there is no second
connection setting to keep in step. Nothing opens at import time: the pool is
opened by `App.open`, which `manage.py jobs_worker` does.
"""

import procrastinate
from django.conf import settings


def connection_kwargs():
    """psycopg connection keywords for the default Django database."""
    db = settings.DATABASES['default']
    keywords = {
        'dbname': db.get('NAME'),
        'user': db.get('USER'),
        'password': db.get('PASSWORD'),
        'host': db.get('HOST'),
        'port': db.get('PORT'),
        # schema.sql carries non-ASCII comments; keep the wire UTF-8 like the
        # DB-backed tests do.
        'client_encoding': 'utf8',
    }
    keywords.update(db.get('OPTIONS') or {})
    # Django stores unset parts as '' ; libpq wants them absent (host '' would
    # not mean "default socket" to every psycopg version).
    return {key: value for key, value in keywords.items() if value not in (None, '')}


app = procrastinate.App(
    connector=procrastinate.PsycopgConnector(kwargs=connection_kwargs()),
    # Tasks are discovered from here when a worker starts.
    import_paths=['jobs.tasks'],
)
