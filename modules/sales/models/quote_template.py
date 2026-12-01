# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *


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
        clone=True,
    )

    # === Optional Products (Cross-sell suggestions) ===
    optional_products = ManyToMany(
        "ProductVariant",
        through="FkTemplateOptionalProduct",
        related_name="optional_in_templates",
        description="Optional Products",
        hint="Offered as add-ons on quotes made from this template — Add Optional Products on the quote adds them, beside the optional products of the quote's own products.",
        filter="Q(sale_allowed=True)",
    )

    # === Content ===
    terms_conditions = Text(
        description="Terms & Conditions",
        hint="Default terms and conditions for quotes",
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
        """Start a quotation from this template.

        From the template's form (no customer): open a NEW quote with the template as its
        `quote_template` default. A quotation needs a customer and the template's form has
        nowhere to pick one, so the quote is not created here — the new-quote form runs the
        same effect as picking the template on a quote by hand
        (`SaleOrder.on_quote_template_change`), and the salesperson picks the customer
        before anything is saved.

        Called with `contact` (the API, an integration): the quote is created for that
        customer and opened. Both build the lines from `SaleOrder.template_line_values`,
        so the two doors cannot disagree on price, unit or taxes.
        """
        template = records[0]
        # `**kwargs`, not a named parameter: `@Model.method` forwards keyword arguments only
        # to a method that declares `**kwargs`.
        contact = kwargs.get("contact")
        if not contact:
            return await get_action(
                identifier="sale_quote_action",
                model="SaleOrder",
                record_id="new",
                ctx={"default_quote_template": template.id},
            )

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        await template.fetch_related("company")
        vals = {
            "state": "Quote",
            "company": template.company,
            "contact": contact,
            "quote_template": template.id,
            # Pricelist, payment terms and tax rule follow the customer on the order; its
            # validity and terms follow the template (SaleOrder.compute_from_quote_template).
        }
        order = (await SaleOrder.create(**vals))[0]
        order = await SaleOrder.filter(id=order.id).first()

        for line in await order.template_line_values(template):
            variant = line.pop("product_variant")
            uom = line.pop("uom")
            taxes = line.pop("taxes")
            await SaleOrderLine.create(
                order=order.id,
                product_variant=variant.id if variant else None,
                uom=uom.id if uom else None,
                taxes=[["set", [tax.id for tax in taxes]]],
                **line,
            )

        return await get_action(model="SaleOrder", record_id=order.id)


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
    _name_field = "description"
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
        filter="Q(sale_allowed=True)",
    )
    # What picking the product decides — description, unit, price and taxes — is the
    # line's own derivation (`compute_from_product`), on the form and on every other path;
    # each stays the author's to change.
    description = Text(
        description="Description",
        required=True,
        calculate="compute_description",
        store=True,
        readonly=False,
    )

    # === Quantities ===
    quantity = Float(
        description="Quantity",
        default=1.0,
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="quote_template_lines",
        description="Unit of Measure",
        on_delete="SET NULL",
        filter="Q(category=product_uom_category)",
        calculate="compute_from_product",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="quote_template_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="product_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    # === Pricing ===
    unit_price = Monetary(
        description="Unit Price",
        currency_field="currency",
        hint="Leave at 0 to price the line at the product's current price on the quote's pricelist when a quote is made from this template.",
        calculate="compute_from_product",
        store=True,
        readonly=False,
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
        filter="Q(applies_on='Sale') | Q(applies_on='Both')",
        calculate="compute_from_product",
        store=True,
        readonly=False,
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
    # DERIVED FROM THE PRODUCT
    # =========================================================================

    @Model.calculate("product_variant", "display_type", "template")
    async def compute_from_product(self):
        """The unit, price and taxes the product implies — cleared with the product, so a
        quote built from this template never starts with a line pricing a product it no
        longer names.

        The price is the variant's sale price in the currency this template line is
        denominated in (`template__company__currency`) rather than the product's, at the
        TEMPLATE's company's rate — a template belonging to one company must not be priced
        off whichever company the person editing it happens to default to.
        """
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__product__uom",
            "product_variant__product__sale_taxes",
            "template",
            "template__company",
            "template__company__currency",
        )
        lines = list(self)
        if not lines:
            return
        prices = {}
        for line in lines:
            variant = line.product_variant
            if line.display_type != "Product" or not variant:
                line.uom = None
                line.unit_price = 0.0
                line.taxes = []
                continue
            product = variant.product
            line.uom = product.uom if product else None
            company = line.template.company if line.template else None
            key = (variant.id, company.id if company else None)
            if key not in prices:
                prices[key] = await variant.get_sale_price_in(
                    company.currency if company else None,
                    company_id=company.id if company else None,
                )
            line.unit_price = prices[key]
            # As the author would leave them; a quote charges them through its customer's
            # own tax rule (SaleOrder.template_line_values).
            line.taxes = list(product.sale_taxes or []) if product else []

    @Model.calculate("product_variant", "display_type")
    async def compute_description(self):
        """The product's name — what a quote built from this template opens the line with."""
        await self.fetch_related(
            "product_variant",
            "product_variant__product",
            "product_variant__attribute_values",
            "product_variant__attribute_values__attribute",
        )
        lines = list(self)
        if not lines:
            return
        for line in lines:
            variant = line.product_variant
            if line.display_type != "Product":
                line.description = line.description  # a section or note says what was typed
                continue
            if not variant:
                line.description = ""
                continue
            await variant.get_display_name()
            product = variant.product
            line.description = variant.display_name or variant.name or (product.name if product else "")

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
