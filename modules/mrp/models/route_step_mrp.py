# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RouteStepMrp(Model):
    """Adds the 'Manufacture' supply action — owned by mrp, which implements it
    (a Manufacture step creates a manufacturing order; dispatched by TransferMrp).
    """

    __inherit__ = "RouteStep"

    _selection_add = {
        "action": ["Manufacture"],
    }
    # `action` is required, so a step left on "Manufacture" once nothing can manufacture would
    # be unwritable. It degrades to the field's own default — a plain demand-driven leg — which
    # is inert rather than wrong: the step still moves stock, it just no longer raises a
    # production order. The routes mrp itself seeds are removed with the module; this covers a
    # step a user built by hand.
    _selection_ondelete = {"action": {"Manufacture": "Pull"}}

    def describe_action(self):
        """Name the document this raises. Base falls back to "raises a manufacture order",
        which is not what anyone calls it."""
        if self.action == "Manufacture":
            return t("raises a manufacturing order for the shortfall")
        return super().describe_action()
