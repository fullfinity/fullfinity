from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class FkTemplateOptionalProduct(Model):
    """Junction table for template optional products."""

    _verbose_name = "Template Optional Product"

    template = ManyToOne(
        "SaleQuoteTemplate",
        related_name="optional_product_links",
        required=True,
        on_delete="CASCADE",
    )
    product = ManyToOne(
        "ProductVariant",
        related_name="template_optional_links",
        required=True,
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )


class SaleQuoteTemplate(Model):
    """Template for quickly creating quotes with predefined products."""

    _verbose_name = "Quote Template"
    _name_field = "name"
    _order_by = ["sequence ASC", "name ASC"]

    # === Identity ===
    name = Char(
        max_length=255,
        description="Template Name",
        required=True,
    )
    active = Boolean(
        default=True,
        description="Active",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Validity ===
    validity_days = Integer(
        default=30,
        description="Quote Validity (Days)",
        hint="Number of days the quote is valid",
    )

    # === Template Lines ===
    lines = OneToMany(
        "SaleQuoteTemplateLine",
        related_name="template",
        description="Products",
    )

    # === Optional Products (Cross-sell suggestions) ===
    optional_products = ManyToMany(
        "ProductVariant",
        through="FkTemplateOptionalProduct",
        related_name="optional_in_templates",
        description="Optional Products",
        hint="Products to suggest as add-ons when using this template",
    )

    # === Content ===
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Default terms and conditions for quotes",
    )
    note = Text(
        description="Notes",
        hint="Default internal notes",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        related_name="quote_templates",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_create_quote(cls, records, **kwargs):
        """Create a new quote from this template.

        Accepts optional kwargs:
            contact: Contact ID or instance to set on the quote.
        """
        template = records[0]

        env = env_ctx.get()
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        await template.fetch_related("lines", "company")

        # Calculate validity date
        from datetime import date, timedelta

        validity_date = None
        if template.validity_days:
            validity_date = date.today() + timedelta(days=template.validity_days)

        # Get default pricelist for the company
        Pricelist = get_model("Pricelist")
        default_pricelist = (
            await Pricelist.filter(
                company=template.company,
                active=True,
            )
            .order_by("sequence ASC")
            .first()
        )

        # Resolve contact from kwargs or context
        contact = kwargs.get("contact") or (template._ctx or {}).get("contact")
        if not contact:
            raise UserError("A customer is required to create a quote from a template.")

        # Create the quote
        order = await SaleOrder.create(
            state="Quote",
            company=template.company,
            contact=contact,
            pricelist=default_pricelist,
            validity_date=validity_date,
            terms_conditions=template.terms_conditions,
            note=template.note,
        )

        order_id = order[0].id

        # Create order lines from template lines
        for line in template.lines or []:
            await line.fetch_related("product_variant", "taxes")

            tax_ids = [["L", t.id] for t in (line.taxes or [])] if line.taxes else []

            await SaleOrderLine.create(
                order=order_id,
                sequence=line.sequence,
                display_type=line.display_type,
                product_variant=line.product_variant.id if line.product_variant else None,
                description=line.description,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                unit_price=line.unit_price,
                discount=line.discount,
                taxes=tax_ids,
            )

        # Return action to view the created quote
        return await get_action(
            model="SaleOrder",
            record_id=order_id,
        )


class FkTemplateLineTax(Model):
    """Junction table for template line taxes."""

    _verbose_name = "Template Line Tax"

    line = ManyToOne(
        "SaleQuoteTemplateLine",
        related_name="tax_links",
        required=True,
        on_delete="CASCADE",
    )
    tax = ManyToOne(
        "Tax",
        related_name="template_line_links",
        required=True,
        on_delete="CASCADE",
    )


class SaleQuoteTemplateLine(Model):
    """Line item in a quote template."""

    _verbose_name = "Quote Template Line"
    _order_by = ["sequence ASC", "id ASC"]

    # === Parent Reference ===
    template = ManyToOne(
        "SaleQuoteTemplate",
        related_name="lines",
        required=True,
        description="Template",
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
        related_name="quote_template_lines",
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
    )
    uom = ManyToOne(
        "UoM",
        related_name="quote_template_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        default=0.0,
        currency_field="currency",
        hint="Leave at 0 to use product's current price",
    )
    discount = Float(
        description="Discount %",
        default=0.0,
    )

    # === Taxes ===
    taxes = ManyToMany(
        "Tax",
        through="FkTemplateLineTax",
        related_name="quote_template_lines",
        description="Taxes",
    )

    # === Related ===
    currency = ManyToOne(
        "Currency",
        related_name="quote_template_lines",
        description="Currency",
        related_field="template__company__currency",
        store=False,
        on_delete="SET NULL",
    )

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("product_variant")
    async def on_product_change(self):
        """Auto-populate fields when product changes."""
        if not self.product_variant:
            return

        await self.fetch_related("product_variant", "product_variant__product", "product_variant__product__uom")
        variant = self.product_variant
        product = variant.product

        # Set description
        await variant.get_display_name()
        self.description = variant.display_name or variant.name or (product.name if product else "")

        # Set UoM
        if product and product.uom:
            self.uom = product.uom

        # Set default price from variant's sale price
        self.unit_price = await variant.get_sale_price()

        # Set taxes from product
        if product:
            await product.fetch_related("sale_taxes")
            if product.sale_taxes:
                self.taxes = list(product.sale_taxes)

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
