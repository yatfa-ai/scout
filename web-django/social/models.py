"""Models for the existing `social` database.

Generated with `python manage.py inspectdb` against a database built from
`schema.sql` (the schema source of truth) and then hand-cleaned: explicit
`db_column` on the foreign keys, choices and defaults mirroring the CHECK
constraints and DEFAULTs in `schema.sql`, `on_delete` mirroring the foreign
keys' delete behaviour there, English verbose names for the admin, and
`__str__` for readable rows. The four `network` fields are the exception to
the choices clause: their CHECKs are retired (the constraint is the FK to
`channels(name)`), so `network_choices` reads the seeded `channels` table
instead.

`Campaigns`, `Addons`, `Templates`, `ContactPoints` and `Posts` postdate that adoption and were written by hand to
the same conventions; everything below applies to them too.

Every model is `managed = False`. Django owns no DDL here: `schema.sql` plus
`soc migrate` remain the only way the schema changes, so `manage.py migrate`
can never alter or drop anything in `social`.
"""

import time

from django.contrib.postgres.fields import ArrayField
from django.core.validators import MaxValueValidator, MinValueValidator
from django.db import Error, connection, models
from django.db.models.functions import Now

# The channels schema.sql seeds: the four networks every database of any schema
# vintage carries (`schema.sql` INSERTs them ON CONFLICT DO NOTHING, and the
# seed re-runs on every migrate). `network_choices` falls back to this list
# when the table cannot be read.
SEED_CHANNELS = [
    ('linkedin', 'LinkedIn'),
    ('x', 'X'),
    ('reddit', 'Reddit'),
    ('email', 'Email'),
]

# How long `network_choices` may answer from its last read of `channels`. Long
# enough to cover a whole render burst (a changelist page renders its network
# column once per row; the cache turns that into one query per burst), short
# enough that a channel the operator inserts between two requests is on the
# next one.
CHANNELS_CACHE_TTL_SECONDS = 1.0

# The `(read_at, choices)` answer of the last read. Races between threads only
# ever re-read the table; a single tuple assignment is atomic under the GIL.
_CHANNELS_CACHE = None


def network_choices():
    """The `network` vocabulary: (name, label) pairs read from the `channels` table.

    A callable, not a list: Django evaluates callable `choices` every time
    they are used — each form render and validation, `get_network_display`,
    and the changelist filter all go through `network_choices` — so a channel
    the operator adds while the server runs (`soc channel` or
    `insert into channels`) is offered without a restart. The database constraint these
    choices stand in for is the FK to `channels(name)`
    (`<table>_network_fkey` in schema.sql; the CHECK over three literals it
    replaced is retired there), and they exist so the admin offers exactly the
    names that constraint accepts.

    The answer is cached for `CHANNELS_CACHE_TTL_SECONDS`, and that bound is
    load-bearing: Django evaluates the choices once per USE, and a changelist
    renders its `network` column once per ROW (`display_for_field` →
    `field.flatchoices`), so an uncached read would cost one query per row —
    the exact per-row shape this admin refuses everywhere else
    (`NoQueryPerRowTest`). Within the window a whole render burst — a
    changelist, a queue page, a form round-trip — reads the table once, and a
    channel added between requests is on the next one's list and forms.

    Ordered by name, the vocabulary's own key: the four seed rows share one
    `created_at` stamp, so name is the only order that is pinned for the seeds
    and deterministic for the channels added later.

    Read-time safety: the callable is evaluated in contexts that have no
    database — `django.setup()` alone (tests/_probe.py), and every `manage.py`
    command's system checks, which iterate the choices
    (`Field._check_choices`) — and a raise there would fail `manage.py check`
    and `runserver` outright, so a failed read degrades to `SEED_CHANNELS`
    rather than raising. A read that SUCCEEDS is returned as it is, even when
    it is empty: the FK refuses every name an empty table does not carry, and
    offering the seeds there would lie about the vocabulary.
    """
    global _CHANNELS_CACHE
    cached = _CHANNELS_CACHE
    if cached is not None and time.monotonic() - cached[0] < CHANNELS_CACHE_TTL_SECONDS:
        return cached[1]
    try:
        with connection.cursor() as cursor:
            cursor.execute('select name, label from channels order by name')
            choices = [(name, label) for name, label in cursor.fetchall()]
    except Error:
        # Cached like a real read: a database that is down must not be
        # re-attempted once per rendered row, and one that comes back is seen
        # within the same window a new channel is.
        choices = SEED_CHANNELS
    _CHANNELS_CACHE = (time.monotonic(), choices)
    return choices

DRAFT_KIND_CHOICES = [
    ('post', 'post'),
    ('comment', 'comment'),
    ('reply', 'reply'),
    ('thread', 'thread'),
    ('connect', 'connection request'),
    ('dm', 'direct message'),
]

DRAFT_STATUS_CHOICES = [
    ('draft', 'draft'),
    ('waiting', 'awaiting decision'),
    ('approved', 'approved'),
    ('sent', 'sent'),
    ('skipped', 'rejected'),
]

