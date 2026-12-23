from django.apps import AppConfig


class JobsConfig(AppConfig):
    name = 'jobs'
    # This app owns no models and no migrations: the job tables belong to the
    # repo-root `schema.sql` (`node bin/soc.mjs migrate`), not to `manage.py migrate`.
    default_auto_field = 'django.db.models.BigAutoField'
