# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class EquipmentRental(Model):
    """A piece of maintained equipment can be one unit of the rental fleet.

    Linking it to its rental item is what lets the two apps agree on that unit: a unit swapped
    out of a rental for a fault goes into maintenance as this equipment, and while its
    corrective work is open (the equipment is Under Maintenance) it is not counted as
    available to rent."""

    __inherit__ = "Equipment"

    rental_variant = ManyToOne(
        "ProductVariant",
        related_name="maintenance_equipment",
        description="Rental Item",
        on_delete="SET NULL",
        filter="Q(product__is_rentable=True)",
        hint="The rental item this equipment is one unit of. While it is under maintenance it "
        "is not available to rent.",
    )
