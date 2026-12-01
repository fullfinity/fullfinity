# SPDX-License-Identifier: Apache-2.0
"""The running rental's actions beyond return: handing over part of an order, swapping a unit,
changing the rate from a date, and giving an open-ended rental its return date."""
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import UserError, ValidationError
from fullfinity.engine.jinja_filters import format_localized

from .._conditions import RETURN_CONDITIONS


class RentalPickupWizard(Model):
    """Hand over part of a rental: one row per line with units still to collect, defaulting
    to all of them. What is left goes out later, from the same order."""

    _transient = True
    _verbose_name = "Pick Up Items"

    order = ManyToOne(
        "RentalOrder", related_name="pickup_wizards", required=True, description="Rental Order",
        on_delete="CASCADE",
    )
    lines = OneToMany("RentalPickupWizardLine", related_name="wizard", description="Items")

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        order_id = context.get("active_id") or context.get("default_order")
        order = await get_model("RentalOrder").filter(id=order_id).first() if order_id else None
        if not order:
            return defaults
        defaults["order"] = order
        WizardLine = get_model("RentalPickupWizardLine")
        await order.fetch_related("lines", "lines__product_variant")
        rows = []
        for line in order.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            remaining = line.quantity - line.qty_picked_up
            if remaining <= 1e-9:
                continue
            rows.append(await WizardLine.new({
                # The records, not their ids — an unsaved grid row is never re-queried, so an
                # id leaves the combo with no label to render.
                "rental_line": line,
                "product_variant": line.product_variant,
                "description": line.description,
                "quantity_left": remaining,
                "quantity": remaining,
            }, init_mode=False, _skip_defaults=True))
        defaults["lines"] = rows
        return defaults

    async def action_confirm_pickup(self):
        order = await get_model("RentalOrder").filter(id=self.order.id).first() if self.order else None
        if not order:
            raise UserError("No rental order specified.")
        await order._check_pickup_allowed()
        quantities = {}
        for row in self.lines or []:
            if not row.rental_line:
                continue
            await row._assert_valid()
            if row.quantity > 0:
                quantities[row.rental_line.id] = quantities.get(row.rental_line.id, 0.0) + row.quantity
        handover = await order._pick_up(quantities)
        if handover:
            return handover
        return {"type": "close", "reload": True, "notify": t("Pickup recorded for {name}.", name=order.name)}


class RentalPickupWizardLine(Model):
    """One pickup row — in memory, never persisted."""

    _transient = True
    _verbose_name = "Pick Up Item"

    wizard = ManyToOne("RentalPickupWizard", related_name="lines", description="Wizard", on_delete="CASCADE")
    rental_line = ManyToOne(
        "RentalOrderLine", related_name="pickup_wizard_lines", description="Rental Line",
        on_delete="CASCADE", required=True,
    )
    product_variant = ManyToOne(
        "ProductVariant", related_name="rental_pickup_wizard_lines", description="Product", on_delete="CASCADE"
    )
    description = Char(max_length=255, description="Product")
    quantity_left = Float(description="To Collect", default=0.0, precision="uom__rounding", suffix_field="uom")
    quantity = Float(description="Picking Up", default=0.0, precision="uom__rounding", suffix_field="uom")
    uom = ManyToOne(
        "UoM", related_name="rental_pickup_wizard_lines", description="Unit of Measure",
        related_field="product_variant__uom", store=False, on_delete="SET NULL",
    )

    @Model.ui_effect("quantity")
    async def check_quantity(self):
        await self._assert_valid()

    async def _assert_valid(self):
        if self.quantity < 0:
            raise ValidationError(t("The quantity picked up cannot be negative."))
        if self.quantity > self.quantity_left + 1e-9:
            raise ValidationError(t(
                "Only {qty:g} of {name} are left to collect.",
                qty=self.quantity_left, name=self.description or t("this line"),
            ))