TEMPLATE_STATUS_CHOICES = [
    ('draft', 'draft'),
    ('waiting', 'awaiting decision'),
    ('approved', 'approved'),
]

# Mirror of the CHECK on `contact_points.status`. `soc contact` owns the rules
# for moving between them; the admin only reads the column.
CONTACT_POINT_STATUS_CHOICES = [
    ('active', 'active'),
    ('bounced', 'bounced'),
    ('opted_out', 'opted out'),
]

# Mirror of the CHECK on `posts.kind`. `soc post` owns the writes; the admin
# only reads the column.
POST_KIND_CHOICES = [
    ('post', 'post'),
    ('comment', 'comment'),
    ('repost', 'repost'),
]

CAMPAIGN_STATUS_CHOICES = [
    ('active', 'active'),
    ('paused', 'paused'),
    ('done', 'done'),
]

INTERACTION_DIRECTION_CHOICES = [
    ('out', 'from us'),
    ('in', 'to us'),
]

LEAD_STAGE_CHOICES = [
    ('candidate', 'candidate'),
    ('commented', 'commented'),
    ('invited', 'invited'),
    ('connected', 'connected'),
    ('talking', 'talking'),
    ('client', 'client'),
    ('dead', 'did not work out'),
    # schema.sql `leads_stage_check` widens with the stage; `deferred_until` is mapped
    # read-only on `Leads` (it is shown, never edited), so the form moves the stage and the
    # trigger owns the date.
    ('deferred', 'deferred'),
]

# Mirrors of the eleven `DEFAULT now()` columns in schema.sql: `people
# .created_at`, `drafts.created_at`, `campaigns.created_at`, `leads
# .created_at`, `leads.stage_at`, `leads.updated_at`, `addons.created_at`, `templates
# .created_at`, `channels.created_at`, `contact_points.created_at` and `posts.collected_at`, each
# `timestamptz NOT NULL DEFAULT now()`. Four of them came through `inspectdb`, which cannot
# see a database-side default, so it emitted a bare `DateTimeField()` for each
# of them — and a `NOT NULL` field with no default is a *required* admin form
# field whose value Django always sends, so the database default could never
# fire. That made the ops surface (knowledge scout-3 decision 3) unusable: an
# operator could not add a person without hand-typing a machine timestamp, and
# every admin save rewrote `created_at` from the form and left `updated_at`
# frozen while `bin/lead.mjs` maintains it on both of its write paths.
#
# `db_default=Now()` is the exact mirror of `DEFAULT now()` and keeps the stamp
# database-side, the same choice `social/queue.py` makes for `approved_at`;
# `editable=False` is what takes the column out of the form so the default can
# fire. A later save still names `created_at` in its UPDATE, but now with the
# value loaded from the row rather than one a widget rendered, so a correction
# preserves it exactly — sub-second digits included. `updated_at` needs an
# on-*update* clock, which `db_default` has no form of, so it uses
# `auto_now=True` — that one clock lives in the app (app and database run on
# the same host, and nothing compares this column across writers). The three
# columns with no database default — `interactions.ts`, `questions.date`,
# `ledger.at` — stay operator-supplied and editable.
#
# ⚠️ `editable=False` also removes a column from the default *detail*-page
# fieldsets, and `readonly_fields` alone does not bring it back (a readonly
# field renders only when `fields`/`fieldsets` also names it). Eight of the eleven
# stay in their changelists, which is where the operator scans them (`posts
# .collected_at` among them: `PostsAdmin` is view-only, but its changelist
# carries the stamp as its 'collected' column). The other
# three are the exceptions, stated rather than inherited: `AddonsAdmin`,
# `TemplatesAdmin` and `ContactPointsAdmin` are view-only, so there is no form
# for the column to leave, their changelists give the row to other columns
# instead of to the stamp, and each admin's `readonly_fields` puts it on the
# detail page. `PostsAdmin` lists `collected_at` as well and names it readonly,
# so its detail page shows the stamp too.


