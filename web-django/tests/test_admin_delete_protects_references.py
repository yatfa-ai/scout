"""Deleting a referenced row through the admin refuses; it does not crash.

`schema.sql` gives none of its foreign keys an `ON DELETE` clause, so
every one of them is `NO ACTION`: the database's answer to deleting a row
another table still references is *refuse*. `inspectdb` emitted
`models.DO_NOTHING` for the six it generated, which means "issue no related
query and raise nothing" — so Django's
admin collector saw no obstacle, the confirmation page promised the delete and
listed none of the rows standing in the way, the view issued the `DELETE`, and
Postgres refused it. With `DEBUG` off (what the project pins) the operator of
the ops surface knowledge scout-3 decision 3 names got Django's bare
`Server Error (500)` page, which names neither the row nor the reason. No data
was lost — the database held — so the whole defect was on the surface.

`models.PROTECT` is the same refusal expressed where Django can act on it:
`admin.utils.NestedObjects.collect` catches `ProtectedError` into its
`protected` list, and `ModelAdmin.delete_view` / `actions.delete_selected` then
refuse *before* touching the database and name the protecting rows.

Two halves, the convention of the sibling modules:

  1. metadata, no database — a census of every foreign key on the twelve models,
     with the set pinned *whole*: a future `inspectdb` re-run that re-introduces
     a `DO_NOTHING` key, or drops one of these sixteen, fails here. ⚠️
     `Leads.person` is a `OneToOneField`, so a census filtering with
     `type(field) is models.ForeignKey` would silently miss it — and it is one
     of the four keys whose column is `NOT NULL` (`person text NOT NULL REFERENCES
     people(id)`; `Templates.campaign`, `ContactPoints.person` and `Posts.person` are the others),
     for which no `SET_NULL` alternative exists at all;
     the census asserts that declared type too, so the trap stays named.
  2. rendered writes, against a scratch database built from `schema.sql` by
     `tests/_db.py` — every acceptance arm as a **triple**: the status code, the
     presence of the confirm button in the rendered HTML, and the rows still in
     the database. A status alone is not evidence: a 200 that silently deleted
     the row would pass it, and "the row survived" alone is satisfied by the
     unpatched 500, where the *database* refused the statement. The unreferenced
     control is the other half of the teeth: without it "nothing crashes" could
     be satisfied by refusing every delete.

Teeth, measured: with every key back on `DO_NOTHING` the person arm, the
bulk arm and the interactions arm each answer 500 (`drafts_target_person_fkey`,
`interactions_in_reply_to_fkey`) and most of the examples fail.
Reverting a *single* key is caught by the census half, not necessarily by the
rendered half: the protected person here is referenced three times over, so one
key going back to `DO_NOTHING` still leaves the other two to refuse the delete.
`ContactPoints.person` is the exception on purpose: its person (`BORIS`) is
referenced by a contact point and nothing else, so that key alone going back to
`DO_NOTHING` fails the census and three rendered examples (measured: four
failures in all). `Posts.person` is the same on purpose: its person (`CLARA`) is
referenced by a stored post and nothing else.

⚠️ Each example drives exactly ONE admin request per probe process, which is
also what the unpatched baseline needs: measured, the next delete in the same
process — even of an unreferenced row — fails on the admin log's own
`content_type_id` foreign key, because the `ContentType` row the log needs was
created inside the transaction the `IntegrityError` then rolled back while the
in-memory content-type cache kept its id (`ContentType.objects.filter(
app_label='social')` reads `[]` on a fresh database — those rows are created
lazily by the first admin write, not by `migrate`). That is a probe artifact,
not a product defect.

With no reachable Postgres the second half skips honestly and the suite stays
green, exactly as in `tests/test_queue_transitions.py`.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_DATABASE_URL, DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_delete_test_{os.getpid()}'

OPERATOR = 'delete-tests-operator'

# --- what the foreign keys must declare -----------------------------------

# Every foreign key in `social/models.py`, with the target it points at and the
# declared field class. Pinned as a whole mapping rather than by membership:
# an added key must be considered here, and a dropped one is a regression too.
# This is the models' set, not `schema.sql`'s. Every `REFERENCES addons(name)`
# attribution column is modelled but `ledger.addon`: `Interactions.addon`,
# `Drafts.fail_addon`, `Posts.addon`, `People.addon` and `ContactPoints.addon`,
# nullable and `PROTECT`ed like the rest, so an add-on a report, a failed
# attempt, a post, a person or a contact point still names cannot be deleted
# through a model either. `ledger.addon` stays unmodelled by an earlier
# decision, and belongs in this census only once it is modelled. (The rendered
# half below exercises the add-on keys through this census alone: the only
# row they protect is an add-on, and `AddonsAdmin` is view-only, so its delete
# is refused before `PROTECT` is ever consulted.)
# `Leads.person` is the `OneToOneField` (schema.sql carries the unique index
# `leads_person_uniq` over `leads(person)`), and with `Templates.campaign` one of
# the four `NOT NULL` columns of the sixteen (with `ContactPoints.person` and
# `Posts.person`).
FOREIGN_KEYS = {
    'Drafts.target_person': {'target': 'People', 'class': 'ForeignKey', 'null': True},
    # `drafts.campaign_id bigint REFERENCES campaigns(id)`, nullable and with
    # no `ON DELETE` like the rest: deleting a campaign a draft names must be
    # refused with the drafts listed, not answered with a 500.
    'Drafts.campaign': {'target': 'Campaigns', 'class': 'ForeignKey', 'null': True},
    # `drafts.fail_addon text REFERENCES addons(name)`: who reported the
    # draft's last failed attempt.
    'Drafts.fail_addon': {'target': 'Addons', 'class': 'ForeignKey', 'null': True},
    'Interactions.in_reply_to': {'target': 'Interactions', 'class': 'ForeignKey', 'null': True},
    'Interactions.draft': {'target': 'Drafts', 'class': 'ForeignKey', 'null': True},
    # `interactions.addon text REFERENCES addons(name)`: who filed the report.
    'Interactions.addon': {'target': 'Addons', 'class': 'ForeignKey', 'null': True},
    # `interactions.campaign_id bigint REFERENCES campaigns(id)`: the message's
    # own campaign. Deleting a campaign a message names must be refused with the
    # interactions listed, like the drafts and templates that name one.
    'Interactions.campaign': {'target': 'Campaigns', 'class': 'ForeignKey', 'null': True},
    'Questions.asker': {'target': 'People', 'class': 'ForeignKey', 'null': True},
    'Questions.source': {'target': 'Interactions', 'class': 'ForeignKey', 'null': True},
    'Leads.person': {'target': 'People', 'class': 'OneToOneField', 'null': False},
    # `templates.campaign_id bigint NOT NULL REFERENCES campaigns(id)`: the one
    # NOT NULL key to a campaign. Deleting a campaign that still has templates
    # is refused by the database; `PROTECT` makes the admin refuse it too.
    'Templates.campaign': {'target': 'Campaigns', 'class': 'ForeignKey', 'null': False},
    # `contact_points.person text NOT NULL REFERENCES people(id)`, no `ON
    # DELETE`. Until the table was modelled Django's collector could not see
    # it, so deleting a person whose only reference was a contact point passed
    # the confirm page and ended in a database refusal (a 500).
    'ContactPoints.person': {'target': 'People', 'class': 'ForeignKey', 'null': False},
    # `posts.person text NOT NULL REFERENCES people(id)`, no `ON DELETE`: the
    # same bare 500 for a person whose only reference was a stored post.
    'Posts.person': {'target': 'People', 'class': 'ForeignKey', 'null': False},
    # `posts.addon text REFERENCES addons(name)`, nullable (no `--addon` given).
    # Deleting an add-on that filed a post is refused by the database, so
    # `PROTECT` makes the admin say so too.
    'Posts.addon': {'target': 'Addons', 'class': 'ForeignKey', 'null': True},
    # `people.addon text REFERENCES addons(name)` and `contact_points.addon text
    # REFERENCES addons(name)`, nullable: who filed the person / the contact point.
    # Deleting an add-on that filed one is refused by the database, so `PROTECT`
    # makes the admin say so too.
    'People.addon': {'target': 'Addons', 'class': 'ForeignKey', 'null': True},
    'ContactPoints.addon': {'target': 'Addons', 'class': 'ForeignKey', 'null': True},
}

# --- fixture ---------------------------------------------------------------

# The protected person: a lead, a draft and a question all reference her.
ANNA = 'li:anna'
# Referenced by exactly ONE row, a contact point and nothing else: the person
# whose delete answered a bare 500 before `ContactPoints` was modelled. Anna is
# no substitute, because her three other references would refuse the delete on
# their own and hide a contact point that went back to `DO_NOTHING`.
BORIS = 'li:boris'
# Referenced by exactly ONE row, a post and nothing else: the person whose delete
# answered a bare 500 before `Posts` was modelled.
CLARA = 'li:clara'
# The control: referenced by nothing, so her delete must still go through.
ZOYA = 'li:zoya'

# The protected interaction (`i-1`) and the two rows that reference it: a reply
# through `interactions.in_reply_to` and a question through `questions.source`.
SOURCE_INTERACTION = 'i-1'
REPLY_INTERACTION = 'i-2'
QUESTION = 'q-1'

PEOPLE_IDS = [ANNA, BORIS, CLARA, ZOYA]
INTERACTION_IDS = [SOURCE_INTERACTION, REPLY_INTERACTION]

# --- probes ----------------------------------------------------------------

READ_FOREIGN_KEYS = """
import json
import django
django.setup()
from django.db import models
from social.models import (
    Addons, Campaigns, Channels, ContactPoints, Drafts, Interactions, Leads, Ledger, People, Posts,
    Questions, Templates,
)

