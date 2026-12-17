# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderLineSaleMrp(Model):
    """A sale line that manufacturing can supply on demand.

    (Open manufacturing orders count as a line's expected supply through
    `Warehouse._availability_supply_dates`, which manufacturing extends.)
    """

    __inherit__ = "SaleOrderLine"

    # Manufacturing is the other way a demand-driven line gets supplied, so it offers the
    # demand-driven modes for the same reason sale_purchase does: the Manufacture route
    # turns the line's shortfall into a production order. Base sale_inventory declares only
    # "To Stock" (see SaleOrderLineInventory.procurement). Both bridges may contribute the
    # same two values — a product can be both bought and made, and Product.procurement_trigger
    # is already contributed twice over the same way.
    _selection_add = {"procurement": ["On Demand", "To Order"]}
    # Same reasoning as the purchase bridge: blank means "follow the product's Procurement",
    # which is exactly what a line reverts to when nothing can supply it on demand any more.
    _selection_ondelete = {"procurement": {"On Demand": "clear", "To Order": "clear"}}
