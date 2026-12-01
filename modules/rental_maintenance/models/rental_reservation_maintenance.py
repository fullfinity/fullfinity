# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class RentalReservationMaintenance(Model):
    """A unit under maintenance cannot go out on rent.

    Whatever counts the units a business owns — the Units for Rent, or the warehouse's stock
    when rental stock is managed there — a unit in for repair is among them but cannot be
    handed to anyone, so the units of the item's equipment that are Under Maintenance come
    off the count availability books against."""

    __inherit__ = "RentalReservation"

    async def get_total_rentable(cls, product_variant, company=None):
        total = await super().get_total_rentable(product_variant, company=company)
        variant_id = product_variant if isinstance(product_variant, int) else product_variant.id
        q = Q(rental_variant=variant_id) & Q(state="Under Maintenance")
        if company is not None:
            company_id = company if isinstance(company, int) else company.id
            q &= Q(company=company_id) | Q(company__isnull=True)
        # Availability is answered for whoever books the rental, who need not be able to
        # open the maintenance app.
        with elevate():
            in_repair = await get_model("Equipment").filter(q).count()
        return max(0.0, total - in_repair)
