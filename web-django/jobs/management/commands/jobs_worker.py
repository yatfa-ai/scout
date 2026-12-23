"""`python manage.py jobs_worker`: run the Procrastinate worker under Django.

Running under Django (settings loaded, apps ready) lets later tasks use the
ORM. Start it after `node bin/soc.mjs migrate`, which creates the job tables.
SIGINT and SIGTERM stop it gracefully: the worker finishes the jobs it holds.
"""

from django.core.management.base import BaseCommand

from jobs.app import app


class Command(BaseCommand):
    help = 'Run the background-job worker (Procrastinate). Ctrl+C or SIGTERM stops it.'

    def add_arguments(self, parser):
        parser.add_argument(
            '--once',
            action='store_true',
            help='exit as soon as the queue is drained instead of waiting for more jobs',
        )
        parser.add_argument(
            '--queue',
            action='append',
            dest='queues',
            help='listen to this queue only (repeatable); default: every queue',
        )

    def handle(self, *args, **options):
        app.run_worker(
            wait=not options['once'],
            queues=options['queues'],
            # The default, spelled out: SIGINT/SIGTERM end the worker cleanly.
            install_signal_handlers=True,
        )
