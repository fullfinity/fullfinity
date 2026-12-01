# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class QualityCheckMrp(Model):
    """Links a check to the manufacturing context it gates, and gives a failed unit the
    manufacturing exits it needs.

    Base `quality` ships the dispositions inventory alone can carry out. A check bound to
    an operation has no control location, so Scrap had nowhere to take the goods from and
    refused; and a manufactured unit has no vendor to go back to. Manufacturing already
    owns both real exits — `ManufacturingOrder.action_scrap` and `UnbuildOrder` — so this
    routes to them rather than inventing a rework document nobody else models either.
    """

    __inherit__ = "QualityCheck"

    _selection_add = {"disposition": ["Unbuild"]}

    work_order = ManyToOne(
        "WorkOrder",
        related_name="quality_checks",
        description="Work Order",
        on_delete="CASCADE",
    )
    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="quality_checks",
        description="Manufacturing Order",
        on_delete="CASCADE",
    )


    async def _scrap_source_location(self):
        """A work-order check rests nowhere nameable — the unit is on the floor, not in a
        control location. Take the manufacturing order's production location, which is
        where work-in-progress actually sits."""
        location = await super()._scrap_source_location()
        if location:
            return location
        await self.fetch_related("manufacturing_order")
        if not self.manufacturing_order:
            return None
        await self.manufacturing_order.fetch_related("production_location")
        return self.manufacturing_order.production_location

    async def action_apply_disposition(self):
        if self.disposition == "Unbuild":
            return await self.action_unbuild()
        return await super().action_apply_disposition()

    async def action_unbuild(self):
        """Take the failed unit apart and recover its components.

        Created as a Draft: unbuilding posts stock moves in both directions, and that is a
        decision the user commits on the unbuild order itself, not a side effect of
        recording a quality result.
        """
        await self.fetch_related("manufacturing_order", "product_variant", "product")
        mo = self.manufacturing_order
        if not mo:
            raise UserError(
                t(
                    "Unbuild applies to something that was manufactured — this check is not "
                    "tied to a manufacturing order."
                )
            )
        await mo.fetch_related("bom", "product_variant")
        if not mo.bom:
            raise UserError(
                t(
                    "{order} has no bill of materials, so there is no component list to "
                    "take it back to.",
                    order=mo.name or "",
                )
            )
        if (mo.qty_produced) <= 0:
            # Nothing was finished, so there is no finished unit to take apart. The
            # components were consumed and are the thing at risk — scrap covers that.
            raise UserError(
                t(
                    "{order} has not produced anything yet, so there is no finished unit to "
                    "unbuild. Scrap the affected components instead.",
                    order=mo.name or "",
                )
            )
        UnbuildOrder = get_model("UnbuildOrder")
        order = await UnbuildOrder.create([{
            "manufacturing_order": mo.id,
            "product": mo.product_id,
            "product_variant": mo.product_variant_id,
            "bom": mo.bom_id,
            "quantity": 1.0,
            "lot": self.lot_id,
        }])
        return order[0] if order else None
