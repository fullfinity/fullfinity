# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderEcommerceCarrier(Model):
    """Bridge: live carrier rates at online-store checkout.

    Active only when both the online store (ecommerce_shipping) and the carrier
    interface (shipping_carrier) are installed. The base checkout renders each
    method's price from the catalog; for "Live Carrier Rate" methods that price
    is dynamic, so here we quote the carrier for the current cart and stamp an
    in-memory display price. The definitive charge is still computed when the
    method is applied (SaleOrder.apply_shipping_method), so a carrier hiccup here
    only affects the pre-selection preview — it never breaks the page.
    """

    __inherit__ = "SaleOrder"

    async def ecom_shipping_options(self):
        methods = await super().ecom_shipping_options()
        shipment = None
        for method in methods:
            if method.delivery_type != "Live Carrier Rate":
                continue
            await method.fetch_related("shipping_integration", "carrier_service")
            if not method.shipping_integration:
                continue
            try:
                if shipment is None:
                    shipment = await self._build_shipment()
                # The same resolution the order applies — converted into the order's
                # currency, so the preview and the charge cannot disagree.
                price, _code, _name = await self._resolve_live_rate(method, shipment)
                # Display-only: not persisted (never saved). Checkout reads
                # `fixed_price` for the shown amount; apply recomputes the truth.
                method.fixed_price = price or 0.0
            except Exception:
                # Best-effort preview — leave the price untouched on any carrier error.
                continue
        return methods
