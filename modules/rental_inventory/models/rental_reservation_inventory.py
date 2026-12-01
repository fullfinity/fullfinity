# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalReservationInventory(Model):
    """Bridge: net rental availability against REAL warehouse stock.

    Base rental answers "how many can I rent" from the variant's static
    ``rental_quantity``. With inventory installed, the true ceiling is the units
    the business physically owns — on-hand at its storage locations. Units out on
    rent are part of that: pickup relocates them to the warehouse's On Rent location
    (still the company's stock, see ``WarehouseRental``), so they are counted where they
    are, not reconstructed from reservations. The date-windowed availability engine then
    nets every overlapping reservation off this total, so a unit out this week is free
    next month.
    """

    __inherit__ = "RentalReservation"

    async def get_total_rentable(cls, product_variant, company=None):
        # Only draw availability from real warehouse stock when the business opts
        # into managing the rental fleet as warehouse inventory. Otherwise the
        # owned-fleet count (variant.rental_quantity, via the base) is the ceiling.
        Configuration = get_model("Configuration")
        if not await Configuration.get_config("rental_manage_warehouse_stock", None):
            return await super().get_total_rentable(product_variant, company=company)

        StockLevel = get_model("StockLevel")
        variant_id = product_variant if isinstance(product_variant, int) else product_variant.id
        company_id = None
        if company is not None:
            company_id = company if isinstance(company, int) else company.id

        # Physical on-hand at storage locations (of this company's warehouses) — the
        # shelves AND On Rent, where the units a customer holds still sit on our books.
        levels = (
            await StockLevel.filter(product_variant=variant_id)
            .prefetch_related("location", "location__warehouse")
            .all()
        )
        owned = 0.0
        for lvl in levels:
            loc = lvl.location
            if not loc or loc.location_type != "Storage":
                continue
            if company_id is not None:
                wh = loc.warehouse
                if not wh or wh.company_id != company_id:
                    continue
            owned += lvl.quantity
        return owned