# Every model of the app, so a new foreign key anywhere shows up in the census.
# `Channels` is in it as the standing proof that the `network` fields stay
# non-FK on the Django side: the census must not grow a key to it.
MODELS = (
    People, Campaigns, Addons, Drafts, Interactions, Questions, Ledger, Leads, Templates,
    Channels, ContactPoints, Posts,
)

keys = {}
for model in MODELS:
    for declared in model._meta.fields:
        # `isinstance`, not `type(...) is`: OneToOneField subclasses ForeignKey,
        # and `Leads.person` is a OneToOneField.
        if not isinstance(declared, models.ForeignKey):
            continue
        on_delete = declared.remote_field.on_delete
        keys[f'{model.__name__}.{declared.name}'] = {
            'target': declared.related_model.__name__,
            'class': type(declared).__name__,
            'null': declared.null,
            'db_column': declared.db_column,
            'on_delete': getattr(on_delete, '__name__', repr(on_delete)),
            'is_protect': on_delete is models.PROTECT,
            'is_do_nothing': on_delete is models.DO_NOTHING,
        }

print(json.dumps(keys))
"""

MIGRATE_AND_CREATE_OPERATOR = """
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username='delete-tests-operator',
    defaults={'is_staff': True, 'is_superuser': True, 'is_active': True},
)
print('ok')
"""

# `setup_test_environment()` is what puts `testserver` into ALLOWED_HOSTS,
# which the settings deliberately keep to the two loopback names. It is also
# what makes `response.context` available, so the obstacle lists the template
# renders can be read structurally instead of grepped out of the page.
HTTP_PRELUDE = """
import json
import os
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

