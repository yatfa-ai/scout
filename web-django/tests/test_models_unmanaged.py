"""Invariant (c): every model of the `social` app is unmanaged.

The project adopts an existing database. A managed model would let
`manage.py migrate` issue DDL against `social`, which `schema.sql` and
`soc migrate` own. The table set is pinned alongside it, so a model silently
losing its `db_table` is caught too.
"""

import json
import unittest

from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

READ_MODEL_META = """
import json
import django
django.setup()
from django.apps import apps
print(json.dumps({
    m.__name__: {'managed': m._meta.managed, 'table': m._meta.db_table}
    for m in apps.get_app_config('social').get_models()
}))
"""

EXPECTED_TABLES = {
    'People': 'people',
    'Campaigns': 'campaigns',
    'Drafts': 'drafts',
    'Interactions': 'interactions',
    'Questions': 'questions',
    'Ledger': 'ledger',
    'Leads': 'leads',
    # The registry of add-ons, which `AddonsAdmin` reads. Of the three columns
    # that reference it, the two attribution columns on `interactions` and
    # `drafts` are modelled; `ledger.addon` stays unmodelled, by the decision
    # that added the model.
    'Addons': 'addons',
    # The stored message texts, one per campaign and name; storage only, and
    # `TemplatesAdmin` is view-only.
    'Templates': 'templates',
    # The channel vocabulary (`soc channel` writes it), read-only in the admin;
    # modelled so the admin can show what rides on each channel. No `network`
    # field is a ForeignKey to it.
    'Channels': 'channels',
    # A person's channel and address, read-only in the admin (`soc contact`
    # writes them); modelled so the delete collector can see the reference.
    'ContactPoints': 'contact_points',
    # A person's stored posts, comments and reposts, read-only in the admin (`soc post`
    # writes them); modelled so the delete collector can see both references.
    'Posts': 'posts',
}


class ModelsAreUnmanagedTest(unittest.TestCase):
    def setUp(self):
        result = run_probe(
            READ_MODEL_META, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.models = json.loads(result.stdout)

    def test_every_model_is_unmanaged(self):
        managed = [name for name, meta in self.models.items() if meta['managed']]
        self.assertEqual(managed, [], f'managed models would let migrate alter social: {managed}')

    def test_the_twelve_existing_tables_are_mapped(self):
        self.assertEqual(
            {name: meta['table'] for name, meta in self.models.items()},
            EXPECTED_TABLES,
        )


if __name__ == '__main__':
    unittest.main()
