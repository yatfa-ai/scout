"""The Procrastinate job tables ride `schema.sql`, and the worker runs against them.

Background jobs (`web-django/jobs`) are Postgres-backed. Their tables are not
created by `manage.py migrate` (`procrastinate.contrib.django` is deliberately
not installed, its migrations would re-run the same non-idempotent DDL) but by
the repo-root `schema.sql`, i.e. `node bin/soc.mjs migrate`, like every other
table. Pinned here:

  1. no database: the text vendored into `schema.sql` is exactly the pinned
     package's own `schema.sql` minus its leading plpgsql-extension block, so a
     version bump cannot slip in without replacing it;
  2. database: `schema.sql` applied twice succeeds and leaves one set of
     `procrastinate_*` tables, and a database built before the job tables
     existed gains them by re-running the file, with its own rows untouched;
  3. database: `scout.ping` deferred, then `manage.py jobs_worker --once`,
     ends with the job row `succeeded`;
  4. no `social` model is added for any of it, and `procrastinate.contrib.django`
     stays out of `INSTALLED_APPS`.

The database examples use a scratch database from `tests/_db.py` and skip
honestly when no Postgres is reachable.
"""

import os
import re
import subprocess
import sys
import unittest

from procrastinate.schema import SchemaManager
from psycopg import sql as pgsql

from . import _db
from ._probe import DUMMY_SECRET, PROJECT_DIR, probe_env, run_probe

SCRATCH_DB = f'scout_django_jobs_test_{os.getpid()}'

OPEN = "DO $procrastinate$\nBEGIN\nIF to_regclass('procrastinate_jobs') IS NULL THEN\n"
CLOSE = 'END IF;\nEND $procrastinate$;\n'


def schema_text():
    return _db.SCHEMA_SQL.read_text(encoding='utf-8')


def vendored_block(text):
    """The text between the two `procrastinate` dollar-quote lines."""
    start = text.index(OPEN) + len(OPEN)
    end = text.index(CLOSE, start)
    return text[start:end]


def package_schema_without_extension_block():
    """The pinned package's schema minus its leading `DO $$ ... $$;` block."""
    full = SchemaManager.get_schema()
    head, separator, rest = full.partition('\n$$;\n')
    assert separator and head.lstrip().startswith('-- Procrastinate Schema'), 'package layout changed'
    return rest


class VendoredSchemaTest(unittest.TestCase):
    def test_vendored_block_equals_the_installed_packages_schema(self):
        self.assertEqual(
            vendored_block(schema_text()),
            package_schema_without_extension_block(),
            'schema.sql no longer matches procrastinate.schema.SchemaManager.get_schema(); '
            'vendor the pinned package\'s text again (and add a migration block for a version bump)',
        )

    def test_the_block_is_wrapped_in_a_guard_that_makes_it_idempotent(self):
        text = schema_text()
        self.assertEqual(text.count(OPEN), 1)
        self.assertEqual(text.count(CLOSE), 1)
        self.assertLess(text.index(OPEN), text.index(CLOSE))

    def test_the_outer_dollar_tag_does_not_occur_inside_the_vendored_text(self):
        self.assertNotIn('$procrastinate$', vendored_block(schema_text()))

    def test_requirements_pin_the_version_the_block_was_vendored_from(self):
        requirements = (PROJECT_DIR / 'requirements.txt').read_text(encoding='utf-8')
        self.assertRegex(requirements, r'(?m)^procrastinate==3\.11\.0$')
        import importlib.metadata

        self.assertEqual(importlib.metadata.version('procrastinate'), '3.11.0')


class SettingsTest(unittest.TestCase):
    def test_contrib_django_is_not_installed_and_jobs_app_is_(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from django.conf import settings\n'
            'print(list(settings.INSTALLED_APPS))',
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("'jobs'", result.stdout)
        self.assertNotIn('procrastinate', result.stdout)

    def test_the_jobs_app_defines_no_models(self):
        result = run_probe(
            'import django; django.setup()\n'
            'from django.apps import apps\n'
            "print(len(list(apps.get_app_config('jobs').get_models())))",
            DATABASE_URL='postgres://probe:probe@127.0.0.1:5432/social',
            SECRET_KEY=DUMMY_SECRET,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), '0')


