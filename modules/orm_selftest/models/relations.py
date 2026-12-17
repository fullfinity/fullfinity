# SPDX-License-Identifier: Apache-2.0
"""Every relation shape, and every option that changes what one does on write or delete.

Four arities (M2O, O2O, O2M, M2M), three `on_delete` behaviours, the self-referential tree
primitive, the company edge that drives isolation, and the `clone` opt-in that decides
whether Duplicate descends. Each is declared once, so a test can name the shape it broke.
"""

from fullfinity.engine.base import *


class OrmHub(Model):
    """The parent side of everything.

    Carries a `company` because multi-company isolation is not a separate subsystem — it is
    a property of a write, and a relation whose two ends disagree about their company is
    refused at the write. That refusal needs a model that HAS the edge to be tested at all.
    """

    _verbose_name = "ORM Hub"

    name = Char(max_length=255, required=True, description="Name")
    reference = Char(max_length=64, description="Reference")
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company", related_name="orm_hubs", on_delete="CASCADE", description="Company"
    )
    # clone=True: OWNED parts with no independent life. Duplicate descends here, and the
    # allowlist test in core pins that decision.
    spokes = OneToMany("OrmSpoke", related_name="hub", clone=True, description="Spokes")
    # The default (clone=False): a relation to something with its own life. Duplicate must
    # NOT descend, which is the half that silently creates real records when it is wrong.
    observers = OneToMany("OrmObserver", related_name="hub", description="Observers")
    # The child's FK calls its reverse something else entirely (see OrmAttachment), so the
    # only reliable answer to "which column points back?" is this declaration.
    attachments = OneToMany(
        "OrmAttachment", related_name="hub", clone=True, description="Attachments"
    )
    # `through` names the join model. It is auto-created if no class declares it, but the
    # name is required — the engine will not invent one.
    tags = ManyToMany(
        "OrmTag", related_name="hubs", through="FkOrmHubTag", description="Tags"
    )
    # What `create` saw in `tags` — see `_note_tags_at_create`.
    tags_at_create = Integer(default=0, description="Tags At Create")
    # No `profile` field here. A OneToOne is declared on ONE side, like a ManyToMany:
    # `OrmProfile.hub` owns the foreign key and the engine generates this reverse from its
    # `related_name`. Declaring both sides makes two independent columns, so writing the
    # profile's `hub` leaves the hub's `profile_id` empty and the link only works one way.

    async def create(cls, records):
        result = await super().create(records)
        await result._note_tags_at_create()
        return result

    async def _note_tags_at_create(self):
        """Record how many tags the record HAD while its own `create` ran.

        A create hook is where a model reacts to what it is given, so it must see the
        record's ManyToMany values like any other field. Duplicate once linked them only
        after the create, so a hook saw an empty set and a copied product attribute line
        generated no variants. OrmSpoke does the same for an owned child.
        """
        for record in self:
            await record.fetch_related("tags")
            if record.tags:
                await record.update(tags_at_create=len(record.tags))

    def _names_on_set(self):
        """A private helper written for the SET — called on several hubs, it gets them all."""
        return [record.name for record in self]

    def _name_of_one(self):
        """A private helper written for ONE record: on a set of many it must refuse."""
        return self.name


class OrmSpoke(Model):
    """A child that is DELETED with its parent, and takes its parent's company.

    `related_field="hub__company"` rather than a user default is the rule for a child: a
    child that defaults to the creating user's company can disagree with its own parent,
    which is how a transfer ended up in one company with its moves in another.
    """

    _verbose_name = "ORM Spoke"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub", required=True, related_name="spokes", on_delete="CASCADE", description="Hub"
    )
    sequence = Integer(default=10, description="Sequence")
    quantity = Float(default=1.0, description="Quantity")
    unit_price = Float(default=0.0, description="Unit Price")
    company = ManyToOne(
        "Company",
        related_name="orm_spokes",
        on_delete="CASCADE",
        related_field="hub__company",
        store=True,
        description="Company",
    )
    # A ManyToMany on an OWNED child: Duplicate copies it with the child, and the child's
    # own `create` must see it (see OrmHub._note_tags_at_create).
    tags = ManyToMany(
        "OrmTag", related_name="spokes", through="FkOrmSpokeTag", description="Tags"
    )
    tags_at_create = Integer(default=0, description="Tags At Create")
    # A ManyToMany INTO the clone, across collections: a spoke names attachments of its own
    # hub (a line naming one of its document's files). Spokes are copied before attachments,
    # so a copy linked in its create could only name the ORIGINAL hub's — which the
    # validator below refuses, as the bill's operations refuse another bill's.
    attachments_used = ManyToMany(
        "OrmAttachment", related_name="used_by_spokes", through="FkOrmSpokeAttachment",
        description="Attachments Used",
    )
    # And within its own collection: a spoke following others of the same hub.
    follows = ManyToMany(
        "OrmSpoke", related_name="followed_by", through="FkOrmSpokeFollows",
        description="Follows",
    )

    @Model.validate("attachments_used", "follows")
    async def validate_links_stay_on_the_hub(self):
        await self.fetch_related("attachments_used", "follows")
        for other in [*(self.attachments_used or []), *(self.follows or [])]:
            if other.hub_id != self.hub_id:
                raise ValidationError("A spoke may only name records of its own hub.")

    async def create(cls, records):
        result = await super().create(records)
        for record in result:
            await record.fetch_related("tags")
            if record.tags:
                await record.update(tags_at_create=len(record.tags))
        return result


