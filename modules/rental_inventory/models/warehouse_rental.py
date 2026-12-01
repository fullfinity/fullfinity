# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class WarehouseRental(Model):
    """Each warehouse keeps the units it has out on rent in a location of its own.

    A rented unit is not sold. Under an operating lease the lessor keeps the asset on its
    books for the whole term, so handing it to a customer is a RELOCATION of the company's
    own stock — from the shelf to "On Rent" — not a delivery. A Customer location would be
    the wrong destination twice over: stock there is outside the company (the cost engine
    issues it at cost and the GL books cost of sales), and the units would vanish from every
    valuation report while the business still owns them.

    The location is a Storage location, so it holds value like any shelf and the move into
    it posts nothing, but it sits beside the warehouse's Stock location rather than under
    it: nothing reserved for a sale or a pick is ever drawn from goods a customer is holding.
    """

    __inherit__ = "Warehouse"

    location_rental = ManyToOne(
        "Location",
        related_name="warehouses_as_rental",
        description="On Rent Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
        hint="Where units out on rent are held. They stay in the company's stock and keep "
        "their value while a customer has them. Created automatically on the first pickup.",
    )

    async def rental_location(self):
        """This warehouse's On Rent location, created the first time it is needed."""
        await self.fetch_related("location_rental", "location_root")
        if self.location_rental:
            return self.location_rental
        location = await get_model("Location").create(
            name="On Rent",
            warehouse=self,
            parent=self.location_root,
            location_type="Storage",
        )
        await self.update(location_rental=location)
        return location