OPERATOR = 'delete-tests-operator'


def operator_client():
    client = Client()
    client.force_login(User.objects.get(username=OPERATOR))
    return client


def context_list(response, key):
    # None when the response rendered no such context (a redirect has none).
    try:
        value = response.context[key]
    except (KeyError, TypeError, AttributeError):
        return None
    return [str(item) for item in (value or [])]
"""

# Exactly one admin request, GET or POST, reported as the triple the examples
# assert on: the status, whether the rendered HTML carries the confirm button,
# and the obstacles the page names. An IntegrityError is caught and reported as
# the 500 it is on the surface, so the unpatched baseline fails with a readable
# message rather than a subprocess traceback.
ADMIN_REQUEST = HTTP_PRELUDE + """
route = os.environ['PROBE_ROUTE']
args = json.loads(os.environ.get('PROBE_ARGS', '[]'))
payload = json.loads(os.environ.get('PROBE_PAYLOAD', 'null'))

url = reverse(route, args=args)
client = operator_client()
try:
    response = client.post(url, payload) if payload is not None else client.get(url)
except Exception as error:
    print(json.dumps({
        'status': 500,
        'exception': f'{type(error).__name__}: {error}',
        'confirm_button': None,
        'protected': None,
        'perms_lacking': None,
        'location': None,
    }))
