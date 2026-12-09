"""The queue card's «Last send attempt failed» block.

`drafts.fail_reason` and `drafts.failed_at` are written by `soc failed <id>
--reason "..."`: an add-on whose send attempt did NOT go out hands the draft
back to the approver (`status = 'waiting'`, `approved_at = null`) with the
reason on the row. Before that the reason lived only in the add-on's own state
file, so the approver was asked to decide something they could not see.

This pins the Django half of that display; `web/index.html` carries the Node
half, and the two screens are parity surfaces (knowledge scout-2).

Three claims, and the second is the one a reader is most likely to get wrong:

* a draft with a reason renders the block, and the reason is in it;
* a draft WITHOUT one renders no block at all — the point of the `{% if %}`.
  A card that showed an empty «Last send attempt failed:» on every ordinary
  draft would be worse than no block, because the approver would learn to
  ignore it;
* the reason is escaped. It is a machine's error text, so it can hold anything
  — `cdp: <Browser> closed` is an ordinary shape for it — and the claim is
  asserted on the raw markup, not on parsed text, because that is the only
  place the difference between escaped and injected is visible.

The block sits beside the Approve / Edit / Skip row by design: the draft is
back in `waiting`, and the approver's two existing answers — Approve to let it
be tried again, Skip to give up — are exactly the decision the reason is asking
for. No new button and no new status, so nothing in `queue.py` changes.

The database is a scratch one built from `schema.sql` by `tests/_db.py` (see its
docstring for why neither test runner can host this), with the Django tables
`migrate` creates on top so the page's login gate has real users and sessions,
exactly as `tests/test_queue_target_url_link.py` does it. With no reachable
Postgres the rendering examples skip honestly.
"""

import json
import os
import re
import unittest

from . import _db
from ._probe import DUMMY_SECRET, run_probe

SCRATCH_DB = f'scout_django_queue_fail_reason_test_{os.getpid()}'

OPERATOR = 'queue-fail-reason-tests-operator'

# An error text whose characters matter: `<` and `>` are what separate an
# escaped reason from one the browser would read as markup.
REASON = 'cdp: timeout waiting for <Browser> & the composer'

# key -> the stored fail_reason, or None for "no failure reported".
SHAPES = {
    'reported': REASON,
    'none': None,
}

# One `<article class="card">` per draft; the hidden id input ties a card to
# its draft by identity rather than by its text.
CARD = re.compile(r'<article class="card.*?</article>', re.S)
CARD_DRAFT_ID = re.compile(r'name="id" value="(\d+)"')
# The block itself, as rendered: label plus the reason, in one `.ask` div.
FAIL_BLOCK = re.compile(r'<div class="ask"><b>Last send attempt failed:</b>(.*?)</div>', re.S)

MIGRATE_AND_CREATE_OPERATOR = f"""
import django
django.setup()
from django.core.management import call_command
call_command('migrate', verbosity=0, interactive=False)
from django.contrib.auth.models import User
User.objects.update_or_create(
    username={OPERATOR!r},
    defaults={{'is_staff': True, 'is_active': True}},
)
print('ok')
"""

RENDER_QUEUE = f"""
import json
import django
django.setup()
from django.test.utils import setup_test_environment
setup_test_environment()
from django.contrib.auth.models import User
from django.test import Client
from django.urls import reverse

client = Client()
client.force_login(User.objects.get(username={OPERATOR!r}))
response = client.get(reverse('queue'))
print(json.dumps({{
    'status': response.status_code,
    'html': response.content.decode('utf-8'),
}}))
"""

# Module-level so the scratch database, its schema and `migrate` are paid for
# once; None when no Postgres answered, which the examples skip on.
database = None
ids = {}


def setUpModule():
    global database
    database = _db.scratch_database(SCRATCH_DB)
    if database is None:
        return
    try:
        _seed()
        # The page's login gate needs real users and sessions; `migrate`
        # creates only the `django_*`/`auth_*` tables, never a social one
        # (every model is unmanaged), so it cannot touch the schema just
        # loaded from schema.sql.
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
    """One `waiting` draft per shape — the status `soc failed` leaves behind."""
    for key, reason in SHAPES.items():
        row = database.sql(
            """insert into drafts (network, kind, status, body, fail_reason, failed_at)
               values ('linkedin', 'comment', 'waiting', %s, %s,
                       case when %s::text is null then null else now() end)
               returning id""",
            (f'draft for the failure-reason check: {key}', reason, reason),
        )[0]
        ids[key] = row['id']


class QueueCardFailReasonTest(unittest.TestCase):
    _page = None

    def setUp(self):
        if database is None:
            self.skipTest(_db.NO_DATABASE)

    def page(self):
        if QueueCardFailReasonTest._page is None:
            result = run_probe(
                RENDER_QUEUE, DATABASE_URL=database.url, SECRET_KEY=DUMMY_SECRET
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            rendered = json.loads(result.stdout)
            self.assertEqual(rendered['status'], 200)
            QueueCardFailReasonTest._page = rendered['html']
        return QueueCardFailReasonTest._page

    def card(self, key):
        """The markup of the card built from the draft seeded under `key`."""
        by_id = {}
        for markup in CARD.findall(self.page()):
            found = set(CARD_DRAFT_ID.findall(markup))
            self.assertEqual(
                len(found), 1, f'a card must carry exactly one draft id: {markup!r}'
            )
            by_id[int(found.pop())] = markup
        self.assertEqual(
            sorted(k for k, draft_id in ids.items() if draft_id in by_id),
            sorted(ids),
            'every seeded waiting draft must render a card the extractor can find',
        )
        return by_id[ids[key]]

    def test_a_reported_failure_renders_the_block_with_its_reason(self):
        blocks = FAIL_BLOCK.findall(self.card('reported'))
        self.assertEqual(len(blocks), 1, 'the card must carry exactly one failure block')
        # The reason is in the block, HTML-escaped: the browser must read
        # `<Browser>` as text, never as a tag.
        self.assertIn('cdp: timeout waiting for &lt;Browser&gt; &amp; the composer', blocks[0])
        self.assertNotIn('<Browser>', blocks[0], 'the reason must not reach the page as markup')

    def test_a_draft_with_no_reported_failure_renders_no_block(self):
        self.assertEqual(
            FAIL_BLOCK.findall(self.card('none')),
            [],
            'a draft that never failed must show no failure block, empty or otherwise',
        )
        self.assertNotIn(
            'Last send attempt failed', self.card('none'),
            'not even the label may appear on a draft with no reason',
        )

    def test_the_block_sits_before_the_approver_actions(self):
        # The reason is there to be read before the decision it is asking for,
        # so it must precede the Approve / Edit / Skip row rather than follow it.
        card = self.card('reported')
        self.assertLess(
            card.index('Last send attempt failed'),
            card.index('<div class="actions">'),
            'the reason must be readable above the buttons it is asking about',
        )
