# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class SaleOrderSaleShipping(Model):
    """Bridge: shipping methods on sales orders.

    Active only when both sales (via sale_inventory) and the shipping catalog
    are installed. Owns the `shipping_method` link and the apply-to-order logic
    that turns a chosen method into a priced shipping line — reused by the
    Add Shipping wizard and by the online store (ecommerce_shipping).
    """

    __inherit__ = "SaleOrder"

    # === Delivery ===
    shipping_method = ManyToOne(
        "ShippingMethod",
        related_name="sale_orders",
        description="Shipping Method",
        on_delete="SET NULL",
    )

    async def _shipping_pricing_inputs(self):
        """Gather the inputs a ShippingMethod needs to price this order.

        Returns the `ShippingMethod.compute_shipping_price` keyword arguments: the order's
        subtotal/total/weight/quantity, and the currency, company and date its money is in —
        so the method can put its own amounts in the order's currency.
        """
        await self.fetch_related(
            "lines", "lines__product_variant", "lines__product_variant__product"
        )
        total_weight = 0.0
        total_qty = 0.0
        for line in self.lines or []:
            if line.is_shipping_line:
                continue
            qty = line.quantity
            total_qty += qty
            variant = line.product_variant
            if variant:
                # Resolves the variant override / template fallback, and rolls a kit up from
                # its bill: a kit line carries the BUNDLE's variant (explosion happens further
                # down, into transfer plans), so weighing it as itself rated the order by a
                # hand-typed number the components never kept in step with.
                total_weight += await variant.effective_shipping_weight() * qty
        return {
            "currency": self.currency_id,
            "company_id": self.company_id,
            "date": self.date,
            "subtotal": self.subtotal,
            "total": self.total,
            "weight": total_weight,
            "quantity": total_qty,
        }

    async def shipping_price_for(self, method):
        """What `method` charges this order, in the order's currency — the one answer the
        order's shipping line, the Add Shipping dialog and checkout's list of methods all
        show, so none of them can quote a different figure from the others."""
        return await method.compute_shipping_price(**await self._shipping_pricing_inputs())

    async def shipping_is_free(self, method):
        """Does this order pass `method`'s free-over threshold? Asked of a live carrier quote,
        which is priced outside `compute_shipping_price` but waived by the same rule."""
        return await method.is_free_for(
            self.total, currency=self.currency_id, company_id=self.company_id, date=self.date
        )

    # Shipping may still be added or changed once the order is confirmed: a late
    # re-delivery or a freight charge agreed after the fact is ordinary, and the order's
    # lines stay open for exactly that kind of change. The method is the one field that
    # records it, so it stays writable while the order is Confirmed.
    _controlled_edits = [
        {
            "rows": False,
            "id": "sale_shipping_method_open",
            "exclusions": ["shipping_method"],
            "condition": "Q(state='Confirmed')",
        },
    ]

    _SHIPPING_STATES = ("Quote", "Sent", "Confirmed")

    def check_shipping_editable(self):
        """Refuse a shipping change on an order that is closed — Done or Cancelled.

        The one answer for the Add Shipping button, its wizard and every caller of
        `apply_shipping_method` (the online store included), so hiding the button is never
        the only thing standing in the way."""
        if self.state not in self._SHIPPING_STATES:
            raise UserError(t("Shipping can't be changed on a completed or cancelled order."))

    async def apply_shipping_method(self, method):
        """Apply a shipping method to this order: (re)create the shipping line
        and set `shipping_method`. Returns the computed shipping price.
        """
        self.check_shipping_editable()
        shipping_price = await self.shipping_price_for(method)
        await self._replace_shipping_line(method, shipping_price, method.name)
        return shipping_price

    async def _replace_shipping_line(self, method, price, label):
        """Put `method`'s charge on the order as its shipping line and record the method.

        The shipping line it replaces is removed — unless it is already part of what has
        happened: a shipping line that is invoiced or delivered on a confirmed order is
        history, so it stays and the new charge is added beside it (a second delivery is a
        second charge). Every way of pricing a method ends here, so that rule is in one
        place."""
        await method.fetch_related("product")
        product_variant = None
        if method.product:
            await method.product.fetch_related("variants")
            variants = method.product.variants or []
            if variants:
                product_variant = variants[0]

        await self.fetch_related("lines")
        SaleOrderLine = get_model("SaleOrderLine")
        replaceable = [
            line for line in (self.lines or [])
            if line.is_shipping_line and line.qty_invoiced <= 0 and line.qty_delivered <= 0
        ]
        if replaceable:
            await SaleOrderLine.delete(replaceable)

        await SaleOrderLine.create(
            order=self.id,
            display_type="Product",
            is_shipping_line=True,
            product_variant=product_variant.id if product_variant else None,
            description=label,
            quantity=1.0,
            unit_price=price,
            discount=0.0,
            sequence=9999,
        )

        await self.update(shipping_method=method.id)

    async def action_add_shipping(self):
        """Open the wizard to add or change the shipping method."""
        self.check_shipping_editable()
        return {
            "type": "wizard",
            "model": "AddShippingWizard",
            "title": t("Add Shipping"),
            "ctx": {"default_order": self.id},
        }
