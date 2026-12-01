# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class PurchaseReturnWizard(Model):
    """Register a return to the vendor against a confirmed purchase order.

    Presents the order's returnable lines as an editable grid — product, the returnable
    cap, and a "return quantity" that defaults to 0 — so sending one line of a twenty-line
    order back is "type one number, Confirm". Nothing is created until the user commits:
    opening the old flow minted a numbered PurchaseReturn just for looking, which had to be
    pruned or cancelled afterwards. "Save Draft" still hands back a real draft to edit
    (prices, taxes, description) before confirming; "Create & Confirm" raises the debit
    note and ships the goods back in one step.

    The grid is an in-memory OneToMany: this model is transient, so the lines are never
    persisted here — ``action_*`` materializes the real ``PurchaseReturn`` and its lines.
    """

    _transient = True
    _verbose_name = "Return Items"

    order = ManyToOne(
        "PurchaseOrder",
        related_name="return_wizards",
        required=True,
        description="Purchase Order",
        on_delete="CASCADE",
    )
    reason = Text(description="Reason")
    lines = OneToMany("PurchaseReturnWizardLine", related_name="wizard", description="Return Lines")
    # The order's currency — what every amount on the lines below is in.
    currency = ManyToOne(
        "Currency",
        related_name="purchase_return_wizards",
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

        PurchaseOrder = get_model("PurchaseOrder")
        order = await PurchaseOrder.filter(id=order_id).first()
        if not order:
            return defaults
        defaults["order"] = order_id

        WizardLine = get_model("PurchaseReturnWizardLine")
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

        Base purchase has no notion of lots, so a line is exactly one row. The inventory
        bridge overrides this to emit one row per received lot/serial, so a return of
        tracked goods says WHICH units are going back and the outbound transfer can be
        raised against exactly those.
        """
        return [
            {
                # The records, not their ids — an unsaved grid row is never re-queried,
                # so an id leaves the row's combo with no label to render.
                "purchase_order_line": line,
                "product_variant": line.product_variant,
                "description": line.description,
                "unit_price": line.unit_price,
                "returnable": remaining,
                "quantity": 0.0,
            }
        ]

    async def action_create_confirm(self):
        """Create the return and confirm it (debit note + outbound shipment) in one step."""
        purchase_return = await self._create_return()
        await purchase_return.action_confirm()
        return {
            "type": "close",
            "reload": True,
            "notify": t("Return {name} created and confirmed.", name=purchase_return.name),
        }

    async def action_create_draft(self):
        """Create a draft return from the entered lines and open it for review."""
        purchase_return = await self._create_return()
        return await get_action(model="PurchaseReturn", record_id=purchase_return.id)

    async def _create_return(self):
        """Build a draft PurchaseReturn from the grid rows with a positive quantity.

        Reuses ``PurchaseOrder._create_return_draft`` (which caps every line at its
        returnable remainder), so the wizard can never register more than is returnable.
        Each row also reports how its quantity should break down into return lines — one
        per lot/serial once the inventory bridge is installed — which the draft applies
        verbatim rather than re-deriving.
        """
        order_id = self.order.id if self.order else None
        order = await get_model("PurchaseOrder").filter(id=order_id).first() if order_id else None
        if not order:
            raise UserError("No purchase order specified.")

        line_qty_map = {}
        line_segments = {}
        for wl in self.lines or []:
            qty = await wl.return_quantity()
            if qty <= 0 or not wl.purchase_order_line:
                continue
            # Reject rather than silently cap: the per-cell ui_effect already warns, so
            # if an over-quantity reaches confirm the user ignored that — block the
            # confirm with the same message instead of quietly recording less than the
            # number they see.
            await wl._assert_quantity_returnable()
            pol_id = wl.purchase_order_line.id
            line_qty_map[pol_id] = line_qty_map.get(pol_id, 0.0) + qty
            extra = await wl.return_line_vals()
            if extra:
                line_segments.setdefault(pol_id, []).append((extra, qty))

        if not line_qty_map:
            raise UserError("Enter a return quantity on at least one line.")

        purchase_return = await order._create_return_draft(
            line_qty_map=line_qty_map, line_segments=line_segments or None
        )
        if self.reason:
            await purchase_return.update(reason=self.reason)
        return purchase_return


class PurchaseReturnWizardLine(Model):
    """One editable row of the vendor-return wizard — in-memory, never persisted."""

    _transient = True
    _verbose_name = "Return Item"

    wizard = ManyToOne(
        "PurchaseReturnWizard",
        related_name="lines",
        description="Wizard",
        on_delete="CASCADE",
    )
    purchase_order_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="return_wizard_lines",
        description="Order Line",
        on_delete="CASCADE",
        required=True,
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_return_wizard_lines",
        description="Product",
        on_delete="CASCADE",
    )
    description = Char(max_length=255, description="Product")
    returnable = Float(description="Returnable", default=0.0)
    quantity = Float(description="Return Qty", default=0.0, precision="uom__rounding", suffix_field="uom")
    unit_price = Monetary(default=0.0, description="Unit Price", currency_field="currency")
    currency = ManyToOne(
        "Currency",
        related_name="purchase_return_wizard_lines",
        description="Currency",
        # Through the order line this row was built from, not through `wizard`: the rows
        # are built before the wizard that will hold them, so a path through it is empty on
        # the very payload that first draws the grid.
        related_field="purchase_order_line__currency",
        store=False,
        on_delete="SET NULL",
    )
    # Unit the quantities on this record are measured in: the ORDER LINE's, because the
    # returnable cap and the quantity typed here are counted in the unit the line was
    # written in (a line sold by the dozen returns dozens). Labelled with the product's own
    # unit, "1 Units" returnable meant one dozen — the right number under the wrong name.
    uom = ManyToOne(
        "UoM",
        related_name="purchase_return_wizard_lines",
        description="Unit of Measure",
        related_field="purchase_order_line__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def return_quantity(self):
        """How many units this row sends back — the typed quantity in base purchase.

        The inventory bridge overrides it for a serial row, where the grid offers a
        return/keep toggle instead of a number. Resolved server-side so the answer never
        depends on the client having run the toggle's UI effect.
        """
        return self.quantity

    async def return_line_vals(self):
        """Extra field values the return line built from this row should carry.

        Nothing in base purchase — a row is a plain quantity. The inventory bridge
        reports the lot/serial the row stands for, so the created line names the exact
        units going back to the vendor.
        """
        return {}

    @Model.ui_effect("quantity")
    async def check_quantity_returnable(self):
        """Reject a return quantity above what's returnable (received/billed). The grid
        fires the line model's ui_effect on cell edit; raising here returns a 400 that
        the client surfaces as a toast — standard form-validation feedback."""
        await self._assert_quantity_returnable()

    async def _assert_quantity_returnable(self):
        if self.returnable is not None and (self.quantity) > self.returnable:
            raise ValidationError(
                t(
                    "You can return at most {qty} of {name}.",
                    qty=f"{self.returnable:g}",
                    name=self.description or "this line",
                )
            )
