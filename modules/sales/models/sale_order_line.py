from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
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
    _order_by = ["sequence ASC", "id ASC"]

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
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="sale_order_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Text(description="Description", required=True)

    # === Quantities ===
    quantity = Float(
        description="Quantity",
        default=1.0,
        required=True,
        precision="uom__rounding",
    )
    uom = ManyToOne(
        "UoM",
        related_name="sale_order_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # === Quantity Tracking ===
    qty_invoiced = Float(
        description="Invoiced",
        default=0.0,
        calculate="compute_qty_invoiced",
        store=True,
    )
    qty_to_invoice = Float(
        description="To Invoice",
        calculate="compute_qty_to_invoice",
        store=True,
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        default=0.0,
        required=True,
        currency_field="currency",
    )
    price_unit_original = Monetary(
        description="Original Price",
        currency_field="currency",
        hint="Price before discounts (from pricelist)",
    )
    discount = Float(
        description="Discount %",
        default=0.0,
    )

    # === Taxes ===
    taxes = ManyToMany(
        "Tax",
        through="FkSaleLineTax",
        related_name="sale_order_lines",
        description="Taxes",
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
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate("quantity", "unit_price", "discount", "taxes")
    async def compute_amounts(self):
        """Compute line subtotal and total including taxes."""
        for record in self:
            if record.display_type != "Product":
                record.subtotal = 0.0
                record.price_total = 0.0
                continue

            # Calculate subtotal (after discount)
            qty = record.quantity or 0.0
            price = record.unit_price or 0.0
            discount = record.discount or 0.0

            subtotal = qty * price * (1 - discount / 100)

            # Get currency rounding
            await record.fetch_related("order", "order__currency")
            rounding = 0.01
            if record.order and record.order.currency:
                rounding = record.order.currency.rounding or 0.01

            record.subtotal = round_float(subtotal, rounding=rounding)

            # Calculate taxes
            await record.fetch_related("taxes")
            tax_amount = 0.0

            if record.taxes:
                env = env_ctx.get()
                Tax = get_model("Tax")
                tax_result = await Tax.compute_tax(
                    list(record.taxes),
                    record.subtotal,
                    is_refund=False,
                    totals_only=True,
                )
                tax_amount = tax_result.get("total", 0.0)

            record.price_total = round_float(record.subtotal + tax_amount, rounding=rounding)

    @Model.calculate(
        "invoice_lines",
        "invoice_lines__quantity",
        "invoice_lines__financial_document__state",
        "invoice_lines__financial_document__type",
    )
    async def compute_qty_invoiced(self):
        """Compute invoiced quantity from invoice lines."""
        await self.fetch_related("invoice_lines", "invoice_lines__financial_document")

        total_invoiced = 0.0
        for inv_line in self.invoice_lines or []:
            # Only count posted invoices
            if inv_line.financial_document:
                await inv_line.fetch_related("financial_document")
                if inv_line.financial_document.state == "Posted":
                    # Handle credit notes (negative)
                    if inv_line.financial_document.type in ["Credit Note", "Debit Note"]:
                        total_invoiced -= inv_line.quantity or 0.0
                    else:
                        total_invoiced += inv_line.quantity or 0.0

        self.qty_invoiced = total_invoiced

    @Model.calculate("quantity", "qty_invoiced", "order__invoice_policy")
    async def compute_qty_to_invoice(self):
        """Compute quantity remaining to invoice.

        Note: When invoice_policy is "Delivered Quantities", qty_delivered field is used
        if available (added by sale_inventory module). Otherwise falls back
        to ordered quantity.
        """
        for record in self:
            await record.fetch_related("order")

            invoice_policy = "Ordered Quantities"
            if record.order:
                invoice_policy = record.order.invoice_policy or "Ordered Quantities"

            if invoice_policy == "Delivered Quantities":
                # qty_delivered is added by sale_inventory module via __inherit__
                qty_delivered = record.qty_delivered if record.qty_delivered else 0.0
                qty_to_invoice = qty_delivered - (record.qty_invoiced or 0.0)
            else:  # Ordered
                qty_to_invoice = (record.quantity or 0.0) - (record.qty_invoiced or 0.0)

            record.qty_to_invoice = max(0.0, qty_to_invoice)

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Auto-populate fields when product changes."""
        if not self.product_variant:
            return

        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "order",
            "order__pricelist",
            "order__tax_rule",
        )

        env = env_ctx.get()

        variant = self.product_variant
        product = variant.product

        # Set description - use sale_description if available, else display name
        sale_desc = variant.sale_description
        if sale_desc:
            self.description = sale_desc
        else:
            await variant.get_display_name()
            self.description = variant.display_name or variant.name or (product.name if product else "")

        # Set UoM
        if product and product.uom:
            self.uom = product.uom

        # Get price from pricelist or default sale price
        price = 0.0
        if self.order and self.order.pricelist:
            pricelist = self.order.pricelist
            price = await pricelist.get_product_price(
                variant,
                quantity=self.quantity or 1.0,
                as_of_date=self.order.date,
                contact=self.order.contact,
                uom=self.uom,
            )
        if not price:
            # Fall back to variant's sale price
            price = await variant.get_sale_price()

        self.unit_price = price
        self.price_unit_original = price

        # Set taxes from product
        if product:
            await product.fetch_related("sale_taxes")
            taxes = list(product.sale_taxes or [])

            # Apply tax rule mapping
            if taxes and self.order and self.order.tax_rule:
                fp = self.order.tax_rule
                taxes = await fp.map_tax(taxes)

            if taxes:
                self.taxes = taxes

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        """Update price when quantity changes (for quantity-based pricing)."""
        if not self.product_variant or not self.order:
            return

        await self.fetch_related("uom", "order", "order__pricelist")

        if self.order.pricelist:
            price = await self.order.pricelist.get_product_price(
                self.product_variant,
                quantity=self.quantity or 1.0,
                as_of_date=self.order.date,
                contact=self.order.contact,
                uom=self.uom,
            )
            if price:
                self.unit_price = price

    @Model.ui_effect("uom")
    async def on_uom_change(self):
        """Re-fetch price when UoM changes (price may differ by UoM)."""
        if not self.product_variant or not self.uom or not self.order:
            return

        await self.fetch_related("uom", "product_variant", "order", "order__pricelist")

        if self.order.pricelist:
            price = await self.order.pricelist.get_product_price(
                self.product_variant,
                quantity=self.quantity or 1.0,
                as_of_date=self.order.date,
                contact=self.order.contact,
                uom=self.uom,
            )
            if price:
                self.unit_price = price
                self.price_unit_original = price

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("product_variant", "display_type")
    def validate_product_required(self):
        """Ensure product is set for product lines."""
        if self.display_type == "Product" and not self.product_variant:
            raise ValidationError("Product is required.")

    @Model.validate("quantity")
    def validate_quantity(self):
        """Ensure quantity is positive for product lines."""
        if self.display_type == "Product" and (self.quantity or 0) <= 0:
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
                f"UoM '{self.uom.name}' ({uom_cat}) is not compatible with "
                f"product UoM '{product_uom.name}' ({product_cat}). "
                "Please select a UoM from the same category."
            )
