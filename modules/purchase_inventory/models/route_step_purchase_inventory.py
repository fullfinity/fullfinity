# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RouteStepPurchaseInventory(Model):
    """Adds the 'Buy' supply action — owned by purchase_inventory, which implements it
    (a Buy step creates a purchase order to stock; dispatched by TransferPurchase).
    """

    __inherit__ = "RouteStep"

    _selection_add = {
        "action": ["Buy"],
    }
    # Required field — see the manufacturing bridge for the reasoning. A Buy step with no
    # purchasing installed becomes an ordinary demand-driven leg rather than an invalid row.
    _selection_ondelete = {"action": {"Buy": "Pull"}}

    def describe_action(self):
        if self.action == "Buy":
            return t("raises a purchase order to the vendor for the shortfall")
        return super().describe_action()
