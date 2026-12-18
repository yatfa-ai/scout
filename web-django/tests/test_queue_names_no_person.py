"""The queue card says so when a draft names no person.

`/queue/` is where a human approves outgoing text. 116 drafts had no
`target_person` and were approved and addressed by URL alone: they cannot be
sorted, timed to the recipient's hours or counted in `soc funnel`. `soc address`
links one, but the card said nothing. This slice adds one informational
sentence in the card's existing `.ask` block, on `waiting` AND `approved` cards
of the kinds that are written TO somebody (comment, reply, connect, dm).

  1. a person-less dm shows the notice, with the draft's id in the `soc address`
     command, AND the Approve button is still there — nothing is refused;
  2. a person-less post or thread shows none (they name nobody by design);
  3. a person-linked dm shows none;
  4. an approved person-less dm shows it too (its action is Return to waiting).

Named mutants, each failing a named example: the kind filter dropped (the post
card shows the notice), the condition inverted (the linked dm shows it).

⚠️ Claims are asserted on EXTRACTED `.ask` divs of the card cut from the page by
its hidden draft id, never on page text. The fixture seeds none of the notice's
own words (*Names no person*, *soc address*) into a name, a note or a body.

Needs a reachable Postgres (see `tests/_db.py`); without one the rendering
examples skip honestly.
"""

import html
import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_queue_no_person_test_{os.getpid()}'
OPERATOR = 'queue-no-person-tests-operator'

# key -> (status, kind, person id or None)
DRAFTS = {
    'dm_no_person': ('waiting', 'dm', None),
    'comment_no_person': ('waiting', 'comment', None),
    'reply_no_person': ('waiting', 'reply', None),
    'connect_no_person': ('waiting', 'connect', None),
    'approved_dm_no_person': ('approved', 'dm', None),
    'post_no_person': ('waiting', 'post', None),
    'thread_no_person': ('waiting', 'thread', None),
    'dm_linked': ('waiting', 'dm', 'li:zed'),
    'approved_dm_linked': ('approved', 'dm', 'li:zed'),
}

ids = {}
database = None

CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
ASK = re.compile(r'<div class="ask">(.*?)</div>', re.S)


def notice(draft_id):
    return (
        '<b>Names no person</b> — it cannot be sorted, timed to his hours or counted in '
        f'`soc funnel`. Link it with `soc address {draft_id} --person <person-id>`.'
    )


RENDER_QUEUE = f"""
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
response = client.get('/queue/')
print(json.dumps({{'status': response.status_code, 'html': response.content.decode('utf-8')}}))
"""

MIGRATE_AND_CREATE_OPERATOR = f"""
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username={OPERATOR!r},
    defaults={{'is_staff': True, 'is_superuser': True, 'is_active': True}},
)
print('ok')
"""


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        database.sql(
            'insert into people (id, name, network) values (%s, %s, %s)',
            ('li:zed', 'Zed', 'linkedin'),
        )
        for key, (status, kind, person) in DRAFTS.items():
            ids[key] = database.sql(
                """insert into drafts (network, kind, status, body, target_person, approved_at)
                   values ('linkedin', %s, %s, %s, %s,
                           case when %s = 'approved' then now() else null end)
                   returning id""",
                (kind, status, f'text of {key}', person, status),
            )[0]['id']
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


class NamesNoPersonNoticeTest(unittest.TestCase):
    _html = None

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def page(self):
        if NamesNoPersonNoticeTest._html is None:
            result = run_probe(RENDER_QUEUE, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET)
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = json.loads(result.stdout)
            self.assertEqual(rendered['status'], 200)
            NamesNoPersonNoticeTest._html = rendered['html']
        return NamesNoPersonNoticeTest._html

    def card(self, key):
        by_id = {}
        for markup in CARD.findall(self.page()):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(len(found), 1, f'a card must carry exactly one draft id: {markup!r}')
            by_id[int(found.pop())] = markup
        self.assertIn(ids[key], by_id, f'the {key} draft must render a card')
        return by_id[ids[key]]

    def asks(self, key):
        return [' '.join(html.unescape(a).split()) for a in ASK.findall(self.card(key))]

    def test_a_person_less_dm_shows_the_notice_with_its_own_id(self):
        self.assertEqual(self.asks('dm_no_person'), [notice(ids['dm_no_person'])])

    def test_the_notice_never_refuses_approval(self):
        card = self.card('dm_no_person')
        self.assertIn('>Approve</button>', card)
        self.assertIn('>Skip</button>', card)

    def test_every_kind_written_to_somebody_gets_the_notice(self):
        for key in ('comment_no_person', 'reply_no_person', 'connect_no_person'):
            with self.subTest(draft=key):
                self.assertEqual(self.asks(key), [notice(ids[key])])

    def test_an_approved_person_less_dm_gets_the_notice_too(self):
        self.assertEqual(self.asks('approved_dm_no_person'), [notice(ids['approved_dm_no_person'])])
        self.assertIn('approved', self.card('approved_dm_no_person'))

    def test_a_post_or_thread_names_nobody_by_design_and_gets_none(self):
        for key in ('post_no_person', 'thread_no_person'):
            with self.subTest(draft=key):
                self.assertEqual(self.asks(key), [])

    def test_a_dm_that_names_a_person_gets_none(self):
        for key in ('dm_linked', 'approved_dm_linked'):
            with self.subTest(draft=key):
                self.assertEqual(self.asks(key), [])

    def test_the_notice_is_escaped_markup_not_an_element(self):
        # `<person-id>` is prose: it must reach the browser as text.
        markup = ASK.findall(self.card('dm_no_person'))[0]
        self.assertIn('&lt;person-id&gt;', markup)
        self.assertNotIn('<person-id>', markup)


if __name__ == '__main__':
    unittest.main()
