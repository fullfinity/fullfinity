# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError, ValidationError

from .._conditions import RETURN_CONDITIONS, worst_condition


class RentalReturnWizard(Model):
    """Record the return of rented goods.

    Presents one editable row per out-on-rent line — product, quantity out,
    returned quantity (defaulted to the full amount), condition, and any damage
    charge. Confirming writes those figures back onto the rental lines and, once
    everything is back, flips the order to Returned and releases its reservations.

    Transient: the rows are an in-memory OneToMany, materialised onto the real
    RentalOrderLines by the action.
    """

    _transient = True
    _verbose_name = "Return Items"

    order = ManyToOne(
        "RentalOrder", related_name="return_wizards", required=True, description="Rental Order", on_delete="CASCADE"
    )
    lines = OneToMany("RentalReturnWizardLine", related_name="wizard", description="Return Lines")
    # Part of what was booked never went out. Once everything that did is back, the customer
    # may simply not want the rest — this closes the rental instead of waiting for a pickup.
    has_uncollected = Boolean(default=False, description="Has Uncollected Units")
    release_remaining = Boolean(
        default=False,
        description="Close the Rental",
        hint="Some of what was booked was never picked up. Close the rental once these items "
        "are back, and release the rest instead of keeping it for a later pickup.",
    )
    # The order's currency — what every amount on the lines below is in.
    currency = ManyToOne(
        "Currency",
        related_name="rental_return_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        order_id = context.get("active_id") or context.get("default_order")
        if not order_id:
            return defaults
        RentalOrder = get_model("RentalOrder")
        order = await RentalOrder.filter(id=order_id).first()
        if not order:
            return defaults
        defaults["order"] = order_id

        WizardLine = get_model("RentalReturnWizardLine")
        await order.fetch_related("lines", "lines__product_variant")
        wiz_lines = []
        defaults["has_uncollected"] = any(
            line.quantity - line.qty_picked_up > 1e-9
            for line in order.lines or []
            if line.display_type == "Product" and line.product_variant
        )
        for line in order.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            remaining = line.qty_out
            if remaining <= 0:
                continue
            for vals in await cls._row_vals_for_line(order, line, remaining):
                wiz_lines.append(await WizardLine.new(vals, init_mode=False, _skip_defaults=True))
        defaults["lines"] = wiz_lines
        return defaults

    async def _row_vals_for_line(cls, order, line, remaining):
        """The grid rows one rental line contributes: one row, for the quantity still out.

        A seam — a bridge that knows WHICH units are out (rental_inventory, for goods
        tracked by serial or lot number) splits it into one row per unit or lot."""
        return [
            {
                # The records, not their ids — an unsaved grid row is never
                # re-queried, so an id leaves the combo with no label to render.
                "rental_line": line,
                "product_variant": line.product_variant,
                "description": line.description,
                "quantity_out": remaining,
                "qty_returned": remaining,
                "return_condition": "Good",
                "damage_charge": 0.0,
            }
        ]

    async def action_confirm_return(self):
        order_id = self.order.id if self.order else None
        order = await get_model("RentalOrder").filter(id=order_id).first() if order_id else None
        if not order:
            raise UserError("No rental order specified.")
        if order.state != "Picked Up":
            raise UserError("Only picked-up rentals can be returned.")

        RentalOrderLine = get_model("RentalOrderLine")
        # What came back to the shelf, and what is gone for good — two different events for
        # the books (a relocation of the company's own asset vs. a disposal of it), so they are
        # handed to the bridges separately. The quantities themselves are recorded by the
        # order, on each line's movements.
        returned_now = {}
        lost_now = {}
        for wl in self.lines or []:
            if not wl.rental_line:
                continue
            await wl._assert_valid()
            delta = wl.qty_returned
            if delta <= 0:
                continue
            line = await RentalOrderLine.filter(id=wl.rental_line.id).first()
            if not line:
                continue
            lost = wl.return_condition == "Lost"
            await line.update(
                # Several rows can return one line (a row per unit); the line reads as the
                # worst condition among them, never whichever row came last.
                return_condition=worst_condition(line.return_condition, wl.return_condition),
                damage_charge=line.damage_charge + wl.damage_charge,
            )
            target = lost_now if lost else returned_now
            target[line.id] = target.get(line.id, 0.0) + delta

        if not returned_now and not lost_now and not self.release_remaining:
            raise UserError("Enter a returned quantity on at least one line.")

        await self._record_return(order, returned_now, lost_now)
        return {"type": "close", "reload": True, "notify": t("Return recorded for {name}.", name=order.name)}


    async def _record_return(self, order, returned_now, lost_now):
        """Hand the recorded quantities to the order. A seam: a bridge that knows which
        units the rows name passes that along with them."""
        await order._complete_return(returned_now, lost_now=lost_now,
                                     release_remaining=self.release_remaining)


class RentalReturnWizardLine(Model):
    """One editable return row — in-memory, never persisted."""

    _transient = True
    _verbose_name = "Return Item"

    wizard = ManyToOne(
        "RentalReturnWizard", related_name="lines", description="Wizard", on_delete="CASCADE"
    )
    rental_line = ManyToOne(
        "RentalOrderLine", related_name="return_wizard_lines", description="Rental Line", on_delete="CASCADE",
        required=True,
    )
    product_variant = ManyToOne(
        "ProductVariant", related_name="rental_return_wizard_lines", description="Product", on_delete="CASCADE"
    )
    description = Char(max_length=255, description="Product")
    quantity_out = Float(description="Out", default=0.0, precision="uom__rounding", suffix_field="uom")
    qty_returned = Float(description="Returned", default=0.0, precision="uom__rounding", suffix_field="uom")
    return_condition = Selection(choices=RETURN_CONDITIONS, default="Good", description="Condition")
    damage_charge = Monetary(default=0.0, description="Damage Charge", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="rental_return_wizard_lines",
        description="Currency",
        # Through the order line this row was built from, not through `wizard`: the rows
        # are built before the wizard that will hold them, so a path through it is empty on
        # the very payload that first draws the grid.
        related_field="rental_line__currency",
        store=False,
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="rental_return_wizard_lines",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    @Model.ui_effect("qty_returned")
    async def check_quantity(self):
        await self._assert_valid()

    async def _assert_valid(self):
        if self.quantity_out is not None and (self.qty_returned) > self.quantity_out + 1e-9:
            raise ValidationError(
                t(
                    "You can return at most {qty:g} of {name}.",
                    qty=self.quantity_out,
                    name=self.description or "this line",
                )
            )
        if (self.qty_returned) < 0:
            raise ValidationError("Returned quantity cannot be negative.")