class OrmLeaf(Model):
    """A child whose company is DERIVED and not stored — `related_field` with `store=False`,
    the shape most document lines use. Read isolation follows the path to the parent's
    column; it used to skip a non-stored company, so these rows were readable across
    companies while their hub was not."""

    _verbose_name = "ORM Leaf"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub", required=True, related_name="leaves", on_delete="CASCADE", description="Hub"
    )
    company = ManyToOne(
        "Company",
        related_name="orm_leaves",
        on_delete="SET NULL",
        related_field="hub__company",
        store=False,
        description="Company",
    )


class OrmLink(Model):
    """A row with NO company, OWNED by two records (it cascades with each). It is visible
    only where both owners are — a link touching another company's record is that company's
    data too. Nothing is declared: ownership is read off the cascading relations."""

    _verbose_name = "ORM Link"

    name = Char(max_length=255, required=True, description="Name")
    left = ManyToOne(
        "OrmHub", required=True, related_name="left_links", on_delete="CASCADE", description="Left"
    )
    right = ManyToOne(
        "OrmHub", required=True, related_name="right_links", on_delete="CASCADE", description="Right"
    )


class OrmAttachment(Model):
    """A child whose foreign key carries its OWN `related_name`, different from the
    collection that owns it.

    The ordinary case is a matched pair — `OrmHub.spokes` / `OrmSpoke.hub` — where each side
    names the other, and inferring one from the other happens to work. This is the case
    where it does not: `image_links` is what the FK calls its reverse, while the hub reaches
    these rows through `attachments`. Real models do this whenever one foreign key is shared
    by several parent collections, and writing to such a collection used to fail outright
    with "Could not determine the foreign key field".
    """

    _verbose_name = "ORM Attachment"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub",
        related_name="image_links",      # NOT `attachments` — deliberately mismatched
        on_delete="CASCADE",
        description="Hub",
    )


class OrmObserver(Model):
    """Points at a hub but survives it — the `SET NULL` side.

    A record with its own state that merely REFERENCES the hub. Deleting the hub must
    blank the link and leave this row standing; cloning the hub must not produce a second
    one of these.
    """

    _verbose_name = "ORM Observer"
    # An ORM fixture: `state` is a plain field the relation tests round-trip, not a
    # workflow. The freeze primitive is exercised by its own zoo model (computes.py).
    _controlled_edits = []

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub", related_name="observers", on_delete="SET NULL", description="Hub"
    )
    state = Selection(choices=["Open", "Closed"], default="Open", description="State")


class OrmAnchor(Model):
    """Blocks the delete — the `RESTRICT` side.

    The third on_delete behaviour, and the only one that turns a delete into a refusal
    rather than a cascade. Without a model declaring it, nothing proves the refusal fires.
    """

    _verbose_name = "ORM Anchor"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub", related_name="anchors", on_delete="RESTRICT", description="Hub"
    )


class OrmTag(Model):
    """The far side of a ManyToMany — the one relation stored in its own table.

    M2M is the shape where a bare list default is silently discarded (the value must be
    command notation), so the default here is deliberately written the correct way and the
    test asserts it actually landed in the join table rather than only in memory.
    """

    _verbose_name = "ORM Tag"

    # No `hubs` field is declared here. A ManyToMany is declared ONCE — the engine
    # generates the reverse from `related_name`, and declaring both sides makes two
    # independent relations, each demanding its own through table.
    name = Char(max_length=255, required=True, description="Name")


class OrmProfile(Model):
    """The far side of a OneToOne."""

    _verbose_name = "ORM Profile"

    name = Char(max_length=255, required=True, description="Name")
    hub = OneToOne(
        "OrmHub", related_name="profile", on_delete="CASCADE", description="Hub"
    )
    headline = Char(max_length=128, description="Headline")


class OrmNode(Model):
    """The tree primitive: a self-referential ManyToOne opted into `_parent_field`.

    Declaring it maintains an indexed `parent_path` and adds a cycle guard, which is what
    subtree filters key on. Hand-rolling either is the thing the primitive exists to
    prevent, so the tests here assert the path is maintained across a REPARENT, not just at
    create — a stale path is a subtree query that silently returns the wrong rows.
    """

    _verbose_name = "ORM Node"
    _parent_field = "parent"

    name = Char(max_length=255, required=True, description="Name")
    parent = ManyToOne(
        "OrmNode", related_name="children", on_delete="CASCADE", description="Parent"
    )
    children = OneToMany("OrmNode", related_name="parent", description="Children")