class People(models.Model):
    """A person we track: the row `soc person` upserts and the admin edits.

    Besides the form-editable columns, `addon` says which add-on filed the person (`soc person
    --addon <name>`) and the six research columns say what we learned about them; all seven are
    written by `soc person` and only READ in the admin (`editable=False`, kept out of the change
    form's UPDATE by `PeopleAdmin.save_model`).
    """

    id = models.TextField(primary_key=True)
    name = models.TextField(verbose_name='name')
    network = models.TextField(choices=network_choices, verbose_name='network')
    profile = models.TextField(blank=True, null=True, verbose_name='profile')
    headline = models.TextField(blank=True, null=True, verbose_name='headline')
    followers = models.TextField(blank=True, null=True, verbose_name='followers')
    segment = models.TextField(blank=True, null=True, verbose_name='segment')
    relevance = models.TextField(blank=True, null=True, verbose_name='relevance')
    first_seen = models.DateField(blank=True, null=True, verbose_name='first seen')
    status = models.TextField(default='watching', verbose_name='status')
    # Per-target values (`first_name`, `topic`, ...): a JSON object of string values,
    # `{}` when there are none (NOT NULL in `schema.sql`, hence no `null=True`).
    # Storage only -- nothing reads it to render, approve or send a draft. Keys follow
    # the template placeholder syntax `[a-z][a-z0-9_]*` and values are strings;
    # `soc person --attr` and the admin form (`social.admin.AttributesField`) check it.
    attributes = models.JSONField(default=dict, blank=True, verbose_name='attributes')
    # Person research: what WE learned about them, written by `soc person` (and restored by
    # `bin/import.mjs`), READ in the admin. All six are `editable=False` and nullable with no
    # default, exactly as in `schema.sql`: NULL is "not researched / not observed", and
    # `job_hunting` NULL (never looked) is a different fact from False (looked, not hunting).
    # `researched_at` is when we last researched the person, never filled with now() here.
    # `editable=False` keeps them out of every form; `PeopleAdmin.save_model` keeps them out of
    # the change form's UPDATE, which is the half `editable=False` alone does not give
    # (`Model.save()` writes every concrete column from the loaded instance).
    location = models.TextField(blank=True, null=True, editable=False, verbose_name='location')
    timezone = models.TextField(blank=True, null=True, editable=False, verbose_name='timezone')
    role = models.TextField(blank=True, null=True, editable=False, verbose_name='role')
    company = models.TextField(blank=True, null=True, editable=False, verbose_name='company')
    job_hunting = models.BooleanField(
        blank=True, null=True, editable=False, verbose_name='job hunting'
    )
    researched_at = models.DateTimeField(
        blank=True, null=True, editable=False, verbose_name='researched'
    )
    # Who filed the person (`soc person --addon <name>`): a claim the add-on states about
    # itself, last writer wins, NULL when none was named. `editable=False` as on `Posts.addon`:
    # a record, read in the changelist and on the change page, on no form; `PROTECT` likewise.
    # `PeopleAdmin.save_model` keeps it out of the change form's UPDATE (`PERSON_RESEARCH_FIELDS`).
    addon = models.ForeignKey(
        'Addons',
        models.PROTECT,
        db_column='addon',
        blank=True,
        null=True,
        editable=False,
        verbose_name='add-on',
    )
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'people'
        verbose_name = 'person'
        verbose_name_plural = 'people'

    def __str__(self):
        return f'{self.name} ({self.network})'


class Campaigns(models.Model):
    """An outreach campaign: the thing a draft belongs to.

    The key is the surrogate `bigserial` of `schema.sql`, not the name.
    `unique=True` on `name` is the Django expression of the
    `campaigns_name_uniq` index, and it is what makes the admin's add form
    report a duplicate name as a form error instead of an `IntegrityError`
    page — this module's first scalar `unique=True`, since the only other
    unique column it maps (`leads.person`) expresses its uniqueness
    relationally, as a `OneToOneField`.

    `daily_cap` and `min_gap_min` are the campaign's sending policy, and this
    form is where they are set: the admin is the whole of the campaign ops
    surface (`CampaignsAdmin`'s docstring). Both are nullable with no default,
    exactly as in `schema.sql`, because they carry three states: NULL is "no
    limit of this kind" (every campaign written before the columns existed),
    `0` is a measured zero ("hand this campaign nothing" / "no waiting between
    sends"), and `n` is the ceiling. `MinValueValidator(0)` is the form's half
    of the database's CHECK: it answers a negative as a FORM error instead of
    letting it reach the CHECK as an `IntegrityError` page.

    `ramp_days` is the third sending-policy column and the one with no
    measured-zero state: NULL is "no ramp" and `n >= 1` is the number of
    24-hour steps, counted from the campaign's first send, over which
    `daily_cap` is reached (`bin/soc.mjs#commands.approved` computes the
    effective cap; it does nothing while `daily_cap` is NULL).
    `MinValueValidator(1)` is the form's half of the CHECK `ramp_days >= 1`,
    so 0 is a form error, not an `IntegrityError` page.

    The last four columns are the campaign's SEND WINDOW, WHEN it may be handed
    out (`bin/soc.mjs`, `CAMPAIGN_SEND_WINDOW_SQL`, enforced by
    `soc approved`): `send_tz` is the IANA zone the window is read in,
    `send_from_hour` / `send_until_hour` are whole LOCAL hours with `until`
    exclusive (`9` and `17` is open 09:00-16:59; the CHECKs are 0..23 and
    1..24, and the window does not wrap midnight), `send_days` is a subset of
    `mon`..`sun`. NULL in all four is "no rule", what every older campaign
    reads as: there is NO default zone, so a campaign without `send_tz` sends
    at any hour on any day. NULL in `send_days` is every day, while an EMPTY
    array would match no day (`= any('{}')` is false) and the campaign would
    never send — the form stores NULL for an empty selection
    (`CampaignAdminForm`). The validators are the form's half of the CHECKs;
    "the zone exists", the hours pair and "hours and days need a zone" are
    cross-field rules the model cannot state and the admin form carries.
    """

    id = models.BigAutoField(primary_key=True)
    name = models.TextField(unique=True, verbose_name='name')
    purpose = models.TextField(blank=True, null=True, verbose_name='purpose')
    status = models.TextField(
        choices=CAMPAIGN_STATUS_CHOICES, default='active', verbose_name='status'
    )
    daily_cap = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)], verbose_name='daily cap'
    )
    min_gap_min = models.IntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        verbose_name='minimum gap (minutes)',
    )
    ramp_days = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(1)], verbose_name='ramp (days)'
    )
    send_tz = models.TextField(null=True, blank=True, verbose_name='send time zone')
    send_from_hour = models.IntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0), MaxValueValidator(23)],
        verbose_name='send from (hour)',
    )
    send_until_hour = models.IntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(1), MaxValueValidator(24)],
        verbose_name='send until (hour)',
    )
    send_days = ArrayField(models.TextField(), null=True, blank=True, verbose_name='send days')
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'campaigns'
        verbose_name = 'campaign'
        verbose_name_plural = 'campaigns'

    def __str__(self):
        return f'{self.name} [{self.status}]'


