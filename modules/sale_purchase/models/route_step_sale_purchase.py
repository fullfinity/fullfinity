from fullfinity.engine.base import *


class RouteStepSalePurchase(Model):
    """Adds the 'Dropship' supply action — owned by sale_purchase, which introduces
    dropshipping. Distinct from 'Buy' so a buy-to-stock route lookup never matches a
    dropship route.
    """

    __inherit__ = "RouteStep"

    _selection_add = {
        "action": ["Dropship"],
    }
