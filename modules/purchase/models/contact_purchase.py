# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ContactPurchase(Model):
    """Purchase's contribution to Contact: the vendor's own price list."""

    __inherit__ = "Contact"

    vendor_price_count = Integer(
        description="Vendor Prices",
        aggregate=Count("product_vendor_entries"),
        store=False,
    )

    async def action_view_vendor_prices(cls, records):
        """This vendor's price lines, across every product — the list behind the button."""
        record = records[0]
        return await get_action(
            identifier="product_vendor_action",
            global_filter=f"Q(vendor__eq={record.id})",
            ctx={"default_vendor": record.id},
        )