class Templates(models.Model):
    """A message text written once for a campaign: stored, then approved once.

    `schema.sql` says what the table is and what it is not; this model is how
    the admin reads it. A template is a stored body with `{{field}}`
    placeholders, a network, a kind and a review status — and nothing else
    reads it: no draft is rendered from it and no placeholder is ever filled.
    The text is written by `soc template` (`bin/soc.mjs#commands.template`),
    which creates and revises a template as `draft` or `waiting` only (a
    revised `approved` one goes back to `waiting`), and APPROVED by a human on
    `/queue/templates/` (`queue.approve_template` / `unapprove_template`, one
    guarded UPDATE each). Approving a template approves its text once: it
    creates no draft and sends nothing, and `queue.approve` still moves
    exactly one `drafts` row.

    `TemplatesAdmin` is view-only: the admin has no approve button because
    approval has its own page.

    The key is the surrogate `bigserial`; the (campaign, name) uniqueness of
    `templates_campaign_name_uniq` is deliberately not declared as a Django
    `unique_together`: no form here ever writes a row, and `managed = False`
    keeps Django out of the DDL either way. `models.PROTECT` is the mirror of
    the plain `REFERENCES campaigns(id)` — the same choice `Drafts.campaign`
    explains: deleting a campaign that still has templates is refused by the
    database, so the admin must refuse it with the rows named.
    """

    id = models.BigAutoField(primary_key=True)
    campaign = models.ForeignKey(
        Campaigns, models.PROTECT, db_column='campaign_id', verbose_name='campaign'
    )
    name = models.TextField(verbose_name='name')
    network = models.TextField(choices=network_choices, verbose_name='network')
    kind = models.TextField(choices=DRAFT_KIND_CHOICES, verbose_name='type')
    body = models.TextField(verbose_name='text')
    status = models.TextField(
        choices=TEMPLATE_STATUS_CHOICES, default='waiting', verbose_name='status'
    )
    approved_at = models.DateTimeField(blank=True, null=True, verbose_name='approved')
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'templates'
        verbose_name = 'template'
        verbose_name_plural = 'templates'

    def __str__(self):
        return f'{self.name} [{self.status}]'


