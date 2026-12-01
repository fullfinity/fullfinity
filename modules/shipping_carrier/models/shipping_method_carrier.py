# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ShippingMethodCarrier(Model):
    """Adds live carrier-rate delivery to the shipping catalog.

    A ShippingMethod can price against a real carrier (`Integration.get_rates`)
    for a chosen service level instead of a static rule. Rating happens in
    `SaleOrder.apply_shipping_method`, which has the ship-to/ship-from addresses
    the carrier needs; here we only declare the delivery type + carrier config.
    """

    __inherit__ = "ShippingMethod"

    _selection_add = {"delivery_type": ["Live Carrier Rate"]}
    # `delivery_type` is required. Without a carrier integration there is nothing to quote a
    # live rate against, so the method falls back to the base pricing mode it can still honour;
    # the configured fixed price then applies rather than the row becoming unwritable.
    _selection_ondelete = {"delivery_type": {"Live Carrier Rate": "Fixed Price"}}

    shipping_integration = ManyToOne(
        "Integration",
        related_name="shipping_methods",
        description="Carrier Integration",
        on_delete="SET NULL",
        hint="The enabled carrier integration (DHL/FedEx/UPS/Royal Mail) that quotes and ships this method.",
        # Integrations also cover payment, messaging, banking and email — only a carrier
        # can quote a rate.
        filter="Q(provides__code='shipping')",
    )
    carrier_service = ManyToOne(
        "CarrierService",
        related_name="shipping_methods",
        on_delete="SET NULL",
        description="Carrier Service",
        hint="Which service level to ship this method by. Leave blank to take the cheapest rate the carrier quotes.",
        filter="Q(integration=shipping_integration) & Q(active=True)",
    )

    async def compute_shipping_price(self, *, subtotal=0.0, total=0.0, weight=0.0, quantity=0.0):
        # Live carrier rates need addresses/dimensions the static inputs don't
        # carry; the real quote is resolved in SaleOrder.apply_shipping_method.
        # If called directly for a live-rate method, fall back to 0 (no static price).
        if self.delivery_type == "Live Carrier Rate":
            return 0.0
        return await super().compute_shipping_price(
            subtotal=subtotal, total=total, weight=weight, quantity=quantity
        )
