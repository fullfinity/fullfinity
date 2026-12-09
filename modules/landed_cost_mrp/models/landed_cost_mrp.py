# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class LandedCostMrp(Model):
    """Lets a landed cost target manufacturing orders — distributing charges over
    the value of each MO's finished goods, exactly as it does over received goods.
    """

    __inherit__ = "LandedCost"

    manufacturing_orders = ManyToMany(
        "ManufacturingOrder",
        related_name="landed_costs",
        through="FkLandedCostManufacturingOrder",
        description="Manufacturing Orders",
        clone=False,
        searchable=True,
        filter="Q(state='Done')",
    )

    _selection_add = {"applies_to": ["Manufacturing Orders"]}
    # Removing this bridge takes its kind with it; such a landed cost reads as Receipts.
    _selection_ondelete = {"applies_to": {"Manufacturing Orders": "Receipts"}}

    async def _target_layers(self):
        if self.applies_to != "Manufacturing Orders":
            return await super()._target_layers()
        result = []
        await self.fetch_related("manufacturing_orders")
        CostLayer = get_model("CostLayer")
        for mo in self.manufacturing_orders or []:
            await mo.fetch_related("product_variant")
            if not mo.product_variant:
                continue
            # The finished good is booked into stock as an incoming Internal move
            # tagged with the MO's name (Production -> Stock).
            layers = (
                await CostLayer.filter(
                    move_type="Internal",
                    product_variant=mo.product_variant,
                    quantity__gt=0,
                    transfer_move__origin=mo.name,
                )
                .prefetch_related("product_variant", "product_variant__product", "location")
                .all()
            )
            for layer in layers:
                result.append((layer, None, mo))
        return result

    async def _unused_target_vals(self):
        vals = await super()._unused_target_vals()
        if self.applies_to != "Manufacturing Orders":
            await self.fetch_related("manufacturing_orders")
            if self.manufacturing_orders:
                vals["manufacturing_orders"] = [["clear"]]
        return vals

    async def _allocation_vals(self, line, base, share):
        vals = await super()._allocation_vals(line, base, share)
        mo = base.get("manufacturing_order")
        vals["manufacturing_order"] = mo.id if mo else None
        return vals

    def _variance_role(self, allocation):
        """A charge on what a manufacturing order made, for goods held at standard, is
        what making them cost beyond standard — the production variance, the same account
        the run's own difference from standard went to."""
        if allocation.manufacturing_order_id:
            return "production_variance"
        return super()._variance_role(allocation)


class LandedCostAllocationMrp(Model):
    __inherit__ = "LandedCostAllocation"

    manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="landed_cost_allocations",
        description="Manufacturing Order",
        on_delete="SET NULL",
    )


class FkLandedCostManufacturingOrder(Model):
    landed_cost = ManyToOne("LandedCost", related_name="landed_cost_manufacturing_orders", on_delete="CASCADE")
    manufacturing_order = ManyToOne(
        "ManufacturingOrder", related_name="manufacturing_order_landed_costs", on_delete="CASCADE"
    )