class ContactPoints(models.Model):
    """A way to reach a person: a channel and an address, read here and written by `soc contact`.

    Written by hand to the same conventions as `Templates`. `schema.sql` says
    what the table is: `person` names the people row the address belongs to,
    `channel` is a lowercase channel name that is a row of `channels`
    (`contact_points_channel_fkey`; `email`, ...), and an
    address belongs to exactly one person (`contact_points_channel_address_uniq`,
    unique on the channel and the lower-cased address). `status` is the contact
    point's own state and nothing sets it automatically; `soc contact` owns the
    rules for moving it, which is why `ContactPointsAdmin` is view-only.

    The model exists so that Django's delete collector can see the reference.
    `contact_points.person` is a plain `REFERENCES people(id)` with no ON
    DELETE, so before this class existed the admin offered a confirm page for
    deleting a person who had a contact point and the database then refused it
    as a bare 500. `models.PROTECT` is the mirror of that refusal, the choice
    `Drafts.target_person` explains: the admin refuses with the rows named.

    The key is the surrogate `bigserial`. The (channel, lower(address))
    uniqueness is an expression index and is deliberately not declared on the
    model: no form here ever writes a row, and `managed = False` keeps Django
    out of the DDL either way.

    `soc migrate` backfills, and `soc person`, `bin/import.mjs` and the admin's People add
    form (`PeopleAdmin.save_model`) file for each new person, one contact
    point per person on the person's own network (`people.network`; address is the trimmed profile, else the person
    id), so a person normally has at least one; `people.network` is untouched.

    `addon` is who filed the contact point (`soc contact --addon <name>`), as on
    `Posts.addon`: a claim the add-on states about itself, NULL when none was named,
    `editable=False` and `PROTECT`.
    """

    id = models.BigAutoField(primary_key=True)
    person = models.ForeignKey(
        People, models.PROTECT, db_column='person', verbose_name='person'
    )
    channel = models.TextField(verbose_name='channel')
    address = models.TextField(verbose_name='address')
    label = models.TextField(blank=True, null=True, verbose_name='label')
    status = models.TextField(
        choices=CONTACT_POINT_STATUS_CHOICES, default='active', verbose_name='status'
    )
    status_reason = models.TextField(blank=True, null=True, verbose_name='status reason')
    # Who filed the contact point (`soc contact --addon <name>`), as `Posts.addon`: NULL when
    # none was named, a record read in the changelist and on no form, `PROTECT` likewise.
    addon = models.ForeignKey(
        'Addons',
        models.PROTECT,
        db_column='addon',
        blank=True,
        null=True,
        editable=False,
        verbose_name='add-on',
    )
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'contact_points'
        verbose_name = 'contact point'
        verbose_name_plural = 'contact points'

    def __str__(self):
        return f'{self.channel}: {self.address}'


class Addons(models.Model):
    """An add-on: a program that sends approved work and reports back.

    Written by hand to the same conventions as `Campaigns`, and declared
    here rather than where `schema.sql` declares the table (after `leads`)
    because two models below name this class: `Drafts.fail_addon` and
    `Interactions.addon`.

    The key is the name the add-on passes as `soc approved --addon <name>`,
    exactly as in `schema.sql`: an add-on identifies itself by it, so the
    table carries no surrogate id to look up first. `enabled` is the
    operator's central stop for a misbehaving add-on and `daily_cap` /
    `min_gap_min` are the dial between that stop and all the work; all three
    are read at the one place work leaves Scout
    (`bin/soc.mjs#commands.approved`) and written by the one command that
    owns the registry (`soc addon`). This app writes exactly three things here,
    both through the staff-only `/queue/addons/`: `enabled`, `disabled_reason`
    and `disabled_at` by Pause / Resume (`social.queue.pause_addon` /
    `resume_addon`, the web twin of `soc addon --enabled false|true`), and
    both limits together by Set limits (`social.queue.set_addon_limits`, the
    twin of `--daily-cap` / `--min-gap-min`), and `note` alone by Save note
    (`social.queue.set_addon_note`, the twin of `--note` that can also clear
    it). It never writes a new row, and its `AddonsAdmin` is view-only. `note` is one line about what the add-on does, and
    `disabled_reason` / `disabled_at` say why it is paused and since when:
    written when `enabled` goes false, cleared when it goes true again, so an
    active row carries neither.

    The two limits carry the same three states as a campaign's — NULL is "no
    limit of this kind", `0` a measured zero, `n` the ceiling — and
    `MinValueValidator(0)` is the model's half of the column's CHECK. No form
    here runs it today (the admin is view-only); it stays because it states
    the constraint the database enforces, as it does on `Campaigns`, so a
    `full_clean` refuses what the database would.

    No credential column, by decision (`schema.sql`): an add-on's keys live
    with the add-on, never in this database. This model is where a later
    column would land, which is why the decision is repeated here.
    """

    name = models.TextField(primary_key=True)
    enabled = models.BooleanField(default=True, verbose_name='enabled')
    note = models.TextField(blank=True, null=True, verbose_name='note')
    disabled_reason = models.TextField(
        blank=True, null=True, verbose_name='why it is paused'
    )
    disabled_at = models.DateTimeField(blank=True, null=True, verbose_name='paused')
    daily_cap = models.IntegerField(
        null=True, blank=True, validators=[MinValueValidator(0)], verbose_name='daily cap'
    )
    min_gap_min = models.IntegerField(
        null=True,
        blank=True,
        validators=[MinValueValidator(0)],
        verbose_name='minimum gap (minutes)',
    )
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'addons'
        verbose_name = 'add-on'
        verbose_name_plural = 'add-ons'

    def __str__(self):
        # The state rides the label the way a campaign's does: `__str__` is
        # what the detail page's title and breadcrumb say, and a paused add-on
        # is the row an operator is usually looking for.
        return f'{self.name} [{"active" if self.enabled else "paused"}]'


