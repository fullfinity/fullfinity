# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CostLayerLandedCost(Model):
    """Tags the value-only ``Adjustment`` cost layers a landed cost creates, so they
    can be listed on the document and reversed on cancel.
    """

    __inherit__ = "CostLayer"

    landed_cost = ManyToOne(
        "LandedCost",
        related_name="cost_layers",
        description="Landed Cost",
        on_delete="SET NULL",
    )

    async def _adjustment_extra_vals(cls, adjustment):
        """A re-split landed cost's new value-only layer stays the landed cost's."""
        vals = await super()._adjustment_extra_vals(adjustment)
        if adjustment.landed_cost_id:
            vals["landed_cost"] = adjustment.landed_cost_id
        return vals
