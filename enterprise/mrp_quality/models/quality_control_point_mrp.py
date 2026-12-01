# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class QualityControlPointMrp(Model):
    """Adds the manufacturing binding mode to a control point: instead of a control location,
    it fires on a specific operation or work center. A point uses one binding mode or the other."""

    __inherit__ = "QualityControlPoint"

    _selection_add = {"applies_to": ["Work Orders"]}
    # `applies_to` is required, so a control point left on "Work Orders" once manufacturing
    # quality is gone would be unwritable. It falls back to the base scope — the point keeps
    # checking goods at a control location instead of at a work order.
    _selection_ondelete = {"applies_to": {"Work Orders": "Inventory"}}

    operation = ManyToOne(
        "BomOperation",
        related_name="quality_control_points",
        description="Operation",
        hint="Fire this check when a work order for this operation starts.",
        on_delete="CASCADE",
    )
    work_center = ManyToOne(
        "WorkCenter",
        related_name="quality_control_points",
        description="Work Center",
        on_delete="CASCADE",
    )

    def has_alternate_binding(self):
        """A point set to Work Orders fires on an operation, so it must not also be swept up
        by the inventory fallback that treats a blank control location as "every warehouse's
        Quality Control location". Keyed on the declared mode rather than inferred from
        whichever FK happens to be filled — the author says which mechanism they meant."""
        return self.applies_to == "Work Orders"

    @Model.ui_effect("applies_to")
    async def apply_binding_mode(self):
        """Clear the manufacturing binding when the mode switches away from Work Orders.

        Base clears the fields IT owns on the same switch; this bridge owns the other side,
        so without it a point switched back to Inventory keeps an operation the form no
        longer shows — which the binding validator now (correctly) refuses to save, leaving
        the author staring at an error about a field they can't see.
        """
        await super().apply_binding_mode()
        if self.applies_to != "Work Orders":
            self.operation = None
            self.work_center = None

    @Model.validate("applies_to", "operation", "work_center")
    async def validate_work_order_binding(self):
        """Both halves of the manufacturing binding have to agree, because generation matches
        on the DECLARED mode (`matches_binding`) and ignores whichever FK happens to be set.

        - A Work Orders point naming neither an operation nor a work center fires nowhere —
          the same silent no-op a blank control location used to be.
        - The mirror image is just as silent and easier to hit from the API/seed data: naming
          an operation or work center while the point still says Inventory. The form hides
          the fields so the author believes they armed it, work orders never generate a
          check, and the omission only surfaces as "quality isn't running" months later.
        """
        if self.applies_to == "Work Orders":
            if not (self.operation_id or self.work_center_id):
                raise ValidationError(
                    t(
                        "Choose an Operation or a Work Center — a Work Orders control point "
                        "needs one of them to fire on."
                    )
                )
            return
        if self.operation_id or self.work_center_id:
            raise ValidationError(
                t(
                    "This control point names an Operation or Work Center but applies to "
                    "{mode}, so it would never fire on a work order. Set Applies To to "
                    "'Work Orders', or clear the Operation and Work Center.",
                    mode=self.applies_to,
                )
            )

    @Model.calculate("control_location", "operation", "work_center")
    async def calc_applies_at(self):
        """Report the manufacturing binding when there is one; otherwise defer to the
        inventory resolution."""
        fallback = None
        for record in self:
            if record.operation_id or record.work_center_id:
                binding = record.operation or record.work_center
                record.applies_at = binding.name if binding else None
                continue
            if record.control_location_id:
                record.applies_at = record.control_location.name
                continue
            if fallback is None:
                fallback = await self._quality_locations_label()
            record.applies_at = fallback