class Channels(models.Model):
    """A channel: the vocabulary a `network` (or a contact point's `channel`) is drawn from.

    One row per channel, named once: `name` is the token an operator speaks and
    the value the `network` columns of `people`, `drafts`, `interactions` and
    `templates` store (and, by shape, `contact_points.channel`); `label` is its
    human-readable form. Written by `soc channel` (an idempotent add or
    relabel), by SQL (`insert into channels`) or by the backup restore, never
    by this app: nothing sends on a channel, the table is vocabulary storage,
    and `ChannelsAdmin` is view-only.

    ⚠️ Deliberately NOT a foreign-key target on the Django side. `schema.sql`
    holds the FKs from the four `network` columns to `channels(name)`; those
    four fields stay plain text with `choices=network_choices` — a cached raw
    cursor read of this very table (an uncached read costs a query per
    rendered row: 128 statements against 18 on a changelist) — so this model
    exists to be READ by the admin, not to be reached through a relation.
    """

    name = models.TextField(primary_key=True)
    label = models.TextField(verbose_name='label')
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')

    class Meta:
        managed = False
        db_table = 'channels'
        verbose_name = 'channel'
        verbose_name_plural = 'channels'

    def __str__(self):
        return f'{self.label} ({self.name})'


class Posts(models.Model):
    """A post, comment or repost stored for a person: read here and written by `soc post`.

    Written by hand to the same conventions as `ContactPoints`. `schema.sql`
    says what the table is: `person` names the people row the post belongs to,
    `url` is the post's own address (unique, `posts_url_uniq`; `soc post`
    upserts on it), and `kind` is `post`, `comment` or `repost`.

    The nullable columns say "not observed" with NULL and nothing else:
    `published_at` is never defaulted to now (`collected_at` is when WE stored
    the row, a different fact), and `reactions` / `comments` are the counts as
    last seen, so NULL is "not observed" and 0 is "observed zero".

    `addon` is who filed the row (`soc post --addon <name>`): a claim the
    add-on states about itself, last writer wins, NULL when none was named.
    `editable=False` as on `Interactions.addon`: a record, read in the
    changelist and on no form, `PROTECT` likewise.

    The model exists so that Django's delete collector can see the reference.
    `posts.person` is a plain `REFERENCES people(id)` with no ON DELETE, so
    before this class existed the admin offered a confirm page for deleting a
    person who had a post and the database then refused it as a bare 500.
    `models.PROTECT` is the mirror of that refusal, as on `ContactPoints.person`.
    """

    id = models.BigAutoField(primary_key=True)
    person = models.ForeignKey(
        People, models.PROTECT, db_column='person', verbose_name='person'
    )
    url = models.TextField(verbose_name='link')
    kind = models.TextField(choices=POST_KIND_CHOICES, verbose_name='kind')
    text = models.TextField(blank=True, null=True, verbose_name='text')
    # NULL = the date was not observed; never defaulted.
    published_at = models.DateTimeField(blank=True, null=True, verbose_name='published')
    # NULL = not observed, 0 = observed zero. The schema CHECKs both >= 0.
    reactions = models.PositiveIntegerField(blank=True, null=True, verbose_name='reactions')
    comments = models.PositiveIntegerField(blank=True, null=True, verbose_name='comments')
    # What a comment or repost answers or repeats, when known.
    parent_url = models.TextField(blank=True, null=True, verbose_name='parent link')
    collected_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='collected')
    addon = models.ForeignKey(
        Addons,
        models.PROTECT,
        db_column='addon',
        blank=True,
        null=True,
        editable=False,
        verbose_name='add-on',
    )

    class Meta:
        managed = False
        db_table = 'posts'
        verbose_name = 'post'
        verbose_name_plural = 'posts'

    def __str__(self):
        return f'{self.kind}: {self.url}'


