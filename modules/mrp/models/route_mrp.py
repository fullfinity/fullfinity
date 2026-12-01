# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RouteMrp(Model):
    """Adds the 'Manufacturing' route type — owned by mrp, which implements it.

    A Manufacturing route describes the physical chain of transfers around a
    production run: components travelling from stock to the production floor,
    and finished goods travelling from the floor back into stock. Each warehouse
    gets one of each, generated from its `manufacturing_steps` /
    `finished_goods_steps` presets (see WarehouseMrp).
    """

    __inherit__ = "Route"

    _selection_add = {
        "route_type": ["Manufacturing"],
    }
    # `route_type` is required. A manufacturing route with no manufacturing installed is a
    # replenishment route that can no longer make anything — "Supply" is what it still is,
    # and it keeps the route classified where replenishment logic looks for it.
    _selection_ondelete = {"route_type": {"Manufacturing": "Supply"}}

    def is_pull_route(self):
        """Manufacturing legs are demand-driven — the manufacturing order is the demand."""
        if self.route_type == "Manufacturing":
            return True
        return super().is_pull_route()
