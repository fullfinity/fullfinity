# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._conditions import RETURN_CONDITIONS


class RentalMovement(Model):
    """One handover of a rental line's units: going out to the customer, coming back, or
    written off as lost — with the moment it happened.

    This is the line's on-rent ledger, and the one answer to "how many units does the customer
    have": what was picked up, returned and lost are sums over it, and the units out at any
    moment are its running balance. A line can therefore go out in stages, come back in
    stages, and have a faulty unit swapped for another (a Return and a Pickup at the same
    instant, both marked as a swap) — and a rental billed by the period charges each period
    for exactly the units the customer held in it, for as long as they held them.

    Written only by the rental's own actions (pickup, return, swap). Nothing edits a row
    afterwards: a correction is a new movement.
    """

    _verbose_name = "Rental Movement"
    _name_field = "rental_line"
    _order_by = ["moved_at ASC", "id ASC"]
    # A ledger the rental's actions write; the ORDER carries the freeze, and a movement is
    # never edited once recorded.
    _controlled_edits = []

    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="movements",
        required=True,
        description="Rental Line",
        on_delete="CASCADE",
    )
    order = ManyToOne(
        "RentalOrder",
        related_name="movements",
        description="Rental Order",
        related_field="rental_line__order",
        on_delete="CASCADE",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="rental_movements",
        description="Product",
        related_field="rental_line__product_variant",
        on_delete="SET NULL",
    )
    kind = Selection(
        choices=["Pickup", "Return", "Loss"],
        required=True,
        description="Movement",
        hint="Pickup: units go out to the customer. Return: units come back. "
        "Loss: units the customer will not bring back.",
    )
    quantity = Float(
        required=True,
        description="Quantity",
        precision="uom__rounding",
        suffix_field="uom",
    )
    moved_at = Datetime(
        required=True,
        description="When",
        default=lambda self: utc_now(),
    )
    condition = Selection(
        choices=RETURN_CONDITIONS,
        description="Condition",
        hint="The condition the units came back in.",
    )
    swap = Boolean(
        default=False,
        description="Swap",
        hint="Part of a swap: a unit exchanged for another during the rental.",
    )
    note = Text(description="Note")
    uom = ManyToOne(
        "UoM",
        related_name="rental_movements",
        description="Unit of Measure",
        related_field="rental_line__uom",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="rental_movements",
        description="Company",
        related_field="rental_line__order__company",
        store=False,
        on_delete="SET NULL",
    )

    @Model.validate("quantity")
    def validate_quantity(self):
        if self.quantity <= 0:
            raise ValidationError(t("A movement moves at least some units."))

    @staticmethod
    def balance(movements, at=None):
        """Units out after ``movements`` — every one, or those at or before ``at``."""
        out = 0.0
        for move in movements:
            if at is not None and move.moved_at > at:
                continue
            out += move.quantity if move.kind == "Pickup" else -move.quantity
        return out
