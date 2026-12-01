# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleReturnWizard(Model):
    """Register a customer return against a confirmed sales order.

    Presents the order's returnable lines as an editable grid — product, the returnable
    cap, and a "return quantity" that defaults to 0 — so returning one line of a twenty-line
    order is "type one number, Confirm", with no pre-filled draft to prune. Confirming
    creates the ``SaleReturn`` from the lines with a positive quantity; "Create & Confirm"
    additionally issues the credit note and restock in a single step.

    The grid is an in-memory OneToMany: this model is transient, so the lines are never
    persisted here — ``action_*`` materializes the real ``SaleReturn`` and its lines. (See
    ``TRANSIENT_O2M_SCOPE.md`` / the wizards doc for the transient-O2M mechanism.)
    """

    _transient = True
    _verbose_name = "Return Items"

    order = ManyToOne(
        "SaleOrder",
        related_name="return_wizards",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )
    reason = Text(description="Reason")
    lines = OneToMany("SaleReturnWizardLine", related_name="wizard", description="Return Lines", clone=True)
    # The order's currency — what every amount on the lines below is in.
    currency = ManyToOne(
        "Currency",
        related_name="sale_return_wizards",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )

    async def _default_get(cls, context: dict = None) -> dict:
        """Pre-build one grid row per returnable order line (quantity defaulted to 0)."""
        defaults = await super()._default_get(context or {})
        context = context or {}

        order_id = context.get("active_id") or context.get("default_order")
        if not order_id:
            return defaults

        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.filter(id=order_id).first()
        if not order:
            return defaults
        defaults["order"] = order_id

        WizardLine = get_model("SaleReturnWizardLine")
        await order.fetch_related("lines", "lines__product_variant")
        wiz_lines = []
        for line in order.lines or []:
            if line.display_type != "Product" or not line.product_variant:
                continue
            remaining = await order._line_returnable_remaining(line)
            if remaining <= 0:
                continue
            for vals in await cls._row_vals_for_line(order, line, remaining):
                wiz_lines.append(await WizardLine.new(vals, init_mode=False, _skip_defaults=True))
        defaults["lines"] = wiz_lines
        return defaults

    async def _row_vals_for_line(cls, order, line, remaining):
        """The grid row(s) one returnable order line contributes.

        Base sales has no notion of lots, so a line is exactly one row. The inventory
        bridge overrides this to emit one row per delivered lot/serial, so a return of
        tracked goods says WHICH units are coming back and the return receipt can be
        raised against those exact lots.
        """
        return [
            {
                # The records, not their ids — an unsaved grid row is never re-queried,
                # so an id leaves the row's combo with no label to render.
                "sale_order_line": line,
                "product_variant": line.product_variant,
                "description": line.description,
                "unit_price": line.unit_price,
                "returnable": remaining,
                "quantity": 0.0,
            }
        ]

    async def action_create_confirm(self):
        """Create the return and confirm it (credit note + restock) in one step."""
        sale_return = await self._create_return(enforce_returnable=True)
        await sale_return.action_confirm()
        return {
            "type": "close",
            "reload": True,
            "notify": t("Return {name} created and confirmed.", name=sale_return.name),
        }

    async def action_create_draft(self):
        """Create a draft return from the entered lines and open it for review."""
        sale_return = await self._create_return()
        return await get_action(model="SaleReturn", record_id=sale_return.id)

    async def _create_return(self, enforce_returnable: bool = False):
        """Build a draft SaleReturn from the grid rows with a positive return quantity.

        Reuses ``SaleOrder._create_return_draft`` (which caps every line at its returnable
        remainder), so the wizard can never register more than what's actually returnable.
        """
        order_id = self.order.id if self.order else None
        order = await get_model("SaleOrder").filter(id=order_id).first() if order_id else None
        if not order:
            raise UserError("No sales order specified.")

        line_qty_map = {}
        for wl in self.lines or []:
            qty = await wl.return_quantity()
            if qty <= 0 or not wl.sale_order_line:
                continue
            # CONFIRM rejects; DRAFT caps. The per-cell ui_effect already warns, so an
            # over-quantity reaching confirm means the user ignored it — block rather than
            # quietly record less than the number they see. A draft is not that commitment:
            # `_create_return_draft` caps each line at its remainder, which is what makes
            # "save what you can and review it" work.
            if enforce_returnable:
                await wl._assert_quantity_returnable()
            sol_id = wl.sale_order_line.id
            line_qty_map[sol_id] = line_qty_map.get(sol_id, 0.0) + qty

        if not line_qty_map:
            raise UserError("Enter a return quantity on at least one line.")

        sale_return = await order._create_return_draft(line_qty_map=line_qty_map)
        if self.reason:
            await sale_return.update(reason=self.reason)
        await self._record_returned_units(sale_return)
        return sale_return

    async def _record_returned_units(self, sale_return):
        """Carry any per-row identity the grid captured onto the return it just created.

        No-op in base sales — a row is a plain quantity here. The inventory bridge stores
        the lot/serial each row named, which is what lets the restock receipt name the
        exact units coming back instead of an anonymous quantity.
        """
        return None