else:
    body = response.content.decode('utf-8')
    print(json.dumps({
        'status': response.status_code,
        'exception': None,
        # The confirm button itself, read out of the rendered page: a page-level
        # grep for the refusal's text is not evidence, and the refusal
        # is worded two ways (protected objects vs. missing permissions).
        'confirm_button': 'name="post"' in body,
        'protected': context_list(response, 'protected'),
        'perms_lacking': context_list(response, 'perms_lacking'),
        'location': response.headers.get('Location'),
    }))
"""

# --- scratch database lifecycle -------------------------------------------

database = None
lead_id = None
draft_id = None
contact_point_id = None
post_id = None

# The admin change URL of each row that protects something, as the rendered
# obstacle list links to it. Filled once the fixture has its generated ids.
PROTECTING_URLS = {}


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The admin's login gate needs real users and sessions. `migrate`
        # creates only the `django_*`/`auth_*` tables — every social model is
        # unmanaged — so it cannot touch the schema just loaded from schema.sql.
        result = run_probe(
            MIGRATE_AND_CREATE_OPERATOR, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
        )
        assert result.returncode == 0, result.stderr
    except Exception:
        database.drop()
        database = None
        raise


def tearDownModule():
    if database is not None:
        database.drop()


def _seed():
    global lead_id, draft_id, contact_point_id, post_id
    for person_id, name in (
        (ANNA, 'Anna Petrova'),
        (BORIS, 'Boris Smirnov'),
        (CLARA, 'Clara Weiss'),
        (ZOYA, 'Zoya Lonely'),
    ):
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            (person_id, name, 'linkedin'),
        )
    lead_id = database.sql(
        "insert into leads (person, stage) values (%s, 'commented') returning id", (ANNA,)
    )[0]['id']
    draft_id = database.sql(
        """insert into drafts (network, kind, status, target_person, body)
           values ('linkedin', 'comment', 'waiting', %s, %s) returning id""",
        (ANNA, 'Anna, about the approval queue'),
    )[0]['id']
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, text)
           values (%s, '2026-11-20 10:00', 'linkedin', 'in', 'comment', %s)""",
        (SOURCE_INTERACTION, 'and how do you approve that?'),
    )
    database.sql(
        """insert into interactions (id, ts, network, direction, kind, in_reply_to, text)
           values (%s, '2026-11-21 09:30', 'linkedin', 'out', 'reply', %s, %s)""",
        (REPLY_INTERACTION, SOURCE_INTERACTION, 'through the approval queue'),
    )
    database.sql(
        """insert into questions (id, date, network, asker, source, question)
           values (%s, '2026-11-20', 'linkedin', %s, %s, %s)""",
        (QUESTION, ANNA, SOURCE_INTERACTION, 'how do you approve replies?'),
    )
    contact_point_id = database.sql(
        "insert into contact_points (person, channel, address) values (%s, 'email', %s) "
        'returning id',
        (BORIS, 'boris@example.com'),
    )[0]['id']
    post_id = database.sql(
        "insert into posts (person, url, kind) values (%s, %s, 'post') returning id",
        (CLARA, 'https://example.com/clara/post-1'),
    )[0]['id']
    PROTECTING_URLS.update(
        post=f'/admin/social/posts/{post_id}/change/',
        contact_point=f'/admin/social/contactpoints/{contact_point_id}/change/',
        lead=f'/admin/social/leads/{lead_id}/change/',
        draft=f'/admin/social/drafts/{draft_id}/change/',
        question=f'/admin/social/questions/{QUESTION}/change/',
        reply=f'/admin/social/interactions/{REPLY_INTERACTION}/change/',
    )


def _ids(table):
    return [row['id'] for row in database.sql(f'select id from {table} order by id')]


# --- the metadata half -----------------------------------------------------


