from fullfinity.engine.base import *


class RouteStepPurchaseInventory(Model):
    """Adds the 'Buy' supply action — owned by purchase_inventory, which implements it
    (a Buy step creates a purchase order to stock; dispatched by TransferPurchase).
    """

    __inherit__ = "RouteStep"

    _selection_add = {
        "action": ["Buy"],
    }