class Drafts(models.Model):
    id = models.BigAutoField(primary_key=True)
    network = models.TextField(choices=network_choices, verbose_name='network')
    kind = models.TextField(choices=DRAFT_KIND_CHOICES, verbose_name='type')
    status = models.TextField(
        choices=DRAFT_STATUS_CHOICES, default='waiting', verbose_name='status'
    )
    # `models.PROTECT` on this and the six foreign keys below is the mirror of
    # what `schema.sql` does: none of its `REFERENCES` clauses carries an
    # `ON DELETE`, so every one of them is `NO ACTION` — the database's answer
    # to deleting a referenced row is, and stays, *refuse*. `inspectdb` emits
    # `DO_NOTHING`, which means "issue no related query and raise nothing", so
    # the admin saw no obstacle, rendered the confirm button and sent the
    # `DELETE` straight into an `IntegrityError` — an HTTP 500 on the ops
    # surface. `PROTECT` is that same refusal expressed where Django can act on
    # it: `admin.utils.NestedObjects.collect` catches `ProtectedError` into its
    # `protected` list and the delete views (`options.ModelAdmin.delete_view`,
    # `actions.delete_selected`) then refuse without touching the database and
    # name the rows standing in the way. `on_delete` is consulted only on
    # delete, so nothing else about these fields changes, and `managed = False`
    # keeps Django out of DDL either way.
    target_person = models.ForeignKey(
        People,
        models.PROTECT,
        db_column='target_person',
        blank=True,
        null=True,
        verbose_name='recipient',
    )
    # The campaign this draft belongs to. Nullable, like the column: a draft
    # written before campaigns existed names none, and that is not an error.
    # `PROTECT` for the same reason as the foreign key above — `campaign_id`
    # carries no `ON DELETE`, so the database refuses to delete a campaign a
    # draft still points at, and the admin must refuse with the rows named
    # rather than render a confirm button over an `IntegrityError`.
    campaign = models.ForeignKey(
        Campaigns,
        models.PROTECT,
        db_column='campaign_id',
        blank=True,
        null=True,
        verbose_name='campaign',
    )
    target_url = models.TextField(blank=True, null=True, verbose_name='where to publish')
    target_note = models.TextField(blank=True, null=True, verbose_name='what it is about and for whom')
    body = models.TextField(verbose_name='text')
    facts = models.TextField(blank=True, null=True, verbose_name='facts and sources')
    question = models.TextField(blank=True, null=True, verbose_name='question for the approver')
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')
    approved_at = models.DateTimeField(blank=True, null=True, verbose_name='approved')
    sent_at = models.DateTimeField(blank=True, null=True, verbose_name='sent')
    sent_url = models.TextField(blank=True, null=True, verbose_name='link to the publication')
    skip_reason = models.TextField(blank=True, null=True, verbose_name='rejection reason')
    # The last send attempt that did NOT go out, reported by `soc failed` (see
    # `schema.sql`). Nullable like the columns, and read-only in practice: no
    # surface in this app writes them, and nothing clears them on re-approval —
    # which is why the queue card labels the reason as the *last* attempt's
    # rather than as a live state. `fail_reason` is a sibling of `skip_reason`
    # above and is deliberately not the same thing: `skip_reason` is the
    # approver's own decline on a `skipped` draft, this one is a machine's
    # failure report on a draft that went back to `waiting`.
    fail_reason = models.TextField(blank=True, null=True, verbose_name='last failure reason')
    failed_at = models.DateTimeField(blank=True, null=True, verbose_name='failed')
    # The author of that record, the third column `soc failed` writes: WHO
    # reported the last attempt, on the same last-attempt terms as the two
    # above — overwritten by the next report, an unattributed report after an
    # attributed one sets it back to NULL, and nothing clears it on
    # re-approval. `editable=False` because attribution is a record and not a
    # field for an operator to type: `soc failed` is its only writer, and this
    # table's admin is view-only anyway. `PROTECT` for the reason as
    # `campaign` above — `fail_addon` carries no `ON DELETE`.
    fail_addon = models.ForeignKey(
        Addons,
        models.PROTECT,
        db_column='fail_addon',
        blank=True,
        null=True,
        editable=False,
        verbose_name='who reported the last failure',
    )

    class Meta:
        managed = False
        db_table = 'drafts'
        verbose_name = 'draft'
        verbose_name_plural = 'drafts'

    def __str__(self):
        return f'#{self.id} {self.network}/{self.kind} [{self.status}]'


class Interactions(models.Model):
    id = models.TextField(primary_key=True)
    # Kept as text: timestamps here are sometimes approximate (a leading "~").
    ts = models.TextField(verbose_name='when')
    network = models.TextField(choices=network_choices, verbose_name='network')
    direction = models.TextField(
        choices=INTERACTION_DIRECTION_CHOICES, verbose_name='direction'
    )
    kind = models.TextField(verbose_name='type')
    # No foreign key in schema.sql: this column is free-form in the database.
    person = models.TextField(blank=True, null=True, verbose_name='person')
    post_url = models.TextField(blank=True, null=True, verbose_name='link')
    parent_url = models.TextField(blank=True, null=True, verbose_name='parent link')
    in_reply_to = models.ForeignKey(
        'self',
        models.PROTECT,
        db_column='in_reply_to',
        blank=True,
        null=True,
        verbose_name='in reply to',
    )
    text = models.TextField(blank=True, null=True, verbose_name='text')
    draft = models.ForeignKey(
        Drafts,
        models.PROTECT,
        db_column='draft_id',
        blank=True,
        null=True,
        verbose_name='draft',
    )
    # Legacy reference to a draft file, kept for history only.
    draft_ref = models.TextField(blank=True, null=True, verbose_name='old draft link')
    stats = models.JSONField(blank=True, null=True, verbose_name='stats')
    note = models.TextField(blank=True, null=True, verbose_name='note')
    # Who filed the report (`--addon` on `soc sent` for an out row, on `soc
    # inbound` for an in one). A CLAIM the add-on states about itself, not an
    # authenticated identity, and NULL for every row written before
    # attribution existed or filed without the flag. `editable=False` for the
    # reason as `Drafts.fail_addon`: a record, not a field to type — read on
    # the interactions changelist (`InteractionsAdmin.addon_name` and its
    # filter) and on none of this table's forms. `PROTECT` likewise.
    addon = models.ForeignKey(
        Addons,
        models.PROTECT,
        db_column='addon',
        blank=True,
        null=True,
        editable=False,
        verbose_name='add-on',
    )

    # The message's OWN campaign, written by every writer (`soc sent` copies the
    # draft's, `soc inbound` the parent out-row's, `bin/import.mjs` carries it or
    # takes a name): so a reply and an imported past contact, which have no draft,
    # still name theirs. NULL when the message names none. `editable=False`
    # because the changelist is view-only and this is a record, not a field to
    # type; `PROTECT` for the reason `Drafts.campaign` is — the database refuses
    # to delete a campaign a message still points at, and the admin must say so
    # with the rows named rather than offer a button over an `IntegrityError`.
    campaign = models.ForeignKey(
        Campaigns,
        models.PROTECT,
        db_column='campaign_id',
        blank=True,
        null=True,
        editable=False,
        verbose_name='campaign',
    )

    class Meta:
        managed = False
        db_table = 'interactions'
        verbose_name = 'interaction'
        verbose_name_plural = 'interactions'

    def __str__(self):
        return f'{self.ts} {self.network} {self.direction}/{self.kind}'


