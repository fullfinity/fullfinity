# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductLandedCost(Model):
    """Flags a (typically service) product as a landed-cost charge — freight, duty,
    insurance, handling — so it can be picked on landed cost lines and detected on
    vendor bills to spin off a landed cost.
    """

    __inherit__ = "Product"

    is_landed_cost = Boolean(
        default=False,
        description="Is a Landed Cost",
        hint="A charge (freight, duty, insurance) that can be added to the cost of received goods.",
    )
