# SPDX-License-Identifier: Apache-2.0
"""Records that have never been written — the half of the ORM with no table behind it.

A wizard is a transient model whose whole life is in memory. A UI effect runs against an
unsaved `new()` record on every form field change. A new-record form resolves its defaults
before anything is saved, and an editable line grid holds children whose parent has no id
yet. `Model.new()` is the single door to all of it, and none of it can be checked by
comparing a record against its row, because there is no row.

The defects that lived here, each needing exactly the shape declared below:

  * a to-one assigned an UNSAVED record was put in the FK column, which holds a foreign
    KEY — a record never written has none. The value was stored where no read looks (reads
    resolve a relation through `<name>_id`), so a line added before its parent was saved
    came out with its links empty.
  * every stored field is seeded with an empty slot so a wizard can read its own untouched
    fields, which made "not posted" indistinguishable from "posted as null". A UI effect
    posts the row being edited, not the whole record: an omitted relation must still
    resolve from the row, while a cleared one must stay cleared. They are opposite facts.
  * `fetch_related` issued a SELECT against a transient's own table.
"""

from fullfinity.engine.base import *


class OrmWizard(Model):
    """A transient parent with a transient line grid.

    No table exists for either. Anything that goes looking for one — a lazy relation load,
    a default that re-reads, a serializer walking a relation — fails with "relation does
    not exist", which is a framework defect and not the wizard's problem.
    """

    _verbose_name = "ORM Wizard"
    _transient = True

    name = Char(max_length=255, description="Name")
    hub = ManyToOne("OrmHub", related_name="wizards", on_delete="CASCADE", description="Hub")
    # Filled by the effect below, from the hub. The client applies exactly the reported
    # change set, so a field that moves without being named is a value the user never sees.
    hub_label = Char(max_length=255, description="Hub Label")
    quantity = Float(default=1.0, description="Quantity")
    total = Float(description="Total")
    lines = OneToMany("OrmWizardLine", related_name="wizard", description="Lines")

    @Model.ui_effect("hub")
    async def on_hub_change(self):
        """Two fields move, one stays. The test asserts the reported set is exactly the
        two — over-reporting overwrites what the client already holds, under-reporting
        hides a value from the user."""
        if self.hub:
            await self.fetch_related("hub")
            self.hub_label = (self.hub.name or "").upper()
        else:
            self.hub_label = None
        self.total = (self.quantity) * 10.0

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        self.total = (self.quantity) * 10.0

    # An effect normally answers with VALUES. This is the other shape: the change the user
    # made poses a question no recomputation can answer, so the effect asks the client to
    # open something instead. Naming it a name the effect can recognise keeps the zoo's
    # trigger explicit — a real one branches on the record.
    @Model.ui_effect("name")
    async def on_name_change(self):
        if self.name == "ask":
            self.request_ui_action({"type": "notify", "message": "asked"})


class OrmWizardLine(Model):
    """A transient child. Its back-reference to the parent is what its own defaults and
    effects run against — a line that cannot see its parent computes against nothing."""

    _verbose_name = "ORM Wizard Line"
    _transient = True

    wizard = ManyToOne(
        "OrmWizard", related_name="lines", on_delete="CASCADE", description="Wizard"
    )
    name = Char(max_length=255, description="Name")
    quantity = Float(default=1.0, description="Quantity")
    # Resolved from the parent — on a transient, entirely in memory.
    wizard_name = Char(
        max_length=255, related_field="wizard__name", store=False, description="Wizard Name"
    )


class OrmForm(Model):
    """A PERSISTED model driven the way a form drives one: `new()` with a partial payload,
    UI effects, then a save.

    The unposted-versus-cleared distinction only exists on this side — a payload carrying
    an `id` refers to a row, so an omitted relation has somewhere to resolve FROM and a
    cleared one has something to stay cleared against. A transient has neither.
    """

    _verbose_name = "ORM Form"

    name = Char(max_length=255, required=True, description="Name")
    hub = ManyToOne("OrmHub", related_name="forms", on_delete="SET NULL", description="Hub")
    tag = ManyToOne(
        "OrmTag", related_name="forms", on_delete="SET NULL", description="Tag"
    )
    quantity = Float(default=1.0, description="Quantity")
    total = Float(description="Total")
    notes = Text(description="Notes")

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        self.total = (self.quantity) * 3.0