class Questions(models.Model):
    id = models.TextField(primary_key=True)
    date = models.DateField(verbose_name='date')
    # No CHECK on questions.network in schema.sql, so no choices here either.
    network = models.TextField(verbose_name='network')
    asker = models.ForeignKey(
        People,
        models.PROTECT,
        db_column='asker',
        blank=True,
        null=True,
        verbose_name='asked by',
    )
    asker_role = models.TextField(blank=True, null=True, verbose_name='asker role')
    to_us = models.BooleanField(default=False, verbose_name='asked us directly')
    question = models.TextField(verbose_name='question')
    context = models.TextField(blank=True, null=True, verbose_name='context')
    source = models.ForeignKey(
        Interactions,
        models.PROTECT,
        db_column='source',
        blank=True,
        null=True,
        verbose_name='source',
    )
    url = models.TextField(blank=True, null=True, verbose_name='link')
    topic = models.TextField(blank=True, null=True, verbose_name='topic')
    yatfa_answer = models.TextField(blank=True, null=True, verbose_name='our answer')
    status = models.TextField(blank=True, null=True, verbose_name='status')

    class Meta:
        managed = False
        db_table = 'questions'
        verbose_name = 'question'
        verbose_name_plural = 'questions'

    def __str__(self):
        return f'{self.date} {self.network}: {self.question[:60]}'


class Ledger(models.Model):
    id = models.BigAutoField(primary_key=True)
    # Kept as text, like interactions.ts.
    at = models.TextField(verbose_name='when')
    # No CHECK on ledger.network in schema.sql, so no choices here either.
    network = models.TextField(verbose_name='network')
    topic = models.TextField(verbose_name='topic')
    url = models.TextField(blank=True, null=True, verbose_name='link')
    outcome = models.TextField(blank=True, null=True, verbose_name='outcome')

    class Meta:
        managed = False
        db_table = 'ledger'
        verbose_name = 'log entry'
        verbose_name_plural = 'send log'

    def __str__(self):
        return f'{self.at} {self.network}: {self.topic}'


class Leads(models.Model):
    id = models.BigAutoField(primary_key=True)
    # OneToOne, not ForeignKey: schema.sql carries a unique index
    # (leads_person_uniq) over leads(person), so one person has one lead row.
    person = models.OneToOneField(
        People, models.PROTECT, db_column='person', verbose_name='person'
    )
    stage = models.TextField(
        choices=LEAD_STAGE_CHOICES, default='candidate', verbose_name='stage'
    )
    source_url = models.TextField(blank=True, null=True, verbose_name='found at')
    pain = models.TextField(blank=True, null=True, verbose_name='pain, in their words')
    next_step = models.TextField(blank=True, null=True, verbose_name='next step')
    # Mapped READ-ONLY: `editable=False` keeps it off the forms, and the `leads_stage_at`
    # trigger (schema.sql) discards any value written to it (it sets now() only when `stage`
    # changes, and keeps the old value otherwise), so the admin's full-row UPDATE cannot move it.
    stage_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='in stage since')
    created_at = models.DateTimeField(db_default=Now(), editable=False, verbose_name='created')
    # Mapped READ-ONLY, on purpose: its writers are `lead.mjs stage --until` and the
    # `leads_stage_at` trigger (which nulls it when the stage moves off 'deferred'), and an
    # editable widget could submit a date beside another stage and hit
    # `leads_deferred_until_check`. The admin's full-row UPDATE writes the loaded value back;
    # when the same save moves the stage on, the trigger still ends with the date NULL.
    deferred_until = models.DateField(
        blank=True, null=True, editable=False, verbose_name='due back'
    )
    updated_at = models.DateTimeField(auto_now=True, verbose_name='updated')

    class Meta:
        managed = False
        db_table = 'leads'
        verbose_name = 'lead'
        verbose_name_plural = 'leads'

    def __str__(self):
        return f'{self.person_id} [{self.stage}]'