class ForeignKeyDeleteBehaviourTest(unittest.TestCase):
    """No database: what every foreign key of the app declares for `on_delete`."""

    def setUp(self):
        result = run_probe(
            READ_FOREIGN_KEYS, DATABASE_URL=DUMMY_DATABASE_URL, SECRET_KEY=DUMMY_SECRET
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.keys = json.loads(result.stdout)

    def test_the_census_is_exactly_the_foreign_keys_of_the_models(self):
        # Whole-set, not membership: a re-run of `inspectdb` that adds a key
        # (with `DO_NOTHING` again) or a hand edit that drops one both fail here
        # instead of leaving the new state unexamined. The set pinned is the
        # *models*' keys, which is one short of schema.sql's whole foreign-key
        # set: see `FOREIGN_KEYS`' comment for the clause no model declares.
        self.assertEqual(
            {name: {k: v for k, v in key.items() if k in ('target', 'class', 'null')}
             for name, key in self.keys.items()},
            FOREIGN_KEYS,
        )

    def test_every_foreign_key_protects_the_row_it_references(self):
        for name in FOREIGN_KEYS:
            with self.subTest(foreign_key=name):
                key = self.keys[name]
                self.assertTrue(
                    key['is_protect'],
                    f'{name} declares on_delete={key["on_delete"]}; schema.sql has no '
                    f'ON DELETE on any of its REFERENCES clauses, so the database '
                    f'refuses — PROTECT is that refusal where Django can act on it',
                )
                self.assertFalse(
                    key['is_do_nothing'],
                    f'{name} back on DO_NOTHING: the admin would promise the delete and '
                    f'answer 500',
                )

    def test_the_one_to_one_key_is_part_of_the_census(self):
        # `Leads.person` is a OneToOneField, so a census filtering with
        # `type(field) is models.ForeignKey` would omit it — and it is one of the
        # four NOT NULL keys, so it is also a key that could not have been
        # given `SET_NULL` instead.
        key = self.keys['Leads.person']
        self.assertEqual(key['class'], 'OneToOneField')
        self.assertFalse(key['null'], 'leads.person is `text NOT NULL` in schema.sql')
        self.assertTrue(key['is_protect'])

    def test_the_columns_the_keys_write_are_the_schema_sql_ones(self):
        # The delete behaviour is the only thing this change touches: the
        # columns must be exactly what they were.
        self.assertEqual(
            {name: key['db_column'] for name, key in self.keys.items()},
            {
                'Drafts.target_person': 'target_person',
                'Drafts.campaign': 'campaign_id',
                'Drafts.fail_addon': 'fail_addon',
                'Interactions.in_reply_to': 'in_reply_to',
                'Interactions.draft': 'draft_id',
                'Interactions.addon': 'addon',
                'Interactions.campaign': 'campaign_id',
                'Questions.asker': 'asker',
                'Questions.source': 'source',
                'Leads.person': 'person',
                'Templates.campaign': 'campaign_id',
                'ContactPoints.person': 'person',
                'Posts.person': 'person',
                'Posts.addon': 'addon',
                'People.addon': 'addon',
                'ContactPoints.addon': 'addon',
            },
        )


# --- the rendered half -----------------------------------------------------


class AdminDeleteTestCase(unittest.TestCase):
    """Shared probe handling: skip without a database, restore a deleted row."""

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def tearDown(self):
        if database is None:
            return
        # Only the control example deletes anything; put it back.
        if ZOYA not in _ids('people'):
            database.sql(
                'insert into people (id, name, network) values (%s, %s, %s)',
                (ZOYA, 'Zoya Lonely', 'linkedin'),
            )

    # --- helpers ---------------------------------------------------------

    def request(self, route, args=(), payload=None):
        """One admin request in its own process (see the module docstring)."""
        overrides = {'PROBE_ROUTE': route, 'PROBE_ARGS': json.dumps(list(args))}
        if payload is not None:
            overrides['PROBE_PAYLOAD'] = json.dumps(payload)
        result = run_probe(
            ADMIN_REQUEST, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET, **overrides
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def confirm_delete(self, route, row_id):
        return self.request(route, args=[row_id], payload={'post': 'yes'})

    def obstacle_urls(self, result):
        """The admin change URLs the refusal links to, over both obstacle lists.

        A protected object renders as a link to its change page; the permissions
        list carries bare model names, so it contributes URLs only where the
        same row is also in `protected`.
        """
        named = (result['protected'] or []) + (result['perms_lacking'] or [])
        return set(re.findall(r'href="([^"]+)"', ' '.join(named)))

    def assertRefused(self, result, what):
        self.assertIsNone(result['exception'], f'{what} raised: {result["exception"]}')
        self.assertEqual(
            result['status'],
            200,
            f'{what} must be refused on the page, never crash or redirect',
        )
        self.assertFalse(
            result['confirm_button'],
            f'{what} must render no confirm button: the delete cannot succeed',
        )


class DeletingAProtectedPersonTest(AdminDeleteTestCase):
    def test_the_delete_page_refuses_and_names_the_rows_in_the_way(self):
        result = self.request('admin:social_people_delete', args=[ANNA])

        self.assertRefused(result, 'the delete page for a referenced person')
        self.assertEqual(
            self.obstacle_urls(result),
            {PROTECTING_URLS['lead'], PROTECTING_URLS['draft'], PROTECTING_URLS['question']},
            'the page must name the lead, the draft and the question that reference her',
        )
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'rendering a page deletes nothing')

    def test_confirming_the_delete_refuses_and_keeps_the_row(self):
        # The arm that answered 500: the confirm button was rendered, the view
        # issued the DELETE and Postgres refused it.
        result = self.confirm_delete('admin:social_people_delete', ANNA)

        self.assertRefused(result, 'confirming a referenced person')
        self.assertIn(
            PROTECTING_URLS['lead'],
            self.obstacle_urls(result),
            'the refusal must still name what protects her',
        )
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')

    def test_the_bulk_action_refuses_and_keeps_the_row(self):
        result = self.request(
            'admin:social_people_changelist',
            payload={'action': 'delete_selected', '_selected_action': [ANNA], 'post': 'yes'},
        )

        self.assertRefused(result, 'the bulk delete of a referenced person')
        self.assertIn(PROTECTING_URLS['lead'], self.obstacle_urls(result))
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')


class DeletingAPersonWhoOnlyHasAContactPointTest(AdminDeleteTestCase):
    """The 500 this slice fixes: a contact point was the only thing in the way."""

    def test_the_delete_page_refuses_and_names_the_contact_point(self):
        result = self.request('admin:social_people_delete', args=[BORIS])

        self.assertRefused(result, 'the delete page for a person with a contact point')
        self.assertEqual(
            self.obstacle_urls(result),
            {PROTECTING_URLS['contact_point']},
            'the contact point is the only row that references him, and must be named',
        )
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'rendering a page deletes nothing')

    def test_confirming_the_delete_refuses_and_keeps_the_person_and_the_contact_point(self):
        # The arm that answered 500 (`contact_points_person_fkey`): the confirm
        # button was rendered and Postgres refused the DELETE.
        result = self.confirm_delete('admin:social_people_delete', BORIS)

        self.assertRefused(result, 'confirming a person with a contact point')
        self.assertIn(PROTECTING_URLS['contact_point'], self.obstacle_urls(result))
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')
        self.assertEqual(
            _ids('contact_points'), [contact_point_id], 'the contact point must still be there'
        )

    def test_the_bulk_action_refuses_and_keeps_the_person(self):
        result = self.request(
            'admin:social_people_changelist',
            payload={'action': 'delete_selected', '_selected_action': [BORIS], 'post': 'yes'},
        )

        self.assertRefused(result, 'the bulk delete of a person with a contact point')
        self.assertIn(PROTECTING_URLS['contact_point'], self.obstacle_urls(result))
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')


