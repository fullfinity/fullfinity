# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class EcoLine(Model):
    """A single proposed change on an Engineering Change Order: add, remove, or
    update a component line or an operation on the BOM. Applying the ECO turns
    these into real lines/operations on the new revision.

    A line is a tagged union: `target` picks the element kind (component or
    operation) and `change_action` picks the verb, and between them only a handful
    of the fields below carry meaning on any given row. `_missing_field_label`
    names the one field the chosen combination cannot do without, and the validator
    enforces it at the write — an incomplete line is refused when it is saved
    rather than silently skipped when the ECO is applied. The grid mirrors the same
    matrix as `not_applicable` rules, so the cells that carry no meaning on a row
    are struck out instead of sitting blank and inviting input.
    """

    _verbose_name = "ECO Change"
    _order_by = ["sequence ASC", "id ASC"]

    # The lines ARE the proposal, so they freeze exactly when their ECO does. The parent's
    # own rule locks the embedded grid in the form, but that is a UI affordance over a
    # separate model — without this, a direct write to a line would edit an approved
    # proposal without touching the ECO at all, which is the hole the ECO freeze exists to
    # close.
    # Reads the STORED mirror below, not `eco__state`. A freeze condition is evaluated
    # against the record's own loaded data, so a relation-walking condition depends on that
    # relation happening to be loaded on whatever record is being written — and an unloaded
    # relation reads as None, which makes the rule quietly evaluate to "not frozen". A
    # freeze that fails open is worse than none, because it looks enforced.
    _controlled_edits = [{
        "id": "eco_submitted",
        "condition": "Q(eco_state__in=['In Review', 'Approved', 'Applied', 'Cancelled'])",
        "message": "This change order is no longer a draft. Reset it to draft to edit its "
                   "changes.",
    }]

    eco = ManyToOne(
        "EngineeringChangeOrder",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="ECO",
    )
    # Stored mirror of the parent's lifecycle state, kept solely so the freeze rule above
    # can read it as a plain field on this record. Never shown — it is machinery, not data
    # a user enters or reads here.
    eco_state = Selection(
        choices=["Draft", "In Review", "Approved", "Applied", "Cancelled"],
        related_field="eco__state",
        store=True,
        readonly=True,
        description="Change Order Status",
    )
    sequence = Integer(default=10, description="Sequence")
    target = Selection(
        choices=["Component", "Operation"],
        default="Component",
        description="Element",
    )

    async def get_display_name(self):
        # No name of its own — read as the change it makes ("Add · Dock Station"),
        # so a line identifies itself in a chatter entry or a picker without the
        # reader having to open it.
        for record in self:
            if record.target == "Operation":
                await record.fetch_related("bom_operation")
                label = record.operation_name or (
                    record.bom_operation.name if record.bom_operation else ""
                )
            else:
                await record.fetch_related("component_variant", "bom_line")
                subject = record.component_variant
                if not subject and record.bom_line:
                    await record.bom_line.fetch_related("component_variant")
                    subject = record.bom_line.component_variant
                label = subject.name if subject else ""
            record.display_name = f"{record.change_action} · {label}" if label else str(record.id)
    change_action = Selection(
        choices=["Add", "Remove", "Update"],
        default="Add",
        description="Action",
    )

    # --- Component changes ---
    component_variant = ManyToOne(
        "ProductVariant",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Component",
        hint="The component to add (for Add/Update).",
        searchable=True,
    )
    bom_line = ManyToOne(
        "BomLine",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Existing Component Line",
        hint="The current BOM line to remove or update.",
        filter="Q(bom=_parent.bom)",
    )
    quantity = Float(
        default=1.0,
        description="Quantity",
        hint="New quantity for the component (for Add/Update).",
        precision="uom__rounding",
        suffix_field="uom",
    )

    # --- Operation changes ---
    bom_operation = ManyToOne(
        "BomOperation",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Existing Operation",
        hint="The current operation to remove or update.",
        filter="Q(bom=_parent.bom)",
    )
    operation_name = Char(max_length=255, description="Operation Name", searchable=True)
    work_center = ManyToOne(
        "WorkCenter",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Work Center",
    )
    duration_per_unit = Float(description="Duration per Unit (min)")

    note = Char(max_length=255, description="Note")

    # =========================================================================
    # COMPLETENESS
    # =========================================================================

    def _missing_field_label(self):
        """The label of the one field this line's (element, action) pair cannot do
        without, or None when the line is complete. Kept as explicit branching —
        every combination is spelled out, so adding an action forces a decision
        here rather than silently defaulting to "valid"."""
        if self.target == "Component":
            if self.change_action == "Add":
                return None if self.component_variant_id else "Component"
            # Remove/Update both act on a line that already exists on the BOM.
            return None if self.bom_line_id else "Existing Component"
        if self.change_action == "Add":
            return None if self.work_center_id else "Work Center"
        return None if self.bom_operation_id else "Existing Operation"

    @Model.validate("target", "change_action", "component_variant", "bom_line",
                    "bom_operation", "work_center", "quantity")
    async def validate_line_is_actionable(self):
        """Refuse a line the apply could not carry out.

        Without this, `action_apply`'s per-branch guards skip an incomplete line —
        so an ECO could reach Applied, cut a new BOM revision and supersede the
        current one while carrying none of the changes the engineer entered, with
        no error anywhere. Catching it at the write is the only point where the
        user still has the context to fix it."""
        missing = self._missing_field_label()
        if missing:
            raise ValidationError(t(
                "A '{action} {element}' change needs a {field}.",
                action=self.change_action, element=self.target, field=missing,
            ))

        # Quantity only means something where a component is being placed on the
        # new revision; a Remove carries none.
        if self.target == "Component" and self.change_action in ("Add", "Update"):
            if (self.quantity) <= 0:
                raise ValidationError(t(
                    "A '{action} Component' change needs a quantity above zero.",
                    action=self.change_action,
                ))

    @Model.validate("eco")
    async def validate_parent_is_a_draft(self):
        """Refuse a line ADDED to a change order that is no longer a draft.

        `_controlled_edits` freezes modification and deletion of records that already
        exist — it has nothing to say about creating a new one. Without this, an approved
        change order's existing lines are locked but a brand-new line can still be added
        to it, which alters what gets applied just as effectively as editing one.

        Declared on `eco` alone so it fires exactly where it should: on create (and on
        re-parenting), never on an ordinary edit of an existing line — which the freeze
        already governs, with a better message.

        Skipped under `elevate()`, matching what `_controlled_edits` itself does: this
        guards a *user* adding to a proposal others have already judged, not the system
        staging records. Seed and demo data legitimately builds an ECO that is already in
        review, lines and all."""
        if elevate_ctx.get():
            return
        if not self.eco_id:
            return
        # Read under elevate() so a record rule hiding the parent cannot defeat the guard.
        # Note this covers PERMISSIONS only — elevate does not lift company isolation, so a
        # parent belonging to another company is still invisible here and the check passes.
        # That is acceptable: a line can only be written against a change order the writer
        # can reach in the first place, and reaching across companies is refused upstream.
        with elevate():
            eco = await get_model("EngineeringChangeOrder").filter(id=self.eco_id).first()
        if eco and eco.state != "Draft":
            raise ValidationError(t(
                "This change order is {state}, so its changes can no longer be added to. "
                "Reset it to draft first.",
                state=eco.state,
            ))

    @Model.validate("bom_line", "bom_operation", "eco")
    async def validate_targets_the_ecos_bom(self):
        """An existing line/operation must belong to the BOM this ECO changes.

        The pickers filter on the parent's BOM, but that is a client-side
        convenience — a record written through the API or carried over by a
        duplicate can still point at another BOM's line, and `action_apply` would
        match it against nothing and silently drop the change."""
        if not self.eco_id or not (self.bom_line_id or self.bom_operation_id):
            return
        # Elevated for the same reason as the guard above — permissions only; see the note
        # there about company isolation.
        with elevate():
            eco = await get_model("EngineeringChangeOrder").filter(id=self.eco_id).first()
            if not eco or not eco.bom_id:
                return
            line = (await get_model("BomLine").filter(id=self.bom_line_id).first()
                    if self.bom_line_id else None)
            op = (await get_model("BomOperation").filter(id=self.bom_operation_id).first()
                  if self.bom_operation_id else None)
        if self.bom_line_id:
            if line and line.bom_id != eco.bom_id:
                raise ValidationError(
                    "The selected component line belongs to a different bill of materials "
                    "than the one this change order targets."
                )
        if self.bom_operation_id:
            if op and op.bom_id != eco.bom_id:
                raise ValidationError(
                    "The selected operation belongs to a different bill of materials "
                    "than the one this change order targets."
                )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="eco_lines",
        description="Unit of Measure",
        related_field="component_variant__uom",
        store=False,
        on_delete="SET NULL",
    )