class RentalSwapWizard(Model):
    """Swap units the customer has for others of the same item — a faulty unit for a working
    one — while the rental runs on: the same line, the same hold, the same billing, and both
    units on the line's record."""

    _transient = True
    _verbose_name = "Swap Units"

    rental_line = ManyToOne(
        "RentalOrderLine", related_name="swap_wizards", required=True, description="Rental Line",
        on_delete="CASCADE",
    )
    order = ManyToOne(
        "RentalOrder", related_name="swap_wizards", description="Rental Order",
        related_field="rental_line__order", store=False, on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant", related_name="rental_swap_wizards", description="Product",
        related_field="rental_line__product_variant", store=False, on_delete="SET NULL",
    )
    quantity_out = Float(description="On Rent", default=0.0, precision="uom__rounding", suffix_field="uom")
    quantity = Float(
        description="Units to Swap", default=1.0, precision="uom__rounding", suffix_field="uom",
    )
    return_condition = Selection(
        choices=[c for c in RETURN_CONDITIONS if c != "Lost"],
        default="Damaged",
        description="Condition",
        hint="The condition the unit coming back is in.",
    )
    damage_charge = Monetary(
        default=0.0, description="Damage Charge", currency_field="currency",
        hint="Charge the customer for the damage, on the rental's next invoice.",
    )
    note = Text(description="Reason", hint="What is wrong with the unit coming back.")
    currency = ManyToOne(
        "Currency", related_name="rental_swap_wizards", description="Currency",
        related_field="rental_line__currency", store=False, on_delete="SET NULL",
    )
    uom = ManyToOne(
        "UoM", related_name="rental_swap_wizards", description="Unit of Measure",
        related_field="rental_line__uom", store=False, on_delete="SET NULL",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        line_id = context.get("active_id") or context.get("default_rental_line")
        line = await get_model("RentalOrderLine").filter(id=line_id).first() if line_id else None
        if line:
            defaults["rental_line"] = line
            defaults["quantity_out"] = line.qty_out
            defaults["quantity"] = min(1.0, line.qty_out) if line.qty_out else 0.0
        return defaults

    @Model.ui_effect("quantity")
    async def check_quantity(self):
        await self._assert_valid()

    async def _assert_valid(self):
        if self.quantity <= 0:
            raise ValidationError(t("Swap at least one unit."))
        if self.quantity > self.quantity_out + 1e-9:
            raise ValidationError(t("The customer has {qty:g} of these.", qty=self.quantity_out))
        if self.damage_charge < 0:
            raise ValidationError(t("A damage charge cannot be negative."))

    async def action_confirm_swap(self):
        await self._assert_valid()
        line = await get_model("RentalOrderLine").filter(id=self.rental_line.id).first() if self.rental_line else None
        if not line:
            raise UserError("No rental line specified.")
        await line.fetch_related("order")
        order = await get_model("RentalOrder").filter(id=line.order_id).first()
        await self._record_swap(order, line)
        return {"type": "close", "reload": True, "notify": t("Swap recorded on {name}.", name=order.name)}

    async def _record_swap(self, order, line):
        """Hand the swap to the order. A seam: a bridge that names the units involved (which
        serial came back, which went out, a maintenance request for the faulty one) passes
        them along in the context."""
        await order._swap_units(
            line, self.quantity, condition=self.return_condition,
            damage_charge=self.damage_charge, note=self.note,
        )


class RentalRateWizard(Model):
    """Change the rate of a line billed by the period from a given moment on. A billing period
    the change falls in is charged at the old rate up to it and at the new one after — and
    nothing already invoiced is re-priced."""

    _transient = True
    _verbose_name = "Change Rate"

    rental_line = ManyToOne(
        "RentalOrderLine", related_name="rate_wizards", required=True, description="Rental Line",
        on_delete="CASCADE",
    )
    current_price = Monetary(description="Current Rate", currency_field="currency", default=0.0)
    unit_price = Monetary(
        description="New Rate", currency_field="currency", default=0.0,
        hint="Price for one unit for one billing period.",
    )
    effective_from = Datetime(
        description="Effective From", default=lambda self: utc_now(),
        hint="When the new rate takes effect. It cannot reach back into a period already invoiced.",
    )
    note = Text(description="Reason")
    currency = ManyToOne(
        "Currency", related_name="rental_rate_wizards", description="Currency",
        related_field="rental_line__currency", store=False, on_delete="SET NULL",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        line_id = context.get("active_id") or context.get("default_rental_line")
        line = await get_model("RentalOrderLine").filter(id=line_id).first() if line_id else None
        if line:
            defaults["rental_line"] = line
            defaults["current_price"] = line.unit_price
            defaults["unit_price"] = line.unit_price
        return defaults

    async def action_confirm_rate(self):
        RentalRateRevision = get_model("RentalRateRevision")
        line = await get_model("RentalOrderLine").filter(id=self.rental_line.id).first() if self.rental_line else None
        if not line:
            raise UserError("No rental line specified.")
        order = await get_model("RentalOrder").filter(id=line.order_id).first()
        if not order.is_periodic or order.state not in ("Confirmed", "Picked Up"):
            raise UserError(t("The rate can be changed only while the rental runs."))
        if self.unit_price < 0:
            raise ValidationError("Rental price cannot be negative.")
        effective = self.effective_from or utc_now()
        floor = await self._invoiced_until(line)
        if floor and effective < floor:
            raise UserError(t(
                "The rate is invoiced up to {date}. A new rate can take effect from then on.",
                date=format_localized(floor.date(), "%d %b %Y"),
            ))
        if order.state == "Confirmed" and not floor:
            # Nothing has run yet: the rate simply is the new one.
            await line.update(unit_price=self.unit_price)
        else:
            await RentalRateRevision.create(
                rental_line=line.id, effective_from=effective, unit_price=self.unit_price,
                previous_price=line.unit_price, note=self.note,
            )
            # The line's rate is frozen once the goods are out; this action is how it moves,
            # and the revision just written is its record.
            with elevate():
                await line.update(unit_price=self.unit_price)
        await order._refresh_billing()
        return {"type": "close", "reload": True, "notify": t("Rate changed on {name}.", name=order.name)}

    async def _invoiced_until(self, line):
        """The end of the last period this line has been invoiced for, if any."""
        Link = get_model("FkRentalLineInvoiceLine")
        with elevate():
            links = await Link.filter(
                Q(rental_line=line.id) & Q(period_end__isnull=False)
                & Q(invoice_line__financial_document__state__neq="Cancelled")
            ).all()
        return max((link.period_end for link in links), default=None)


class RentalReturnDateWizard(Model):
    """Record when an open-ended rental is due back, once the customer gives notice — or clear
    it, if the hire runs on. The units stay held until that date, and the rental is overdue
    after it."""

    _transient = True
    _verbose_name = "Set Return Date"

    order = ManyToOne(
        "RentalOrder", related_name="return_date_wizards", required=True, description="Rental Order",
        on_delete="CASCADE",
    )
    rental_end = Datetime(
        description="Due Back",
        hint="When the customer will bring the goods back. Leave blank while the hire runs on.",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        defaults = await super()._default_get(context or {})
        context = context or {}
        order_id = context.get("active_id") or context.get("default_order")
        order = await get_model("RentalOrder").filter(id=order_id).first() if order_id else None
        if order:
            defaults["order"] = order
            defaults["rental_end"] = order.rental_end
        return defaults

    async def action_confirm_return_date(self):
        order = await get_model("RentalOrder").filter(id=self.order.id).first() if self.order else None
        if not order:
            raise UserError("No rental order specified.")
        await order._set_return_date(self.rental_end)
        return {"type": "close", "reload": True, "notify": t("Return date updated on {name}.", name=order.name)}