class DeletingAPersonWhoOnlyHasAPostTest(AdminDeleteTestCase):
    """The 500 the posts slice fixes: a stored post was the only thing in the way."""

    def test_the_delete_page_refuses_and_names_the_post(self):
        result = self.request('admin:social_people_delete', args=[CLARA])

        self.assertRefused(result, 'the delete page for a person with a post')
        self.assertEqual(
            self.obstacle_urls(result),
            {PROTECTING_URLS['post']},
            'the post is the only row that references her, and must be named',
        )
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'rendering a page deletes nothing')

    def test_confirming_the_delete_refuses_and_keeps_the_person_and_the_post(self):
        # The arm that answered 500 (`posts_person_fkey`): the confirm button
        # was rendered and Postgres refused the DELETE.
        result = self.confirm_delete('admin:social_people_delete', CLARA)

        self.assertRefused(result, 'confirming a person with a post')
        self.assertIn(PROTECTING_URLS['post'], self.obstacle_urls(result))
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')
        self.assertEqual(_ids('posts'), [post_id], 'the post must still be there')

    def test_the_bulk_action_refuses_and_keeps_the_person(self):
        result = self.request(
            'admin:social_people_changelist',
            payload={'action': 'delete_selected', '_selected_action': [CLARA], 'post': 'yes'},
        )

        self.assertRefused(result, 'the bulk delete of a person with a post')
        self.assertIn(PROTECTING_URLS['post'], self.obstacle_urls(result))
        self.assertEqual(_ids('people'), PEOPLE_IDS, 'the person must still be there')


