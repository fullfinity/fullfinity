# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderEcommerceCarrier(Model):
    """Bridge: live carrier rates at online-store checkout.

    Active only when both the online store (ecommerce_shipping) and the carrier
    interface (shipping_carrier) are installed. The base checkout prices each
    method for the cart; a "Live Carrier Rate" method has no static price, so here
    we quote the carrier for the current cart and show that instead. The definitive charge is still computed when the
    method is applied (SaleOrder.apply_shipping_method), so a carrier hiccup here
    only affects the pre-selection preview — it never breaks the page.
    """

    __inherit__ = "SaleOrder"

    async def ecom_shipping_options(self):
        """A live method's price is the carrier's quote for this cart, or None when the
        carrier could not quote (unconfigured, or failing) — checkout then shows no price
        rather than "Free", which the base answer of 0 for an unquoted live method would
        read as."""
        options = await super().ecom_shipping_options()
        shipment = None
        quoted = []
        for method, price in options:
            if method.delivery_type == "Live Carrier Rate":
                price = None
                await method.fetch_related("shipping_integration", "carrier_service")
                if method.shipping_integration:
                    try:
                        if shipment is None:
                            shipment = await self._build_shipment()
                        # The same resolution the order applies — converted into the order's
                        # currency and waived by the same free-over rule, so the preview and
                        # the charge cannot disagree.
                        price, _code, _name = await self._resolve_live_rate(method, shipment)
                        if await self.shipping_is_free(method):
                            price = 0.0
                    except Exception:
                        # Best-effort preview — a carrier error never breaks the page.
                        price = None
            quoted.append((method, price))
        return quoted
