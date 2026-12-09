# SPDX-License-Identifier: Apache-2.0
"""Derived values: computes, mirrors and aggregates — the half of the ORM that has to
notice a write somewhere ELSE.

This is where the defects concentrated, and the reason is structural. A plain column is
wrong only if the write that set it was wrong; a derived value is wrong whenever the engine
FAILS TO NOTICE a write it should have followed. Nothing raises when a notification is
missed — the value just stays at its previous answer, in memory and in Postgres, and every
subsequent read agrees with it.

The shapes declared here are the ones that broke:

  * a compute whose dependency is a ManyToOne. Cascade detection compared the column
    spelling (`hub_id`) against a dependency map keyed by field name (`hub`), so writing
    ANY to-one registered as no trigger at all.
  * a `related_field` mirror of a BOOLEAN. The refresh was skipped whenever the mirror
    already held a value, on the reasoning that a stale one reads as null — which is true
    of every type except a NOT NULL Boolean, whose "empty" IS `False`. So Boolean mirrors
    were never refreshed, in Postgres as well as in memory.
  * a mirror through TWO hops, where the middle hop is what moved.
  * a stored compute read straight after a deferred update, before the flush.
"""

from fullfinity.engine.base import *


class OrmRollup(Model):
    """One record carrying every kind of derived field, over both a to-one and a
    collection.

    Deliberately all on one model: a mirror, an aggregate and a compute that disagree with
    each other after the same write is the interesting failure, and it can only be observed
    where all three watch the same thing.
    """

    _verbose_name = "ORM Rollup"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne(
        "OrmHub", related_name="rollups", on_delete="CASCADE", description="Hub"
    )
    lines = OneToMany(
        "OrmRollupLine", related_name="rollup", clone=True, description="Lines"
    )

    # --- mirrors -----------------------------------------------------------------
    # One hop, Char: the ordinary case, and the one that works.
    hub_name = Char(
        max_length=255, related_field="hub__name", store=True, description="Hub Name"
    )
    # One hop, BOOLEAN. A stale Char mirror reads as null and gets refilled; a stale
    # Boolean reads as False, which is a legitimate value, so the "only fill what is
    # empty" shortcut could never refresh this one. It stayed wrong on disk.
    hub_active = Boolean(
        related_field="hub__active", store=True, description="Hub Active"
    )
    # Two hops. Moving the MIDDLE link (the hub's company) must move this, even though
    # nothing wrote to either end of the path.
    hub_company_name = Char(
        max_length=255,
        related_field="hub__company__name",
        store=True,
        description="Hub Company Name",
    )
    # A mirror that is NOT stored: recomputed on every read, so it can never be stale —
    # declared to keep the two behaviours side by side. Read-only, which is the DEFAULT for
    # anything with a `related_field`: a derived value is an output.
    hub_reference = Char(
        max_length=64,
        related_field="hub__reference",
        store=False,
        description="Hub Reference",
    )
    # The same path, opted IN to write-back. `readonly=False` on a mirror is the one way to
    # make a derived field writable: assigning it pushes the value back along its path to
    # the source record. Without the explicit opt-in the assignment is correctly ignored,
    # which is the difference the tests assert side by side.
    hub_reference_rw = Char(
        max_length=64,
        related_field="hub__reference",
        store=False,
        readonly=False,
        description="Hub Reference (writable)",
    )

    # A non-stored RELATIONAL mirror — a relation resolved through a path with no column
    # of its own. `ProductPackaging.uom` (`related_field="product__uom"`) is this shape, and
    # it is the one kind of mirror the zoo had no model for: the others are all scalars.
    hub_company_live = ManyToOne(
        "Company",
        related_field="hub__company",
        store=False,
        readonly=True,
        related_name="orm_rollups_live",
        on_delete="SET NULL",
        description="Hub Company (live)",
    )

    # --- aggregates --------------------------------------------------------------
    line_count = Integer(
        aggregate=Count("lines"), store=True, description="Line Count"
    )
    approved_count = Integer(
        aggregate=Count("lines", filter=Q(approved=True)),
        store=True,
        description="Approved Count",
    )
    line_total = Float(
        aggregate=Sum("lines__amount"), store=True, description="Line Total"
    )

    # --- computes ----------------------------------------------------------------
    # Over a COLLECTION: adding, editing or removing a line must move this.
    doubled_total = Float(
        calculate="calc_doubled_total", store=True, description="Doubled Total"
    )
    # Over a TO-ONE: the dependency the cascade map failed to key correctly. Pointing the
    # rollup at a different hub must move it.
    hub_marker = Char(
        max_length=255, calculate="calc_hub_marker", store=True, description="Hub Marker"
    )
    # Over a to-one's FIELD: the hop is followed, so editing the HUB (not the rollup) must
    # move this without anything touching the rollup's own row.
    hub_shout = Char(
        max_length=255, calculate="calc_hub_shout", store=True, description="Hub Shout"
    )
    # Not stored: no column, no cascade, recomputed per read. The control case.
    live_label = Char(
        max_length=255, calculate="calc_live_label", store=False, description="Live Label"
    )
    # An EDITABLE compute: derived from the hub when nobody says otherwise, but the
    # caller's own value is an answer, not a gap. "Default from the customer, still
    # editable" — a document's payment terms or tax rule — is this shape.
    hub_default_note = Char(
        max_length=255,
        calculate="calc_hub_default_note",
        store=True,
        readonly=False,
        description="Hub Default Note",
    )
    # The same shape over a COLLECTION: tags that default from the hub's and stay the
    # caller's once given. A line's taxes — "the product's, under the order's tax rule,
    # unless somebody chose" — is this shape; it lives in a join table, not a column, so
    # every write path has to reach the join table rather than an UPDATE.
    hub_default_tags = ManyToMany(
        "OrmTag",
        related_name="rollups_defaulted",
        through="FkOrmRollupDefaultTag",
        calculate="calc_hub_default_tags",
        store=True,
        readonly=False,
        description="Hub Default Tags",
    )
    # A stored value READING the calculated collection — a line's total reads its taxes. It
    # must see the collection as it ends up, never the empty one an INSERT would.
    # REQUIRED and over a collection that can arrive in the SAME create. It cannot wait for
    # the post-insert recompute — the column is NOT NULL — so the INSERT carries a
    # provisional value, and the recompute after it gives the real one.
    line_summary = Char(
        max_length=255,
        required=True,
        calculate="calc_line_summary",
        store=True,
        description="Line Summary",
    )
    # The single-record twin: a calculated ManyToOne, and a stored value reading it in the
    # same write. A first load, or a reload because tags were written since, must not hand
    # the reader the PREVIOUS tag in place of the one just derived.
    primary_tag = ManyToOne(
        "OrmTag",
        related_name="rollups_primary",
        on_delete="SET NULL",
        calculate="calc_primary_tag",
        store=True,
        readonly=False,
        description="Primary Tag",
    )
    primary_tag_name = Char(
        max_length=255,
        calculate="calc_primary_tag_name",
        store=True,
        description="Primary Tag Name",
    )
    hub_default_tag_count = Integer(
        calculate="calc_hub_default_tag_count", store=True, description="Hub Default Tag Count"
    )

    # Not stored, yet FILTERABLE: `sql_predicate` names the method giving the SQL for its
    # True rows, so `Q(has_approved_line=True)` runs in the database instead of being refused
    # for having no column. The compute and the predicate answer the same question twice,
    # so the zoo test holds them to the same answer.
    has_approved_line = Boolean(
        calculate="calc_has_approved_line",
        store=False,
        sql_predicate="_has_approved_line_predicate",
        description="Has Approved Line",
    )

    @Model.calculate("lines", "lines__amount")
    async def calc_doubled_total(self):
        for record in self:
            record.doubled_total = sum(line.amount for line in (record.lines or [])) * 2

    @Model.calculate("hub")
    async def calc_hub_marker(self):
        for record in self:
            record.hub_marker = f"hub:{record.hub_id or 0}"

    @Model.calculate("hub__name")
    async def calc_hub_shout(self):
        for record in self:
            record.hub_shout = (record.hub.name if record.hub else "").upper()

    @Model.calculate("name")
    async def calc_live_label(self):
        for record in self:
            record.live_label = f"<{record.name}>"

    @Model.calculate("lines", "lines__approved")
    async def calc_has_approved_line(self):
        await self.fetch_related("lines")
        for record in self:
            record.has_approved_line = any(line.approved for line in (record.lines or []))

    def _has_approved_line_predicate(cls, alias):
        return (
            f"EXISTS (SELECT 1 FROM ormrollupline AS _approved "
            f"WHERE _approved.rollup_id = {alias}.id AND _approved.approved = %s)",
            [True],
        )

    @Model.calculate("hub")
    async def calc_hub_default_note(self):
        for record in self:
            record.hub_default_note = f"from:{record.hub.name}" if record.hub else None

    @Model.calculate("lines", "lines__name")
    async def calc_line_summary(self):
        await self.fetch_related("lines")
        for record in self:
            record.line_summary = f"{len(record.lines or [])} lines"

    @Model.calculate("hub")
    async def calc_primary_tag(self):
        await self.fetch_related("hub", "hub__tags")
        for record in self:
            tags = sorted(record.hub.tags or [], key=lambda t: t.name) if record.hub else []
            record.primary_tag = tags[0] if tags else None

    @Model.calculate("primary_tag")
    async def calc_primary_tag_name(self):
        await self.fetch_related("primary_tag")
        for record in self:
            record.primary_tag_name = record.primary_tag.name if record.primary_tag else ""

    @Model.calculate("hub_default_tags")
    async def calc_hub_default_tag_count(self):
        await self.fetch_related("hub_default_tags")
        for record in self:
            record.hub_default_tag_count = len(record.hub_default_tags or [])

    @Model.calculate("hub")
    async def calc_hub_default_tags(self):
        await self.fetch_related("hub", "hub__tags")
        for record in self:
            record.hub_default_tags = list(record.hub.tags or []) if record.hub else []


