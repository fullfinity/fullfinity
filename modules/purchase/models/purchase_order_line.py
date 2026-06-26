from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.exceptions import ValidationError
from fullfinity.engine.utils import round_float


class FkPurchaseLineTax(Model):
    """Junction table for PurchaseOrderLine to Tax many-to-many relationship."""

    _verbose_name = "Purchase Line Tax"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="tax_links",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="purchase_line_links",
        required=True,
        on_delete="CASCADE",
    )


class FkPurchaseLineBillLine(Model):
    """Junction table for linking purchase lines to vendor bill lines."""

    _verbose_name = "Purchase Line Bill Line Link"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="bill_line_links",
        required=True,
        on_delete="CASCADE",
    )
    bill_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="purchase_line_links",
        required=True,
        on_delete="CASCADE",
    )


class PurchaseOrderLine(Model):
    _verbose_name = "Purchase Order Line"
    _order_by = ["sequence ASC", "id ASC"]

    # === Parent Reference ===
    order = ManyToOne(
        "PurchaseOrder",
        related_name="lines",
        required=True,
        description="Purchase Order",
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

    # === Product ===
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="purchase_order_lines",
        description="Product",
        on_delete="RESTRICT",
    )
    description = Text(
        description="Description",
        required=True,
    )

    # === Quantities ===
    quantity = Float(
        description="Quantity",
        default=1.0,
        required=True,
        precision="uom__rounding",
    )
    uom = ManyToOne(
        "UoM",
        related_name="purchase_order_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # === Quantity Tracking ===
    qty_billed = Float(
        description="Billed",
        default=0.0,
        calculate="compute_qty_billed",
        store=True,
    )
    qty_to_bill = Float(
        description="To Bill",
        calculate="compute_qty_to_bill",
        store=True,
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        default=0.0,
        required=True,
        currency_field="currency",
    )
    discount = Float(
        description="Discount %",
        default=0.0,
    )

    # === Taxes ===
    taxes = ManyToMany(
        "Tax",
        through="FkPurchaseLineTax",
        related_name="purchase_order_lines",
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
        related_name="purchase_order_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )
    currency = ManyToOne(
        "Currency",
        related_name="purchase_order_lines_currency",
        description="Currency",
        related_field="order__currency",
        store=False,
        on_delete="SET NULL",
    )
    company = ManyToOne(
        "Company",
        related_name="purchase_order_lines_company",
        description="Company",
        related_field="order__company",
        store=False,
        on_delete="SET NULL",
    )

    # === Report Related Fields (stored for pivot/reporting) ===
    order_vendor = ManyToOne(
        "Contact",
        related_name="purchase_order_lines_vendor",
        description="Vendor",
        related_field="order__vendor",
        on_delete="SET NULL",
    )
    order_date = Date(
        description="Order Date",
        related_field="order__date",
    )
    order_state = Selection(
        choices=["RFQ", "Sent", "Purchase Order", "Done", "Cancelled"],
        description="Order Status",
        related_field="order__state",
    )
    order_user = ManyToOne(
        "User",
        related_name="purchase_order_lines_user",
        description="Buyer",
        related_field="order__user",
        on_delete="SET NULL",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="purchase_order_lines_category",
        description="Product Category",
        related_field="product_variant__product__category",
        on_delete="SET NULL",
    )

    # === Bill Tracking ===
    bill_lines = ManyToMany(
        "FinancialDocumentLine",
        through="FkPurchaseLineBillLine",
        related_name="purchase_lines",
        description="Bill Lines",
        clone=False,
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

            qty = record.quantity or 0.0
            price = record.unit_price or 0.0
            discount = record.discount or 0.0

            subtotal = qty * price * (1 - discount / 100)

            await record.fetch_related("order", "order__currency")
            rounding = 0.01
            if record.order and record.order.currency:
                rounding = record.order.currency.rounding or 0.01

            record.subtotal = round_float(subtotal, rounding=rounding)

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
        "bill_lines",
        "bill_lines__quantity",
        "bill_lines__financial_document__state",
        "bill_lines__financial_document__type",
    )
    async def compute_qty_billed(self):
        """Compute billed quantity from vendor bill lines."""
        await self.fetch_related("bill_lines", "bill_lines__financial_document")

        total_billed = 0.0
        for bill_line in self.bill_lines or []:
            if bill_line.financial_document:
                await bill_line.fetch_related("financial_document")
                if bill_line.financial_document.state == "Posted":
                    if bill_line.financial_document.type in ["Credit Note", "Debit Note"]:
                        total_billed -= bill_line.quantity or 0.0
                    else:
                        total_billed += bill_line.quantity or 0.0

        self.qty_billed = total_billed

    @Model.calculate("quantity", "qty_billed")
    async def compute_qty_to_bill(self):
        """Compute quantity remaining to bill."""
        for record in self:
            qty_to_bill = (record.quantity or 0.0) - (record.qty_billed or 0.0)
            record.qty_to_bill = max(0.0, qty_to_bill)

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
            "order__vendor",
            "order__tax_rule",
        )

        variant = self.product_variant
        product = variant.product

        # Set description: purchase_description > vendor product name > display name
        purchase_desc = variant.purchase_description
        if not purchase_desc and product:
            purchase_desc = product.purchase_description

        if purchase_desc:
            self.description = purchase_desc
        else:
            await variant.get_display_name()
            self.description = variant.display_name or variant.name or (product.name if product else "")

        # Get vendor entry for pricing and UoM
        vendor_entry = None
        price = None
        vendor = self.order.vendor if self.order else None

        if vendor and product:
            ProductVendor = get_model("ProductVendor")
            vendor_entry = await ProductVendor.get_best_vendor(
                product=product,
                vendor=vendor,
                quantity=self.quantity or 1.0,
                product_variant=variant,
            )
            if vendor_entry:
                price = vendor_entry.price
                # Use vendor product name as description if no purchase_description
                if not purchase_desc and vendor_entry.vendor_product_name:
                    self.description = vendor_entry.vendor_product_name

        # Set UoM: prefer vendor_uom, fallback to product.uom
        if vendor_entry and vendor_entry.vendor_uom:
            self.uom = vendor_entry.vendor_uom
        elif product and product.uom:
            self.uom = product.uom

        if price is None:
            price = variant.cost_price or 0.0
            if not price and product:
                price = product.cost_price or 0.0

        self.unit_price = price

        # Set taxes from product (purchase taxes)
        if product:
            await product.fetch_related("purchase_taxes")
            taxes = list(product.purchase_taxes or [])

            # Apply tax rule mapping
            if taxes and self.order and self.order.tax_rule:
                fp = self.order.tax_rule
                taxes = await fp.map_tax(taxes)

            if taxes:
                self.taxes = taxes

    @Model.ui_effect("quantity")
    async def on_quantity_change(self):
        """Update price when quantity changes (for quantity-based vendor pricing)."""
        if not self.product_variant or not self.order:
            return

        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "order",
            "order__vendor",
        )

        variant = self.product_variant
        product = variant.product
        vendor = self.order.vendor if self.order else None

        if vendor and product:
            ProductVendor = get_model("ProductVendor")
            vendor_price, _, _ = await ProductVendor.get_vendor_price(
                product=product,
                vendor=vendor,
                quantity=self.quantity or 1.0,
                product_variant=variant,
            )
            if vendor_price is not None:
                self.unit_price = vendor_price

    @Model.ui_effect("uom")
    async def on_uom_change(self):
        """Convert price when UoM changes."""
        if not self.product_variant or not self.uom:
            return

        await self.fetch_related(
            "uom",
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "order",
            "order__vendor",
        )
        product = self.product_variant.product
        if not product or not product.uom:
            return

        # Get vendor price and determine which UoM the price is expressed in
        price = None
        price_uom = product.uom  # Default: price is per product base UoM
        vendor = self.order.vendor if self.order else None

        if vendor and product:
            ProductVendor = get_model("ProductVendor")
            vendor_price, _, vendor_uom = await ProductVendor.get_vendor_price(
                product=product,
                vendor=vendor,
                quantity=self.quantity or 1.0,
                product_variant=self.product_variant,
            )
            if vendor_price is not None:
                price = vendor_price
                if vendor_uom:
                    price_uom = vendor_uom

        if price is None:
            price = self.product_variant.cost_price or (product.cost_price if product else 0) or 0.0

        # Convert price if line UoM differs from the price's UoM
        if price_uom and self.uom.id != price_uom.id:
            price_factor = price_uom.factor or 1.0
            line_factor = self.uom.factor or 1.0
            price = price * (line_factor / price_factor)

        self.unit_price = price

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