class DeletingAProtectedInteractionTest(AdminDeleteTestCase):
    def test_the_delete_page_names_both_rows_that_reference_it(self):
        result = self.request('admin:social_interactions_delete', args=[SOURCE_INTERACTION])

        self.assertRefused(result, 'the delete page for a referenced interaction')
        self.assertEqual(
            self.obstacle_urls(result),
            {PROTECTING_URLS['reply'], PROTECTING_URLS['question']},
            'both the replying interaction (in_reply_to) and the question (source) '
            'protect it, and both must be named',
        )
        self.assertEqual(_ids('interactions'), INTERACTION_IDS)

    def test_confirming_the_delete_refuses_and_keeps_the_row(self):
        # The `interactions_in_reply_to_fkey` 500.
        result = self.confirm_delete('admin:social_interactions_delete', SOURCE_INTERACTION)

        self.assertRefused(result, 'confirming a referenced interaction')
        self.assertIn(PROTECTING_URLS['reply'], self.obstacle_urls(result))
        self.assertEqual(
            _ids('interactions'), INTERACTION_IDS, 'the interaction must still be there'
        )


class DeletingAnUnreferencedRowTest(AdminDeleteTestCase):
    """The control: `PROTECT` must refuse only what the database refuses."""

    def test_the_delete_page_still_offers_the_confirm_button(self):
        result = self.request('admin:social_people_delete', args=[ZOYA])

        self.assertIsNone(result['exception'])
        self.assertEqual(result['status'], 200)
        self.assertTrue(
            result['confirm_button'],
            'an unreferenced person must still be deletable — without this the '
            '"no confirm button" assertions above would pass for a surface that '
            'refuses everything',
        )
        self.assertEqual(result['protected'], [])
        self.assertEqual(result['perms_lacking'], [])

    def test_confirming_the_delete_removes_the_row(self):
        result = self.confirm_delete('admin:social_people_delete', ZOYA)

        self.assertIsNone(result['exception'])
        self.assertEqual(result['status'], 302, 'the delete must go through')
        self.assertEqual(result['location'], '/admin/social/people/')
        self.assertEqual(
            _ids('people'), [ANNA, BORIS, CLARA], 'the unreferenced person must be gone'
        )


class ScratchSchemaTest(AdminDeleteTestCase):
    """Positive control: the harness really did build the fixture it asserts on.

    Without this an empty or half-loaded database could make the examples above
    pass for the wrong reason — a delete of a row that was never there refuses
    nothing.
    """

    def test_schema_sql_loaded_the_tables_these_examples_write(self):
        tables = database.tables()
        for table in ('people', 'leads', 'drafts', 'interactions', 'questions', 'contact_points',
                      'posts'):
            with self.subTest(table=table):
                self.assertIn(table, tables)

    def test_the_fixture_holds_a_protected_row_and_its_unreferenced_control(self):
        self.assertEqual(_ids('people'), PEOPLE_IDS)
        self.assertEqual(_ids('interactions'), INTERACTION_IDS)
        referencing_anna = (
            database.sql('select count(*) as n from leads where person = %s', (ANNA,))[0]['n']
            + database.sql(
                'select count(*) as n from drafts where target_person = %s', (ANNA,)
            )[0]['n']
            + database.sql('select count(*) as n from questions where asker = %s', (ANNA,))[0]['n']
        )
        self.assertEqual(referencing_anna, 3, 'three rows must reference the protected person')
        self.assertEqual(
            database.sql(
                'select count(*) as n from people where id = %s and id not in ('
                '  select person from leads union all'
                '  select target_person from drafts where target_person is not null union all'
                '  select asker from questions where asker is not null)',
                (ZOYA,),
            )[0]['n'],
            1,
            'the control person must be referenced by nothing',
        )


if __name__ == '__main__':
    unittest.main()