class OrmRollupLine(Model):
    """A line whose every write has to reach the parent — three different ways at once
    (an aggregate, a filtered aggregate and a compute)."""

    _verbose_name = "ORM Rollup Line"

    rollup = ManyToOne(
        "OrmRollup",
        required=True,
        related_name="lines",
        on_delete="CASCADE",
        description="Rollup",
    )
    name = Char(max_length=255, description="Name")
    amount = Float(default=0.0, description="Amount")
    approved = Boolean(default=False, description="Approved")


class OrmLockedNote(Model):
    """A record frozen once locked, carrying an EDITABLE compute.

    A freeze exempts computed fields because nobody writes them — but an editable compute is
    one a user DOES write. Exempted, a posted invoice's prices, terms and taxes stayed
    editable after posting.
    """

    _verbose_name = "ORM Locked Note"
    _controlled_edits = [{"exclusions": [], "condition": "Q(state='Locked')"}]

    name = Char(max_length=255, required=True, description="Name")
    state = Selection(choices=["Open", "Locked"], default="Open", description="State")
    hub = ManyToOne("OrmHub", related_name="locked_notes", on_delete="CASCADE", description="Hub")
    note = Char(
        max_length=255,
        calculate="calc_note",
        store=True,
        readonly=False,
        description="Note",
    )
    shout = Char(max_length=255, calculate="calc_shout", store=True, description="Shout")

    @Model.calculate("hub")
    async def calc_note(self):
        await self.fetch_related("hub")
        for record in self:
            record.note = f"from:{record.hub.name}" if record.hub else None

    @Model.calculate("name")
    async def calc_shout(self):
        for record in self:
            record.shout = (record.name or "").upper()

    @Model.validate("note", "hub")
    def validate_note_when_hubbed(self):
        """Reads an EDITABLE compute. Checked before the compute filled it, a create given
        only the hub was refused for a note it was about to receive."""
        if self.hub_id and not self.note:
            raise ValidationError("A note is needed once a hub is set.")

    @Model.validate("note", "hub")
    async def validate_note_names_its_hub(self):
        """The shape of a bill of materials that must belong to its product: a derived note
        names the record's OWN hub. On an update that moves the hub, the note follows it —
        judged before it did, the move was refused for the note it was about to replace."""
        if not self.note or not self.note.startswith("from:") or not self.hub_id:
            return
        await self.fetch_related("hub")
        if self.note != f"from:{self.hub.name}":
            raise ValidationError("The note names another hub.")

    @Model.validate("note")
    def validate_note_not_forbidden(self):
        """Judges ONLY the editable compute — so it runs on an update that re-derives it, as
        it would on one that wrote it."""
        if self.note and "forbidden" in self.note:
            raise ValidationError("That note is not allowed.")


class OrmSameRowCalc(Model):
    """A stored value computed from the row's OWN fields and nothing else.

    A flush writes such an edit and its recomputed value in ONE statement — the compute runs
    in memory before the write. Its sibling below is the case where that would be wrong."""

    _verbose_name = "ORM Same-Row Calc"

    name = Char(max_length=255, description="Name")
    value = Float(default=0.0, description="Value")
    doubled = Float(store=True, calculate="calc_doubled", description="Doubled")

    @Model.calculate("value")
    async def calc_doubled(self):
        for record in self:
            record.doubled = record.value * 2


class OrmQueriedCalc(Model):
    """A stored value whose compute READS THE DATABASE: the share of the table's total.

    Computed before the edit reached the database, it would read the OLD value and store a
    wrong share. The flush has to notice the query and write first, compute second."""

    _verbose_name = "ORM Queried Calc"

    name = Char(max_length=255, description="Name")
    value = Float(default=0.0, description="Value")
    share = Float(store=True, calculate="calc_share", description="Share")

    @Model.calculate("value")
    async def calc_share(self):
        total = await get_model("OrmQueriedCalc").filter().sum("value")
        for record in self:
            record.share = record.value / total if total else 0.0