class OrmGrid(Model):
    """A SAVED parent whose line grid an effect changes — the three shapes, each pinned.

    Deliberately persisted rather than transient. The interesting failures all live on the
    saved side: the children come from the database, so a collection read is rebuilt from
    the page's join index on every access and the list handed back is a throwaway. A
    transient holds its posted rows directly, which is why the same mistake used to be
    silent on one path and harmless on the other — the asymmetry is the whole reason these
    exist.

    One trigger field per shape, so an effect fires without dragging the others along.
    """

    _verbose_name = "ORM Grid"

    name = Char(max_length=255, required=True, description="Name")
    replace_token = Char(max_length=255, description="Replace Token")
    edit_token = Char(max_length=255, description="Edit Token")
    mutate_token = Char(max_length=255, description="Mutate Token")
    chain_token = Char(max_length=255, description="Chain Token")
    helper_token = Char(max_length=255, description="Helper Token")
    deep_token = Char(max_length=255, description="Deep Token")
    json_token = Char(max_length=255, description="JSON Token")
    own_json_token = Char(max_length=255, description="Own JSON Token")
    create_token = Char(max_length=255, description="Create Token")
    settings = JSON(default=lambda self: {}, description="Settings")
    # No clone=True: nothing here tests duplication, and opting a relation in is a
    # deliberate act the allowlist test exists to make someone confirm.
    lines = OneToMany("OrmGridLine", related_name="grid", description="Lines")
    names = Char(calculate="compute_names", store=False, description="Names")
    sub_total = Float(calculate="compute_sub_total", store=False, description="Sub Total")

    @Model.calculate("lines", "lines__sub_total")
    async def compute_sub_total(self):
        """Three levels: sub-line amount -> its doubled value -> the line's total -> this."""
        for record in self:
            record.sub_total = sum(line.sub_total for line in record.lines or [])

    @Model.calculate("lines", "lines__label")
    async def compute_names(self):
        """A rollup over the lines' own calculated field — two hops of dependency."""
        for record in self:
            record.names = ", ".join(line.label or "" for line in record.lines or [])

    @Model.ui_effect("replace_token")
    async def on_replace_token(self):
        """Rebuild the grid — how a template or a bill of materials fills its lines.

        Assigns rows that are different objects but the SAME COUNT, which is the case a
        length check alone would miss.
        """
        Line = get_model("OrmGridLine")
        await self.fetch_related("lines")
        self.lines = [
            await Line.new({"name": "R%d" % i}, False) for i in range(len(self.lines or []))
        ]

    @Model.ui_effect("edit_token")
    async def on_edit_token(self):
        """Move a value on a row that STAYS — the shape of a pricelist change repricing the
        lines a form holds. Reported, and what depends on it follows: the line's label, then
        the grid's rollup of the labels."""
        await self.fetch_related("lines")
        for line in self.lines or []:
            line.name = "edited"

    @Model.ui_effect("chain_token")
    async def on_chain_token(self):
        """Touch no line — set a field whose OWN effect edits them (a chain of effects)."""
        self.edit_token = "go"

    @Model.ui_effect("helper_token")
    async def on_helper_token(self):
        """Edit the lines through a method rather than in the effect's own body."""
        await self.fetch_related("lines")
        await self._rename_lines("via helper")

    async def _rename_lines(self, name):
        for line in self.lines or []:
            line.name = name

    @Model.ui_effect("deep_token")
    async def on_deep_token(self):
        """Edit the lines' OWN lines — a value two levels below the record."""
        await self.fetch_related("lines", "lines__sublines")
        for line in self.lines or []:
            for sub in line.sublines or []:
                sub.amount = sub.amount + 1.0

    @Model.ui_effect("json_token")
    async def on_json_token(self):
        """Change a line's JSON value IN PLACE — no assignment, so no setter sees it."""
        await self.fetch_related("lines")
        for line in self.lines or []:
            line.data["seen"] = True

    @Model.ui_effect("own_json_token")
    async def on_own_json_token(self):
        """The same on the record's own JSON field."""
        self.settings["seen"] = True

    @Model.ui_effect("create_token")
    async def on_create_token(self):
        """Build new rows WITHOUT their own effects (init_mode=False) — the way a template
        fills its lines. One supplies a value for an editable calculated field."""
        Line = get_model("OrmGridLine")
        self.lines = [
            await Line.new({"name": "n0"}, False),
            await Line.new({"name": "n1", "code": "KEPT"}, False),
        ]

    @Model.ui_effect("mutate_token")
    async def on_mutate_token(self):
        """Mutate the read itself. Raises — the mutation would otherwise be discarded."""
        await self.fetch_related("lines")
        self.lines.append(await get_model("OrmGridLine").new({"name": "appended"}, False))


class OrmGridLine(Model):
    """A saved child of :class:`OrmGrid`."""

    _verbose_name = "ORM Grid Line"

    grid = ManyToOne(
        "OrmGrid", related_name="lines", on_delete="CASCADE", description="Grid"
    )
    name = Char(max_length=255, description="Name")
    label = Char(max_length=255, calculate="compute_label", store=True, description="Label")
    data = JSON(default=lambda self: {}, description="Data")
    # Editable: derived from the name unless a value is supplied, which then stands.
    code = Char(max_length=255, calculate="compute_code", store=True, readonly=False, description="Code")

    @Model.calculate("name")
    async def compute_code(self):
        for record in self:
            record.code = (record.name or "").lower()
    sublines = OneToMany("OrmGridSubline", related_name="line", description="Sub-lines")
    sub_total = Float(calculate="compute_sub_total", store=True, description="Sub Total")

    @Model.calculate("sublines", "sublines__doubled")
    async def compute_sub_total(self):
        for record in self:
            record.sub_total = sum(sub.doubled for sub in record.sublines or [])

    @Model.calculate("name")
    async def compute_label(self):
        for record in self:
            record.label = (record.name or "").upper()


class OrmGridSubline(Model):
    """A line of an :class:`OrmGridLine` — the grandchild an effect on the grid can reach."""

    _verbose_name = "ORM Grid Sub-line"

    line = ManyToOne(
        "OrmGridLine", related_name="sublines", on_delete="CASCADE", description="Line"
    )
    amount = Float(description="Amount")
    doubled = Float(calculate="compute_doubled", store=True, description="Doubled")

    @Model.calculate("amount")
    async def compute_doubled(self):
        for record in self:
            record.doubled = record.amount * 2.0