def job_tables(database):
    return [t for t in database.tables() if t.startswith('procrastinate_')]


def job_functions(database):
    rows = database.sql("select proname from pg_proc where proname like 'procrastinate%%' order by proname")
    return [row['proname'] for row in rows]


class DatabaseTestCase(unittest.TestCase):
    """A fresh scratch database per example."""

    def setUp(self):
        self.database = _db.scratch_database(SCRATCH_DB)
        if self.database is None:
            self.skipTest(_db.NO_DATABASE)
        self.addCleanup(self.database.drop)


class IdempotentSchemaTest(DatabaseTestCase):
    def test_applying_schema_sql_twice_succeeds_and_keeps_one_set_of_tables(self):
        first = (job_tables(self.database), job_functions(self.database))
        with _db.connect(self.database.url) as db:
            db.execute(schema_text())  # the second run
        second = (job_tables(self.database), job_functions(self.database))
        self.assertEqual(first, second)
        self.assertEqual(len(first[0]), 4)
        self.assertIn('procrastinate_jobs', first[0])
        self.assertEqual(first[0], sorted(first[0]))
        self.assertEqual(len(first[1]), len(set(first[1])))

    def test_a_database_built_before_the_job_tables_gains_them_by_rerunning_the_file(self):
        text = schema_text()
        start = text.index(OPEN)
        end = text.index(CLOSE) + len(CLOSE)
        old_schema = text[:start] + text[end:]
        self.assertNotIn('CREATE TYPE procrastinate_job_status', old_schema)
        self.assertNotIn(OPEN, old_schema)
        # Rebuild the scratch database the way it was before this change.
        with _db.connect(self.database.admin_dsn) as admin:
            self.database._drop_with(admin)
            admin.execute(
                pgsql.SQL("create database {} encoding 'UTF8' template template0").format(
                    pgsql.Identifier(self.database.name)
                )
            )
        with _db.connect(self.database.url) as db:
            db.execute(old_schema)
            db.execute("insert into people (id, name, network) values ('keep-me', 'Keep Me', 'x')")
        self.assertEqual(job_tables(self.database), [])
        with _db.connect(self.database.url) as db:
            db.execute(text)
        self.assertEqual(len(job_tables(self.database)), 4)
        rows = self.database.sql("select name from people where id = 'keep-me'")
        self.assertEqual([r['name'] for r in rows], ['Keep Me'])


class WorkerTest(DatabaseTestCase):
    def env(self):
        return probe_env(DATABASE_URL=self.database.url, SECRET_KEY=DUMMY_SECRET)

    def manage(self, *args):
        return subprocess.run(
            [sys.executable, 'manage.py', *args],
            cwd=str(PROJECT_DIR),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def defer(self):
        script = (
            'import django; django.setup()\n'
            'from jobs.app import app\n'
            'import jobs.tasks\n'
            'with app.open():\n'
            "    print(jobs.tasks.ping.defer())\n"
        )
        return subprocess.run(
            [sys.executable, '-c', script],
            cwd=str(PROJECT_DIR),
            env=self.env(),
            capture_output=True,
            text=True,
            timeout=120,
        )

    def test_a_deferred_ping_is_run_to_succeeded_by_jobs_worker_once(self):
        deferred = self.defer()
        self.assertEqual(deferred.returncode, 0, deferred.stderr)
        rows = self.database.sql('select task_name, status::text as status from procrastinate_jobs')
        self.assertEqual([(r['task_name'], r['status']) for r in rows], [('scout.ping', 'todo')])

        worked = self.manage('jobs_worker', '--once')
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)

        # The worker also defers each periodic mail task once when it starts; only the ping is this test's.
        rows = self.database.sql("select task_name, status::text as status from procrastinate_jobs where task_name = 'scout.ping'")
        self.assertEqual([(r['task_name'], r['status']) for r in rows], [('scout.ping', 'succeeded')])

    def test_jobs_worker_once_on_an_empty_queue_exits_zero(self):
        worked = self.manage('jobs_worker', '--once')
        self.assertEqual(worked.returncode, 0, worked.stdout + worked.stderr)
        self.assertEqual(
            self.database.sql("select count(*) as n from procrastinate_jobs where task_name = 'scout.ping'")[0]['n'], 0
        )


if __name__ == '__main__':
    unittest.main()
