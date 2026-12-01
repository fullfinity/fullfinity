# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.utils import round_float


class FkSaleLineTax(Model):
    """Junction table for SaleOrderLine to Tax many-to-many relationship."""

    _verbose_name = "Sale Line Tax"

    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="tax_links",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="sale_line_links",
        required=True,
        on_delete="CASCADE",
    )


class FkSaleLineNoVariantValue(Model):
    """Junction: a sale line's chosen 'Never'-mode attribute values (options that
    don't create a variant but ride on the line — e.g. gift wrapping)."""

    _verbose_name = "Sale Line Option"

    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="no_variant_value_links",
        required=True,
        on_delete="CASCADE",
    )
    value = ManyToOne(
        "ProductAttributeValue",
        related_name="sale_line_no_variant_links",
        required=True,
        on_delete="CASCADE",
    )


class FkSaleLineInvoiceLine(Model):
    """Junction table for linking sale lines to invoice lines."""

    _verbose_name = "Sale Line Invoice Line Link"

    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="invoice_line_links",
        required=True,
        on_delete="CASCADE",
    )
    invoice_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="sale_line_links",
        required=True,
        on_delete="CASCADE",
    )


class SaleOrderLine(Model):
    _verbose_name = "Sales Order Line"
    _name_field = "description"
    _order_by = ["sequence ASC", "id ASC"]
    # A *Confirmed* order's lines stay editable: quantity can grow (the inventory bridge
    # raises a delivery for the delta) and price/discount/taxes change until the line is
    # invoiced. Those finer rules are enforced field-by-field by the view readonly and the
    # update() guards (_guard_quantity_edit for the qty floor; the qty_delivered ledger
    # guard) — NOT by a blanket state freeze. So _controlled_edits only backstops the two
    # cases that genuinely lock a line:
    #   1. A Done/Cancelled order freezes wholesale — qty_delivered stays writable so the
    #      fulfillment ledger and returns can still post moves against a closed order.
    #   2. Once any of the line is invoiced its financial terms are fixed (a price change
    #      is a credit note, not an edit) — quantity may still grow and qty_delivered is
    #      ledger-owned, so both stay writable.
    # Both conditions key on LOCAL fields (order_state mirror, stored qty_invoiced), never a
    # relation-traversal Q(order__state=…) the sync freeze checker can't resolve.
    _controlled_edits = [
        {
            "rows": False,
            "id": "sale_line_settled",
            "exclusions": ["qty_delivered"],
            "condition": "Q(order_state__in=['Done', 'Cancelled'])",
        },
        {
            "rows": False,
            "id": "sale_line_invoiced",
            "exclusions": ["quantity", "qty_delivered"],
            "condition": "Q(qty_invoiced__gt=0)",
        },
    ]

    # === Parent Reference ===
    order = ManyToOne(
        "SaleOrder",
        related_name="lines",
        required=True,
        description="Sales Order",
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Line Type ===
    display_type = Selection(
        choices=["Product", "Section", "Note"],
        default="Product",
        description="Line Type",
    )
    is_shipping_line = Boolean(
        default=False,
        description="Is Shipping Line",
    )

    # === Product ===
    # WHAT THE USER PICKS. A variant is a combination — a product with three attributes of
    # four values each is 64 of them, named almost identically — so a picker over variants
    # asks the buyer to find one row in a cartesian product. They pick the product; which
    # combination it resolves to is answered by the configurator, or by there being only one.
    product = ManyToOne(
        "Product",
        related_name="sale_order_lines",
        description="Product",
        on_delete="RESTRICT",
        filter="Q(sale_allowed=True)",
        # The variant's own template, however the variant was set — see
        # `compute_from_product`. Still pickable on its own: a product with several
        # variants is picked first and its combination asked for after.
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # WHAT THE LINE IS. Resolved from the product plus the buyer's choices, never typed:
    # everything downstream (stock, valuation, invoicing) keys on the variant, so it stays
    # the line's real product reference — it is just no longer the field authored by hand.
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="sale_order_lines",
        description="Variant",
        on_delete="RESTRICT",
        filter="Q(sale_allowed=True)",
    )
    # DERIVED from the product, and therefore not what the user must supply. Requiring it
    # while leaving the product optional put the demand on the wrong field: a line whose
    # product was not finished being chosen was refused for "Description is required",
    # which names the symptom and hides the cause. The product is the required input (see
    # validate_product_required); this follows from it, and stays editable so a seller can
    # re-word what prints on the quote. A Section or Note line carries its text here too —
    # an untitled section is an empty divider, not an error.
    # Whether this line's product still has options to choose. A mirror of the product's own
    # stored flag, because a VIEW has to be able to ask: the client's Q evaluator cannot walk
    # a relation — `Q(product__configurable=True)` parses `configurable` as an operator, finds
    # none, and silently answers False for every row — so a rule that needs this has to read
    # it off the line itself.
    is_configurable = Boolean(
        related_field="product__configurable",
        store=False,
        description="Configurable",
    )
    # Whether WHAT THIS LINE SELLS is settled — the one answer to "may the product (or its
    # options) still change?". Read by the product/variant pickers' `readonly` (and so by
    # the picker's Edit Configuration action, drawn only while the picker is editable) and
    # by `_guard_product_edit`, which refuses the write. One field, so the screen and the
    # server cannot disagree about which lines are open.
    product_locked = Boolean(
        calculate="compute_product_locked",
        store=False,
        description="Product Locked",
    )
    description = Text(
        description="Description",
        calculate="compute_description",
        store=True,
        readonly=False,
    )

    # === Configurator selections (options that don't define the variant) ===
    # 'Never'-mode attribute values chosen on this line — they don't create a variant,
    # they just annotate the line and add their surcharge (see option_price_extra).
    no_variant_values = ManyToMany(
        "ProductAttributeValue",
        through="FkSaleLineNoVariantValue",
        related_name="sale_order_lines_no_variant",
        description="Options",
    )
    # Free-text values the customer typed for is_custom attribute values,
    # keyed by attribute-value id: {"<value_id>": "engraving text"}.
    custom_values = JSON(default={}, description="Custom Values")
    # Sum of the price_extra surcharges of the NEVER-mode values chosen in the configurator
    # — the options that ride on the line rather than defining the variant. Folded into
    # unit_price so it survives a pricelist re-fetch on quantity/UoM change.
    #
    # Variant-defining (Always/Dynamic) surcharges are deliberately NOT here: they are
    # already inside the variant's list price, which is what a re-price fetches. Including
    # them made `price + option_price_extra` add them a second time, on the first save and
    # again on every subsequent re-price.
    option_price_extra = Monetary(
        description="Options Surcharge",
        currency_field="currency",
        calculate="compute_option_price_extra",
        store=True,
        readonly=False,
    )

    # === Quantities ===
    quantity = Float(
        description="Quantity",
        default=1.0,
        required=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="sale_order_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Quantity Tracking ===
    qty_invoiced = Float(
        description="Invoiced",
        default=0.0,
        calculate="compute_qty_invoiced",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_delivered = Float(
        description="Delivered",
        default=0.0,
        # A copy of an order has delivered nothing. Unlike qty_invoiced (computed, so it
        # resets itself) this is a plain stored figure, and copying it made a brand-new
        # quote claim goods it never shipped — the line read "Delivered" straight through
        # confirmation, and the invoice wizard offered to bill for it.
        clone=False,
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_to_invoice = Float(
        description="To Invoice",
        calculate="compute_qty_to_invoice",
        store=True,
        precision="uom__rounding",
        suffix_field="uom",
    )
    # Who owns qty_delivered for this line. "Manual" means a user types it; a
    # bridge that fulfils the line automatically sets a non-manual source —
    # sale_inventory sets "Stock" (fed from transfers), project_invoicing sets
    # "Timesheets" (fed from logged time). Non-manual sources are read-only in
    # the UI and write-guarded below. This single discriminator is what the
    # readonly rule and the manual-edit guard key off, so the delivery sources
    # compose without fighting over the same field.
    delivery_source = Selection(
        choices=["Manual", "Stock", "Timesheets"],
        default="Manual",
        description="Delivery Source",
        hint="Where the delivered quantity comes from. Non-manual sources are read-only.",
    )
    over_delivered = Boolean(
        default=False,
        calculate="compute_over_delivered",
        track=True,
        store=True,
        description="Over-delivered",
        hint="Delivered quantity exceeds the ordered quantity.",
    )
    # The delivery/invoicing breakdown behind the line's fulfillment indicator,
    # rendered in a popover by the SummaryIndicator widget. One quiet icon column
    # replaces the two cramped Delivered/Invoiced number columns: the tint says
    # how far along the line is (over-delivery included), the popover carries the
    # actual quantities. Null before confirmation and on non-product lines (so
    # the icon hides). Non-stored — the figures move with every delivery and
    # invoice. Shape is the widget's generic payload:
    #   {status, color, uom, rows: [{label, value} | {divider, label}, …]}
    fulfillment_summary = JSON(
        calculate="compute_fulfillment_summary",
        store=False,
        description="Fulfillment Summary",
        hint="Delivered / to deliver / invoiced / to invoice breakdown for this line.",
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        required=True,
        currency_field="currency",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    price_unit_original = Monetary(
        description="Original Price",
        currency_field="currency",
        hint="Price before discounts (from pricelist)",
        calculate="compute_unit_price",
        store=True,
        readonly=False,
    )
    discount = Float(
        description="Discount %",
        default=0.0,
    )

    # === Cost & Margin ===
    # What one unit of this line costs, in the order's currency and the line's unit. It is
    # DERIVED, never typed: an estimate from the product's cost while nothing has shipped,
    # and what the shipped goods actually cost the books once they have (see
    # `_actual_unit_costs`). A typed figure had nowhere real to come from — a negotiated buy
    # price belongs on the purchase order, freight on the receipt as a landed cost, and both
    # reach the cost layers the delivery consumes — so it could only make the order's margin
    # disagree with the books. The estimate answers only to the line's own product, unit and
    # order, so a later revaluation of the product never moves a quoted margin.
    #
    # WHO may see it is the Costs & Margins group, declared on the field: it is withheld
    # from everyone else at every layer (read, filter, totals, the widget). One who could
    # see the margin beside the price could read the cost off it — so the margin fields
    # carry the same restriction.
    cost = Monetary(
        description="Unit Cost",
        currency_field="currency",
        calculate="compute_cost",
        store=True,
        groups=["invoicing_costs_margins"],
        hint=(
            "Internal unit cost: estimated from the product until the goods ship, then what "
            "the shipped goods actually cost. Margin is reported from it."
        ),
    )

    # === Taxes ===
    taxes = ManyToMany(
        "Tax",
        through="FkSaleLineTax",
        related_name="sale_order_lines",
        description="Taxes",
        # A sale charges sales tax; a purchase tax on an order line would be reclaimed
        # on the wrong side of the return.
        filter="Q(applies_on__in=['Sale', 'Both'])",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )

    # === Computed Totals ===
    subtotal = Monetary(
        description="Subtotal",
        calculate="compute_amounts",
        store=True,
        currency_field="currency",
    )
    price_total = Monetary(
        description="Total",
        calculate="compute_amounts",
        store=True,
        currency_field="currency",
    )
    margin = Monetary(
        description="Margin",
        calculate="compute_margin",
        store=True,
        currency_field="currency",
        hint="Line revenue after discount (excluding tax) minus total cost.",
        groups=["invoicing_costs_margins"],
    )
    margin_percent = Float(
        description="Margin %",
        default=0.0,
        calculate="compute_margin",
        store=True,
        hint="Margin as a percentage of line revenue.",
        groups=["invoicing_costs_margins"],
    )

    # === Related Fields ===
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="sale_order_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="sale_order_lines_currency",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="sale_order_lines_company",
        description="Company",
        related_field="order__company",
        store=False,
        on_delete="SET NULL",
    )

    # === Report Related Fields (stored for pivot/reporting) ===
    order_contact = ManyToOne(
        "Contact",
        related_name="sale_order_lines_contact",
        description="Customer",
        related_field="order__contact",
        on_delete="SET NULL",
    )
    order_date = Date(
        description="Order Date",
        related_field="order__date",
    )
    order_state = Selection(
        choices=["Quote", "Sent", "Confirmed", "Done", "Cancelled"],
        description="Order Status",
        related_field="order__state",
    )
    order_user = ManyToOne(
        "User",
        related_name="sale_order_lines_user",
        description="Salesperson",
        related_field="order__user",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="sale_order_lines_category",
        description="Product Category",
        related_field="product_variant__product__category",
        on_delete="SET NULL",
    )

    # === Invoice Tracking ===
    invoice_lines = ManyToMany(
        "FinancialDocumentLine",
        through="FkSaleLineInvoiceLine",
        related_name="sale_lines",
        description="Invoice Lines",
        clone=False,  # Don't copy invoice links when duplicating order
    )

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # Picking a product decides what the line says, in which unit, at what cost, with which
    # taxes and at what price. That is the LINE's rule, so it lives here and holds on every
    # path — the form, an import, the API, an assistant, the shop, a bridge. It used to live
    # in the form's product effect, with a partial copy in `create`: a line made any other
    # way was stored at a price of 0 or without its options' surcharge. Each value is the
    # caller's once given (editable computes), and only a change of what it answers to
    # derives it again. The computes are handed the whole page, so a 500-line import looks
    # up its products once per LEVEL, not once per line.

    @Model.calculate("product_variant", "display_type", "order")
    async def compute_from_product(self):
        """The product, unit and taxes the line's variant implies."""
        TaxRule = get_model("TaxRule")
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__sale_taxes",
            "order",
            "order__tax_rule",
            "order__currency",
        )
        lines = list(self)
        if not lines:
            return
        for line in lines:
            variant = line.product_variant
            if line.display_type != "Product" or not variant:
                # A section or note has no product, and a product line without a variant is
                # measured, costed and taxed by nothing. Its PRODUCT stands: a product with
                # several variants is picked before its combination is.
                line.product = line.product if line.display_type == "Product" else None
                line.uom = None
                line.taxes = []
                continue

            product = variant.product
            line.product = product if product else line.product
            line.uom = product.uom if product else None
            order = line.order
            # The product's sale taxes under the order's tax rule — see TaxRule.line_taxes.
            # Assigned even when empty: the previous product's taxes must not survive a change.
            line.taxes = await TaxRule.line_taxes(
                variant, "Sale", order.tax_rule if order else None
            )

    @Model.calculate("product_variant", "uom", "display_type", "order")
    async def compute_cost(self):
        """One unit's cost, in the order's currency and the line's unit — actual once shipped.

        In the ORDER's currency because margin is revenue MINUS cost: a cost left in the
        product's currency beside revenue in the document's subtracts two different units of
        account. In the LINE's unit because margin multiplies it by the line's quantity: a
        line sold by the dozen costs twelve of the product's unit.
        """
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "uom",
            "order",
            "order__currency",
        )
        lines = list(self)
        if not lines:
            return
        actual = await self._actual_unit_costs()
        # The estimate of one variant in one currency is one answer however many lines carry it.
        estimates = {}
        for line in lines:
            variant = line.product_variant
            if line.display_type != "Product" or not variant:
                line.cost = 0.0
                continue
            if line.id in actual:
                line.cost = actual[line.id]
                continue
            order = line.order
            key = (variant.id, order.currency_id if order else None, order.company_id if order else None)
            if key not in estimates:
                estimates[key] = await variant.get_cost_price_in(
                    order.currency if order else None,
                    company_id=order.company_id if order else None,
                )
            base_uom = variant.product.uom if variant.product else None
            line.cost = estimates[key] * self._unit_ratio(base_uom, line.uom)

    def _unit_ratio(cls, from_uom, to_uom):
        """How many `from_uom` one `to_uom` holds — the factor a per-unit figure scales by."""
        if not from_uom or not to_uom or from_uom.id == to_uom.id:
            return 1.0
        return (to_uom.factor or 1.0) / (from_uom.factor or 1.0)

    async def _actual_unit_costs(self):
        """{line id: what one unit of it actually cost}, for the lines of this page whose goods
        have shipped — in the order's currency and the line's unit. A line absent from the
        answer is costed at its estimate. Sales alone ships nothing, so it knows of none; the
        inventory bridge answers from the cost layers the deliveries consumed."""
        return {}

    @Model.calculate("product_variant", "no_variant_values", "custom_values", "display_type")
    async def compute_description(self):
        """What the customer reads — the product, and the options the line carries with it.

        Its own compute because it answers to the OPTIONS as well as the product: changing
        the engraving rewrites the text the customer is quoted, but must not reset a unit,
        a cost or taxes somebody chose.
        """
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__attribute_values",
            "product_variant__attribute_values__attribute",
            "no_variant_values",
        )
        lines = list(self)
        if not lines:
            return
        for line in lines:
            if line.display_type != "Product":
                line.description = line.description  # a section or note says what was typed
                continue
            variant = line.product_variant
            line.description = await line.compose_description(variant) if variant else ""

    @Model.calculate("product_variant", "no_variant_values", "display_type")
    async def compute_option_price_extra(self):
        """The Never-mode surcharges, summed from the options the line actually carries.

        Derived here, so a line configured by ANY route prices the same way and the caller
        that chose the options has nothing to remember to pass along.
        """
        await self.fetch_related("no_variant_values")
        AttributeValue = get_model("ProductAttributeValue")
        for record in self:
            if record.display_type != "Product" or not record.product_variant:
                record.option_price_extra = 0.0
                continue
            record.option_price_extra = await AttributeValue.surcharge_of(
                [v.id for v in (record.no_variant_values or [])]
            )

    @Model.calculate(
        "product_variant", "uom", "order", "option_price_extra", "display_type", "is_shipping_line"
    )
    async def compute_unit_price(self):
        """The price the order charges: its pricelist's, plus the line's own options.

        Not `quantity`: a quantity written anywhere but the form — a cart topped up, a
        delivery-driven correction — must not replace a price somebody negotiated. The form
        re-prices for a quantity break as it is typed (`on_quantity_change`).
        """
        await self.fetch_related(
            "product_variant", "order", "order__pricelist", "order__contact", "order__currency"
        )
        lines = list(self)
        if not lines:
            return
        # Positions, not ids: a row being typed on the form has no id yet.
        priced = [
            index for index, line in enumerate(lines)
            if line.is_pricelist_priced() and not line.is_price_settled()
        ]
        page_prices = get_model("SaleOrderLine").page_prices
        failures = {}
        position = {index: n for n, index in enumerate(priced)}
        prices = dict(
            zip(priced, await page_prices([lines[i] for i in priced], failures=failures))
        )
        for index, line in enumerate(lines):
            price = prices.get(index)
            failure = failures.get(position[index]) if index in position else None
            if failure is not None:
                # The order's pricelist cannot price it — no exchange rate into the order's
                # currency. A price the line already holds (one the caller gave: an import, a
                # shop quoting its own figure) stands; without one, there is nothing honest to
                # store, so the caller is told.
                if not line.unit_price:
                    raise failure
                line.price_unit_original = line.price_unit_original
                line.unit_price = line.unit_price
            elif price is not None:
                # Variant-defining surcharges are already inside `price` — the variant's
                # list price contains them, and a pricelist rule derives from that same list
                # price. Only the line-borne options are added on top.
                line.price_unit_original = price
                line.unit_price = price + line.option_price_extra
            elif line.display_type == "Product" and line.product_variant:
                # A shipping line is quoted by its carrier, and a settled line's price is
                # history: what it holds stands.
                line.price_unit_original = line.price_unit_original
                line.unit_price = line.unit_price
            else:
                line.price_unit_original = 0.0
                line.unit_price = 0.0

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("quantity", "unit_price", "discount", "taxes", "display_type", "currency")
    async def compute_amounts(self):
        """Compute line subtotal and total including taxes."""
        for record in self:
            if record.display_type != "Product":
                record.subtotal = 0.0
                record.price_total = 0.0
                continue

            # Rounding comes off the line's OWN currency, which mirrors `order__currency`
            # for exactly this. Reaching through the parent asks for the same value the long
            # way and hydrates the parent as a side effect: on a form line that puts a fully
            # expanded `order` on every row of the ui-effect response, the browser writes it
            # into the row's pending changes, and the save comes back "Sales Order is
            # required". Whoever writes a line's price is responsible for its currency mirror
            # being set (see SaleOrder.on_pricelist_change) — the same value, one hop less.
            amounts = await get_model("Tax").compute_line(
                record.taxes, record.quantity, record.unit_price, record.discount,
                currency=record.currency,
            )
            record.subtotal = amounts["subtotal"]
            record.price_total = amounts["total"]

    @Model.calculate("subtotal", "cost", "quantity", "display_type", "currency")
    async def compute_margin(self):
        """Compute line margin: revenue (subtotal, after discount and ex-tax) minus
        total cost (unit cost × quantity)."""
        for record in self:
            if record.display_type != "Product":
                record.margin = 0.0
                record.margin_percent = 0.0
                continue

            revenue = record.subtotal
            total_cost = record.cost * record.quantity
            margin = revenue - total_cost

            # The line's own currency mirror, not the parent's — see compute_amounts.
            rounding = (record.currency.rounding or 0.01) if record.currency else 0.01

            record.margin = round_float(margin, rounding=rounding)
            record.margin_percent = round(margin / revenue * 100, 2) if revenue else 0.0

    # =========================================================================
    # RETURNS
    # =========================================================================

    async def returnable_remaining(self, exclude_return_id=None):
        """Units of this line a customer can still send back.

        The basis is what left or was billed — a stock line caps at what shipped, an
        ordered-policy service line at what was billed — so it is the larger of the two
        ledgers. Both ledgers already *net a return out themselves*: a posted credit note
        subtracts from `qty_invoiced`, and (with inventory) a received return receipt
        subtracts from `qty_delivered`. So only the returns those figures have NOT yet
        absorbed are deducted here; subtracting every live return on top of a ledger that
        already netted it counted the same return twice and made goods still sitting with
        the customer unreturnable — the wizard offered fewer units (or serials) than were
        actually out, and the confirm guard rejected the rest.

        `exclude_return_id` leaves one return out of the pending totals, so a return being
        confirmed doesn't count its own quantity against itself.
        """
        delivered = (self.qty_delivered) - await self._pending_delivery_returns(exclude_return_id)
        invoiced = (self.qty_invoiced) - await self._pending_credit_returns(exclude_return_id)
        return max(0.0, delivered, invoiced)

    async def returnable_basis(self):
        """Everything this line ever had to give back, whether or not it already came.

        Both ledgers net a return out as it completes (a posted credit note, a received
        receipt), so the current figures alone can't tell "never delivered or invoiced"
        from "delivered and fully returned" — both read 0. Adding back what live returns
        took reconstructs the gross figure, which is what makes the two cases
        distinguishable when explaining why nothing is returnable.
        """
        await self.fetch_related("return_lines", "return_lines__sale_return")
        returned = sum(rl.quantity for rl in self._live_return_lines())
        return max(0.0, (self.qty_delivered) + returned, (self.qty_invoiced) + returned)

    def _live_return_lines(self, exclude_return_id=None):
        """This line's return lines that still hold quantity (Draft or Done, not cancelled).

        Assumes `return_lines`/`return_lines__sale_return` are fetched.
        """
        return [
            rl
            for rl in (self.return_lines or [])
            if rl.sale_return
            and rl.sale_return.state in ("Draft", "Done")
            and rl.sale_return.id != exclude_return_id
        ]

    async def _pending_delivery_returns(self, exclude_return_id=None):
        """Live return quantity that `qty_delivered` does not already net out.

        Base sales has no receipts — delivery is a figure a user maintains, so it never
        nets a return by itself and every live return is pending. The inventory bridge
        overrides this: once a return's receipt is received, the move ledger has already
        taken it off `qty_delivered`.
        """
        await self.fetch_related("return_lines", "return_lines__sale_return")
        return sum(rl.quantity for rl in self._live_return_lines(exclude_return_id))

    async def _pending_credit_returns(self, exclude_return_id=None):
        """Live return quantity not yet reflected in `qty_invoiced`.

        A return's credit note lands on posting, and posting is part of confirming the
        return — so a return with a posted credit note is already netted out of the
        invoiced figure, and only the rest is pending.
        """
        # Whether the return has settled is read off its credit note (Invoicing), which the
        # person returning may not be able to read; skipped silently, it would then
        # raise "not fetched". A quantity is computed from it, nothing is shown.
        with elevate():
            await self.fetch_related(
                "return_lines", "return_lines__sale_return", "return_lines__sale_return__credit_note"
            )
        pending = 0.0
        for rl in self._live_return_lines(exclude_return_id):
            credit_note = rl.sale_return.credit_note
            if credit_note and credit_note.state == "Posted":
                continue
            pending += rl.quantity
        return pending

    @Model.calculate(
        "invoice_lines",
        "invoice_lines__quantity",
        "invoice_lines__financial_document__state",
        "invoice_lines__financial_document__type",
    )
    async def compute_qty_invoiced(self):
        """Compute invoiced quantity from invoice lines."""
        for record in self:

            total_invoiced = 0.0
            for inv_line in record.invoice_lines or []:
                # Only count posted invoices
                if inv_line.financial_document:
                    await inv_line.fetch_related("financial_document")
                    if inv_line.financial_document.state == "Posted":
                        # Handle credit notes (negative)
                        if inv_line.financial_document.type in ["Credit Note", "Debit Note"]:
                            total_invoiced -= inv_line.quantity
                        else:
                            total_invoiced += inv_line.quantity

            record.qty_invoiced = total_invoiced

    async def invoice_policy(self):
        """The billing basis for this line, resolved most-specific-first.

        1. The **product's** own policy, when it states one (anything but
           "Follow the Sales Order"). The product's nature decides the basis
           regardless of what the order was set to — a fixed-price licence bills
           ordered, a consultancy day bills delivered.
        2. Otherwise, a **timesheet-tracked** line bills delivered: its delivered
           quantity is owned by logged time, so billing quoted hours as if
           delivered would be wrong unless the product deliberately says so
           (a prepaid/fixed-price service, resolved at step 1).
        3. Otherwise, the **order's** policy — itself defaulted from the
           company's Sales setting, and required, so there is always one.
        """
        await self.fetch_related("product_variant", "product_variant__product")
        product = self.product_variant.product if self.product_variant else None
        product_policy = product.invoice_policy if product else None
        if product_policy and product_policy != "Follow the Sales Order":
            return product_policy
        if self.delivery_source == "Timesheets":
            return "Delivered Quantities"
        await self.fetch_related("order")
        if self.order:
            return self.order.invoice_policy
        # A line not yet on an order — a new line on the form, before the order exists — bills
        # the way its order WILL by default.
        return await get_model("SaleOrder")._default_invoice_policy()

    async def invoice_on_delivered(self):
        """True if this line invoices on delivered (not ordered) quantity."""
        return await self.invoice_policy() == "Delivered Quantities"

    @Model.calculate(
        "quantity",
        "qty_delivered",
        "qty_invoiced",
        "delivery_source",
        "order__invoice_policy",
        "product_variant__product__invoice_policy",
    )
    async def compute_qty_to_invoice(self):
        """Compute quantity remaining to invoice.

        Basis is per-line (see invoice_policy): the product's own policy wins,
        then timesheet-tracked lines bill delivered, then the order's policy. For
        manual delivered lines base Sales lets users enter qty_delivered; bridge
        modules feed it from their own fulfillment records.
        """
        for record in self:
            if await record.invoice_on_delivered():
                qty_delivered = record.qty_delivered if record.qty_delivered else 0.0
                qty_to_invoice = qty_delivered - record.qty_invoiced
            else:  # Ordered
                qty_to_invoice = record.quantity - record.qty_invoiced

            record.qty_to_invoice = max(0.0, qty_to_invoice)

    @Model.calculate("qty_invoiced", "order_state")
    async def compute_product_locked(self):
        """Locked once the line is committed to a product:

        * invoiced — what was billed was this product;
        * on a Done or Cancelled order — closed;
        * SAVED on a Confirmed order — confirming raised its delivery (and any
          manufacturing) for this product in these options. A line added after
          confirmation stays open until it is saved, so a seller can still pick and
          configure it; saving is what commits it.

        A line that is not saved has no positive id — that is how an unsaved grid row
        (hydrated for a ui-effect) answers "open".
        """
        for record in self:
            saved = isinstance(record.id, int) and record.id > 0
            record.product_locked = bool(
                record.qty_invoiced > 0
                or record.order_state in ("Done", "Cancelled")
                or (record.order_state == "Confirmed" and saved)
            )

    @Model.calculate("quantity", "qty_delivered", "display_type")
    async def compute_over_delivered(self):
        """Flag lines whose delivered quantity exceeds what was ordered.

        Presentation of the flag lives in `fulfillment_summary` (an over-delivered
        line reads "Over-delivered" in red on the line's indicator); this stays a
        plain stored fact other modules and filters can key on.
        """
        for record in self:
            if record.display_type != "Product":
                record.over_delivered = False
                continue
            record.over_delivered = record.qty_delivered > record.quantity

    @Model.calculate(
        "quantity",
        "qty_delivered",
        "qty_invoiced",
        "qty_to_invoice",
        "display_type",
        "uom",
        "order__state",
    )
    async def compute_fulfillment_summary(self):
        """Per-line delivery + invoicing progress, as one indicator payload.

        Two independent axes travel together on an order line — how much has
        shipped and how much has been billed — and both only start moving once
        the order is confirmed. Rather than two number columns, they collapse
        into a single status (headline = delivery, secondary = invoicing) whose
        colour is the *least* advanced of the two, plus the raw quantities for
        the popover. Blank on quotes and on section/note lines so the column
        stays quiet where it means nothing.
        """
        for record in self:
            order = record.order
            if record.display_type != "Product" or not order or order.state not in ("Confirmed", "Done"):
                record.fulfillment_summary = None
                continue

            ordered = record.quantity
            delivered = record.qty_delivered
            invoiced = record.qty_invoiced
            to_invoice = record.qty_to_invoice
            to_deliver = max(0.0, ordered - delivered)

            if delivered > ordered + 1e-9:
                status, color = "Over-delivered", "red"
            elif delivered <= 1e-9:
                status, color = "Nothing Delivered", "gray"
            elif to_deliver > 1e-9:
                status, color = "Partially Delivered", "orange"
            else:
                status, color = "Delivered", "blue"

            if invoiced <= 1e-9:
                invoice_status = "Not Invoiced"
            elif to_invoice > 1e-9:
                invoice_status = "Partially Invoiced"
            else:
                invoice_status = "Invoiced"

            # Green is reserved for a line that is finished on BOTH axes —
            # fully delivered and with nothing left to bill.
            if status == "Delivered" and invoice_status == "Invoiced":
                color = "green"

            record.fulfillment_summary = {
                "status": status,
                "color": color,
                "uom": record.uom.name if record.uom else None,
                "rows": [
                    {"label": "Ordered", "value": round(ordered, 2)},
                    {"label": "Delivered", "value": round(delivered, 2)},
                    {"label": "To deliver", "value": round(to_deliver, 2)},
                    {"divider": True, "label": invoice_status},
                    {"label": "Invoiced", "value": round(invoiced, 2)},
                    {"label": "To invoice", "value": round(to_invoice, 2)},
                ],
            }

    async def update(cls, records, **vals):
        """Guard manual edits of qty_delivered for non-manual delivery sources.

        Stock- and timesheet-tracked lines own qty_delivered automatically, so a
        user write is rejected. Bridge modules push their computed value with the
        `delivery_sync` ctx flag, which bypasses this guard.
        """
        if "qty_delivered" in vals:
            for record in records:
                if record.ctx.get("delivery_sync"):
                    continue
                if record.delivery_source and record.delivery_source != "Manual":
                    raise UserError(
                        "Delivered quantity is set automatically for this line and can't be edited manually."
                    )
        if "quantity" in vals:
            for record in records:
                await record._guard_quantity_edit(vals["quantity"])
        if "product" in vals or "product_variant" in vals:
            for record in records:
                await record._guard_product_edit(vals)
        # A line moved to another product without its combination is given the one the
        # product comes in, or none — never the previous product's variant under the new
        # product's name. Only the lines whose product actually MOVES: a save re-submitting
        # the same product keeps the combination it has.
        moving = []
        if "product" in vals and "product_variant" not in vals:
            ref = vals["product"]
            new_id = ref if ref is None or isinstance(ref, int) else ref.id
            moving = [r for r in records if r.product_id != new_id and new_id]
        result = await super().update(records, **vals)
        if moving:
            row = {"product": vals["product"]}
            await get_model("Product").fill_sole_variants([row])
            await cls.update(moving, product_variant=row.get("product_variant"))
        return result

    async def create(cls, records):
        # A line that names only its product lands on the variant picking it on the form
        # would (see `Product.fill_sole_variants`).
        await get_model("Product").fill_sole_variants(
            [r for r in records if (r.get("display_type") or "Product") == "Product"]
        )
        return await super().create(records)

    async def _guard_product_edit(self, vals):
        """Refuse changing WHAT a committed line sells (see `product_locked`).

        On a confirmed order the line's delivery and any manufacturing were raised for this
        product in these options; swapping it underneath them would leave the warehouse
        picking — and the shop floor building — the old one, with nothing to say so. A
        committed line changes the way any committed quantity does: reduce it and add the
        new product as a line of its own.
        """
        def _id(value):
            # Callers pass an id or a record; a record is the only other shape.
            return value if value is None or isinstance(value, int) else value.id

        changed = ("product" in vals and _id(vals["product"]) != self.product_id) or (
            "product_variant" in vals and _id(vals["product_variant"]) != self.product_variant_id
        )
        if changed and self.product_locked:
            raise UserError(
                t(
                    "The product on this line can no longer be changed — it has already "
                    "been confirmed or invoiced. Reduce the quantity and add the new "
                    "product as a separate line."
                )
            )

    async def _guard_quantity_edit(self, new_quantity):
        """Enforce the post-confirmation quantity rules (owner-per-concept).

        The ordered quantity is the customer agreement. On a Confirmed order it moves
        freely — up (new demand the inventory bridge fulfils with an additional
        delivery) or down — as long as it does not drop below the **shipped/invoiced
        floor**: ``max(qty_delivered, qty_invoiced)``. Above that floor nothing has
        physically shipped or been billed for the delta, so the change is just the
        agreement resizing (the inventory bridge shrinks the still-open delivery — see
        SaleOrderLineInventory._reduce_open_delivery). Below the floor, goods are at the
        customer or money has been billed, so those units must physically come back or
        be credited — that is a *Return*, not an in-place edit. On a Done or Cancelled
        order the quantity is settled and frozen.

        This rule is intentionally inventory-agnostic: it reads only base-sales fields
        (``qty_delivered``/``qty_invoiced``), so it holds whether or not the inventory
        bridge is installed — a sales-only shop simply floors at what it has invoiced.
        """
        await self.fetch_related("order")
        state = self.order.state if self.order else None
        if state in ("Done", "Cancelled"):
            raise UserError(t("Quantity can't be changed on a {state} order.", state=state.lower()))
        if state != "Confirmed":
            return
        floor = max(self.qty_delivered, self.qty_invoiced)
        if (new_quantity or 0.0) < floor - 1e-9:
            raise UserError(
                t(
                    "Can't reduce below {floor:g} — that quantity has already been delivered "
                    "or invoiced. Use Return to bring those units back or credit them.",
                    floor=floor,
                )
            )

    # =========================================================================
    # PRICING
    # =========================================================================

    def is_pricelist_priced(self) -> bool:
        """Whether the order's pricelist is what sets this line's unit price.

        Three kinds of line answer no, and each for its own reason: a Section or Note
        carries no price at all; a shipping line is quoted by the carrier's live rate (or
        the method's flat charge) and merely borrows the delivery product to hang off, so
        pricing it from a rule would replace a real shipping charge with a list price; and
        a line with no product has nothing to look up.
        """
        return (
            self.display_type == "Product"
            and not self.is_shipping_line
            and bool(self.product_variant)
        )

    def is_price_settled(self) -> bool:
        """Whether this line's financial terms are already fixed.

        Once any of the line is invoiced the price is history — it is corrected by a credit
        note, not by an edit (which is also what `_controlled_edits`' `sale_line_invoiced`
        rule refuses), and a Done or Cancelled order is closed outright. Both read LOCAL
        fields, so this answers on an in-memory line as well as a persisted one.
        """
        return (self.qty_invoiced) > 0 or self.order_state in ("Done", "Cancelled")

    async def page_prices(
        cls, lines, order=None, required_rate: bool = True, failures=None
    ) -> list:
        """Each line's price BEFORE its options — THE answer, for a whole page at once.

        Aligned with `lines`; None for a line no pricelist prices (`is_pricelist_priced`) or
        that has no order. The price is `SaleOrder.product_unit_price`: the order's pricelist
        for the line's quantity, date, customer and unit, else the variant's sale price in the
        order's currency. Deriving a line's price, re-pricing it for a quantity break and
        moving an order onto another pricelist all ask this, so a product costs the same
        whichever of them priced it. The variants, units and list prices are loaded once for
        the page (`_pricing_inputs`), so each line is a dictionary lookup, not a page of reads.

        `order` is the lines' order when the caller holds it (a pass over one order's lines);
        otherwise each line's own is read. `required_rate=False` is the storefront's opt-out
        from a missing exchange rate (see `SaleOrder.repriced_lines`). `failures`, when given,
        collects `{position: error}` for lines the pricelist could not price (a missing rate)
        instead of raising for the first, so the caller decides per line.
        """
        lines = list(lines)
        if not lines:
            return []
        # One line — a row being typed — already holds its variant and unit; batch-loading
        # them again would only add reads.
        variants, units, list_prices = (
            await cls._pricing_inputs(lines) if len(lines) > 1 else ({}, {}, {})
        )
        answers = []
        for line in lines:
            parent = order if order is not None else line.order
            if parent is None or not line.is_pricelist_priced():
                answers.append(None)
                continue
            # The batch answers for every line whose product and unit are saved. Anything it
            # could not (a row still being typed) falls back to the line.
            variant = variants.get(line.product_variant_id)
            unit = units.get(line.uom_id)
            if variant is None or (unit is None and line.uom_id):
                await line.fetch_related("product_variant", "uom")
                variant = variant or line.product_variant
                unit = unit or line.uom
            try:
                answers.append(
                    await parent.product_unit_price(
                        variant,
                        quantity=line.quantity or 1.0,
                        uom=unit,
                        list_price=list_prices.get(line.product_variant_id),
                        required_rate=required_rate,
                    )
                )
            except UserError as error:
                if failures is None:
                    raise
                failures[len(answers)] = error
                answers.append(None)
        return answers

    async def _pricing_inputs(cls, lines):
        """Everything a pricing pass needs about its lines' products, loaded ONCE.

        Returns `(variants by id, units by id, list prices by variant id)`.

        A line on a form arrives as its own single-row page — the payload posts every row
        expanded — so `line.fetch_related("product_variant")` resolves that relation for ONE
        row, and pricing then walks the variant's product, category and unit for that row
        again. None of it needs the database (the rows are in cache), but each is a page
        built per line, and on a hundred-line quote that page building IS the request.
        Loading the distinct records once and handing them to the pricing call makes the
        per-line work a dictionary lookup.

        The list price is included because it comes off the same records: it is the product's
        base plus the surcharges of the variant's attribute values, so reading one loads a
        many-to-many, and every rule type accepts the figure directly
        (`get_product_price(..., list_price=)`).

        Silent about what it cannot answer: a line whose variant or unit has not been saved
        yet has no id to group by and is simply absent, so the caller falls back to asking
        the line.
        """
        variant_ids = {line.product_variant_id for line in lines if line.product_variant_id}
        uom_ids = {line.uom_id for line in lines if line.uom_id}

        units = {}
        if uom_ids:
            UoM = get_model("UoM")
            loaded_units = await UoM.filter(id__in=list(uom_ids)).prefetch_related("category").all()
            units = {unit.id: unit for unit in loaded_units}

        if not variant_ids:
            return {}, units, {}

        ProductVariant = get_model("ProductVariant")
        # Only what pricing is made of. A full variant read also computes the non-stored
        # sales statistics, which are a query per variant — a cost this pass has no use for.
        variants = (
            await ProductVariant.filter(id__in=list(variant_ids))
            .with_fields("id", "product", "attribute_values")
            .prefetch_related("attribute_values", "product")
            .all()
        )
        # One page, so this is one query per LEVEL for every variant rather than per variant —
        # and it pre-answers the walk `get_product_price` would otherwise make per line.
        if variants:
            await RecordList(variants).fetch_related(
                "product", "product__category", "product__uom", "product__uom__category"
            )
        list_prices = {variant.id: await variant.get_sale_price() for variant in variants}
        return {variant.id: variant for variant in variants}, units, list_prices

    async def compose_description(self, variant):
        """The text this line carries for `variant` — THE answer, wherever a line is described.

        The line always OPENS with what the product is — `[SKU] Name (attributes)` — and the
        sales description, when there is one, follows on its own line. It used to replace
        the identity outright, so configuring a sales description quietly cost the line its
        SKU and name: the document then described the product without ever naming it, and
        two different products with similar blurbs read identically. The quote prints this
        split back into heading and detail (the `line_text` filter).
        """
        await variant.fetch_related("product")
        await variant.get_display_name()
        product = variant.product
        identity = variant.display_name or variant.name or (product.name if product else "")
        # Options that ride on the line (Never-mode values and their typed text) exist
        # nowhere else — the variant's display name names only what defines the variant —
        # so the line's own description is the only place they can be read.
        identity = await self._describe_with_options(identity)
        sale_desc = await variant.get_sale_description()
        return f"{identity}\n{sale_desc}" if sale_desc else identity

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    async def _describe_with_options(self, identity):
        """`identity` extended with the choices only the LINE carries.

        The naming itself lives on ProductAttributeValue, shared with every other document
        that offers line-carried options (the POS line is the other one today) — three
        documents describing the same product three ways is exactly what a shared helper is
        for.
        """
        await self.fetch_related("no_variant_values")
        return await get_model("ProductAttributeValue").extend_name(
            identity,
            [v.id for v in (self.no_variant_values or [])],
            self.custom_values,
        )

    @Model.ui_effect("product")
    async def on_product_template_change(self):
        """Resolve the picked product to a variant, or ask which one.

        Picking a product answers the line completely when the product comes in exactly
        one form. When it comes in several it answers nothing yet — a buyer who picked
        "Apex Standing Desk" has not said Bamboo or Walnut, and no recomputation can
        decide that for them. So this hands the question to the configurator rather than
        guessing, and the line stays half-filled (product known, variant not) until the
        answer comes back.
        """
        if not self.product:
            self.product_variant = None
            await self.on_product_change()
            return

        await self.fetch_related("product", "product_variant", "product_variant__product")

        # ALREADY ANSWERED. Two routes arrive here with the question settled: picking a
        # variant directly (which fills the product in from it, and must not then be asked
        # which variant it meant), and the configurator handing its answers back. Both
        # change `product`, so both would otherwise re-open the drawer over a line that is
        # already resolved — and the re-open clears the very variant that caused it.
        answered = bool(
            self.product_variant
            and self.product_variant.product
            and self.product_variant.product.id == self.product.id
        )
        if answered:
            # …unless the user is asking to CHANGE the answer: the picker's "Edit
            # Configuration" re-runs this effect with `reask` naming the field. The drawer
            # opens on the choices the row holds right now — read off the row, never the
            # stored line, which may not exist yet (a line just added, on a quote or a
            # confirmed order) or may lag edits not yet saved. Nothing on the row changes
            # here: if the drawer is dismissed, the line is exactly as it was.
            if self.ctx.get("reask") == "product":
                await self.fetch_related("product_variant__attribute_values", "no_variant_values")
                chosen = [v.id for v in (self.product_variant.attribute_values or [])]
                chosen += [v.id for v in (self.no_variant_values or [])]
                await self._ask_for_configuration(
                    values=chosen,
                    custom_values=dict(self.custom_values or {}),
                    quantity=self.quantity,
                )
            return

        variant = await self.product.sole_variant()
        if variant is not None:
            # What the variant decides follows through the line's own computes.
            self.product_variant = variant
            return

        # Nothing to derive yet — clear a variant left over from a previous product (and,
        # with it, that product's options) rather than leaving the line describing one
        # product and priced as another.
        self.product_variant = None
        await self.on_product_change()

        await self._ask_for_configuration()

    async def _ask_for_configuration(self, values=None, custom_values=None, quantity=None):
        """Open the configurator for this row's product, pre-answered with `values`.

        One request for both ways in — picking a product that still has a question, and
        asking to change an answer already given — so the two cannot open differently.
        """
        # The PRICING CONTEXT travels, not the order. A quotation that has never been saved
        # has no id — and that is the first line of every new quote — but the row on screen
        # always knows its pricelist, customer and date. Handing over only the order id left
        # that drawer with no currency and a list-price preview.
        await self.fetch_related("order", "order__pricelist", "order__contact")
        order = self.order
        ctx = {"default_product": self.product.id}
        if order is not None:
            if order.pricelist:
                ctx["default_pricelist"] = order.pricelist.id
            if order.contact:
                ctx["default_contact"] = order.contact.id
            if order.date:
                ctx["default_date"] = order.date.isoformat()
        if values:
            ctx["default_values"] = values
            ctx["default_custom_values"] = custom_values or {}
        if quantity:
            ctx["default_quantity"] = quantity
        self.request_ui_action(
            {
                "type": "wizard",
                "model": "ProductConfigurator",
                "title": t("Configure Product"),
                # Route the wizard's answers into the row that asked the question, instead
                # of reloading the document around it — the line is mid-edit and unsaved.
                "target": "row",
                # …and then re-derive the line from the answer, exactly as picking a variant
                # inline would. The drawer returns ANSWERS only; the description, unit of
                # measure, taxes, cost and price are the line's own work, and without this
                # the line keeps the variant and none of them — including the description it
                # cannot save without.
                "derive_from": "product_variant",
                "ctx": ctx,
            }
        )

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Clearing the product takes its options with it.

        Options belong to the product that was cleared; leaving them would describe and
        surcharge the next product with the previous one's gift wrap and engraving.
        Everything picking a product DECIDES — description, unit, cost, taxes, surcharge,
        price — is the line's own derivation (`compute_from_product`, `compute_description`,
        `compute_option_price_extra`, `compute_unit_price`) and follows on the form through
        those, as it does on every other path. A change of unit re-prices the same way.
        """
        if self.product_variant:
            return
        self.no_variant_values = [["clear", []]]
        self.custom_values = {}

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        """Re-price for the pricelist's quantity break as the seller types a quantity.

        Deliberately a form effect and not a dependency of the price: a quantity written
        anywhere else — a cart topped up, a bridge resizing a line — must not replace a price
        somebody negotiated. A settled line keeps its price (a price change is a credit note
        — matches the view readonly and the `sale_line_invoiced` freeze rule), and so does a
        line no pricelist prices.
        """
        if not self.is_pricelist_priced() or self.is_price_settled():
            return
        await self.fetch_related("order", "order__pricelist", "order__contact", "order__currency")
        price = (await get_model("SaleOrderLine").page_prices([self]))[0]
        if price is None:
            return
        self.price_unit_original = price
        self.unit_price = price + self.option_price_extra

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("product_variant", "display_type")
    def validate_product_required(self):
        """A product line must name a product, and that product must be resolved.

        Two failures, told apart because they need different things from the user. No
        product at all is an empty line. A product with no variant is a line whose
        configuration was started and abandoned — the product is on screen, so saying
        "Product is required" beside it reads as a bug; what is missing is the choice.
        """
        if self.display_type != "Product":
            return
        if not self.product and not self.product_variant:
            raise ValidationError(t("Pick a product for this line."))
        if not self.product_variant:
            raise ValidationError(
                t("Choose the options for this product before saving the line.")
            )

    @Model.validate("quantity")
    def validate_quantity(self):
        """Ensure quantity is positive for product lines."""
        if self.display_type == "Product" and (self.quantity) <= 0:
            raise ValidationError("Quantity must be greater than zero.")

    @Model.validate("discount")
    def validate_discount(self):
        """Ensure discount is within valid range."""
        if self.discount and (self.discount < 0 or self.discount > 100):
            raise ValidationError("Discount must be between 0 and 100.")

    @Model.validate("uom", "product_variant")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
        if not self.uom or not self.product_variant:
            return
        await self.fetch_related("uom", "product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product
        if not product:
            return
        await product.fetch_related("uom")
        product_uom = product.uom
        if not product_uom:
            return
        if not await self.uom.is_compatible(product_uom):
            await self.uom.fetch_related("category")
            await product_uom.fetch_related("category")
            uom_cat = self.uom.category.name if self.uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                t(
                    "UoM '{uom_name}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom_name}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom_name=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom_name=product_uom.name,
                    product_cat=product_cat,
                )
            )