class SaleReturnWizardLine(Model):
    """One editable row of the return wizard — an in-memory carrier, never persisted."""

    _transient = True
    _verbose_name = "Return Item"

    wizard = ManyToOne(
        "SaleReturnWizard",
        related_name="lines",
        description="Wizard",
        on_delete="CASCADE",
    )
    sale_order_line = ManyToOne(
        "SaleOrderLine",
        related_name="return_wizard_lines",
        description="Order Line",
        on_delete="CASCADE",
        required=True,
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="return_wizard_lines",
        description="Product",
        on_delete="CASCADE",
    )
    description = Char(max_length=255, description="Product")
    returnable = Float(description="Returnable", default=0.0)
    quantity = Float(description="Return Qty", default=0.0, precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(default=0.0, description="Unit Price", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="sale_return_wizard_lines",
        description="Currency",
        # Through the order line this row was built from, not through `wizard`: the rows
        # are built before the wizard that will hold them, so a path through it is empty on
        # the very payload that first draws the grid.
        related_field="sale_order_line__currency",
        store=False,
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in: the ORDER LINE's, because the
    # returnable cap and the quantity typed here are counted in the unit the line was
    # written in (a line sold by the dozen returns dozens). Labelled with the product's own
    # unit, "1 Units" returnable meant one dozen — the right number under the wrong name.
    uom = ManyToOne(
        "UoM",
        related_name="sale_return_wizard_lines",
        description="Unit of Measure",
        related_field="sale_order_line__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def return_quantity(self):
        """How many units this row sends back.

        The typed quantity in base sales. The inventory bridge overrides it for a
        serial row, where the grid offers a return/keep toggle instead of a number —
        a serial is one physical unit, so "how many" is not a question worth asking.
        Resolved server-side so the answer never depends on the client having run the
        toggle's UI effect.
        """
        return self.quantity

    @Model.ui_effect("quantity")
    async def check_quantity_returnable(self):
        """Reject a return quantity above what's returnable (delivered/invoiced). The
        grid fires the line model's ui_effect on cell edit (same path a regular form's
        embedded list uses); raising here returns a 400 that the client's axios
        interceptor surfaces as a toast — standard form-validation feedback."""
        await self._assert_quantity_returnable()

    async def _assert_quantity_returnable(self):
        # The cap comes from the ORDER LINE, not from the row's own `returnable`. That
        # field is a display value the client is free to omit — the grid posts back only
        # what the user typed — and an unset Float reads 0.0, so trusting it rejected every
        # return as "at most 0". Deriving it also means a forged payload cannot raise its
        # own cap.
        cap = self.returnable
        if not cap and self.sale_order_line:
            await self.fetch_related("sale_order_line", "sale_order_line__order")
            order = self.sale_order_line.order if self.sale_order_line else None
            if order is not None:
                cap = await order._line_returnable_remaining(self.sale_order_line)
        if cap is not None and (self.quantity) > cap:
            raise ValidationError(
                t(
                    "You can return at most {qty} of {name}.",
                    qty=f"{cap:g}",
                    name=self.description or "this line",
                )
            )
