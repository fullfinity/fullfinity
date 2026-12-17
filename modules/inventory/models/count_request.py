# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class CountRequest(Model):
    """A product in a bin that something on the floor says to count before it is due.

    The cheapest accurate count is the one taken right where a problem showed: a picker who
    could not find what the system said was there, or a pick that just emptied the bin (is
    it really empty?). Each request puts that row on the next cycle count; a validated count
    of the row answers it, and the request is deleted (`InventoryCount._close_requests`).

    Stock gone negative needs no request — it is a state the stock itself shows, read
    directly when the day's count is planned.
    """

    _verbose_name = "Count Request"
    _name_field = "product_variant"
    _order_by = ["id DESC"]

    location = ManyToOne(
        "Location",
        related_name="count_requests",
        required=True,
        description="Bin",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="count_requests",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    reason = Selection(
        choices=["Short Pick", "Bin Emptied"],
        required=True,
        description="Reason",
    )
    # Derived from the bin, the way every stock record takes its company.
    company = ManyToOne(
        "Company",
        related_name="count_requests",
        description="Company",
        on_delete="SET NULL",
        related_field="location__warehouse__company",
    )

    async def raise_for(cls, location, product_variant, reason):
        """Ask for `product_variant` in `location` to be counted, once.

        Nothing happens unless cycle counting is on, the location is a storage bin, and the
        row is not already waiting. Elevated: the picker raising it is reporting what they
        saw, not editing counting records, and needs no rights over them.
        """
        if not location or not product_variant or location.location_type != "Storage":
            return
        if not await get_model("Configuration").get_config("inventory_cycle_counting"):
            return
        with elevate():
            if await cls.filter(location=location.id, product_variant=product_variant.id).exists():
                return
            await cls.create(location=location.id, product_variant=product_variant.id, reason=reason)
