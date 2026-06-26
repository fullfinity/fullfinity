from fullfinity.engine.base import *


class RouteStepMrp(Model):
    """Adds the 'Manufacture' supply action — owned by mrp, which implements it
    (a Manufacture step creates a manufacturing order; dispatched by TransferMrp).
    """

    __inherit__ = "RouteStep"

    _selection_add = {
        "action": ["Manufacture"],
    }
