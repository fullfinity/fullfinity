# SPDX-License-Identifier: Apache-2.0
"""Point a paid ticket's public "Buy" at its backing shop product.

Overrides the base ``EventTicket.public_buy_url`` extension point (a model method,
so the override resolves reliably through per-DB composition — unlike a controller
override). The registration island then routes "Buy" through the ordinary
cart/checkout/payment flow.
"""

from fullfinity.engine.base import *


class EventTicketEvents(Model):
    __inherit__ = "EventTicket"

    async def public_buy_url(self):
        if self.is_free:
            return None
        product = await get_model("Product").filter(
            event_ticket=self.id, website_published=True, sale_allowed=True,
        ).order_by("id ASC").first()
        if product and product.website_slug:
            return f"/shop/product/{product.website_slug}"
        return None
