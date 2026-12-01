# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationSalePurchase(Model):
    """Extends Configuration with the one decision dropshipping asks of a business."""

    __inherit__ = "Configuration"

    # Confirming a dropship purchase commits money to a vendor, and that is the buyer's
    # call rather than a side effect of a customer confirming their own order. Off by
    # default: the sale still raises the purchase, it just arrives as an RFQ to action,
    # and confirming it is what raises the shipment. On, for a business that wants a
    # dropship ordered the moment it is sold.
    #
    # This lived on the Dropship route step's Auto-Confirm flag, which was the only thing
    # that route still carried — the step is never executed by the route machinery, so it
    # was a storage slot rather than a step behaviour, reachable only by opening a route
    # nobody had reason to open. The Buy and Manufacture steps keep their own Auto-Confirm
    # because those steps genuinely run, and a business can vary the answer per route;
    # dropship has one path and always will, so one setting says it once.
    purchase_dropship_auto_confirm = Boolean(
        default=False,
        description="Auto-Confirm Dropship Purchase Orders",
        hint="Confirm the vendor's order automatically when a dropshipped sale is "
        "confirmed. Leave off to have it arrive as an RFQ for the buyer to approve — "
        "the vendor ships once it is confirmed either way.",
        company_scoped=True,
        groups=["purchase_manager_group"],
    )
