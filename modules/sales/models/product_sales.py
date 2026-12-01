# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx



async def _open_sale_orders(line_filter):
    """Open the confirmed sales orders holding lines that match ``line_filter`` — the orders
    the Sales Orders count counts. One opens AS that order; a count that reads "1" should not
    hand back a one-row list to click through (same rule as Deliveries, Purchases, Invoices)."""
    order_ids = sorted(set(
        await get_model("SaleOrderLine").filter(
            line_filter & Q(order__state__in=["Confirmed", "Done"])
        ).values_list("order", flat=True).all()
    ) - {None})
    if not order_ids:
        raise UserError(t("No sales orders found for this product."))
    if len(order_ids) == 1:
        return await get_action(model="SaleOrder", record_id=order_ids[0])
    return await get_action(identifier="sale_order_action", global_filter=f"Q(id__in={order_ids})")

class FkProductOptional(Model):
    """Junction table for variant-specific optional products."""

    _verbose_name = "Product Optional Link"

    product = ManyToOne(
        "ProductVariant",
        related_name="optional_product_links",
        required=True,
        on_delete="CASCADE",
    )
    optional_product = ManyToOne(
        "ProductVariant",
        related_name="suggested_for_links",
        required=True,
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )


class FkProductTemplateOptional(Model):
    """Junction table for template-level (shared) optional products."""

    _verbose_name = "Product Template Optional Link"

    product = ManyToOne(
        "Product",
        related_name="template_optional_product_links",
        required=True,
        on_delete="CASCADE",
    )
    optional_product = ManyToOne(
        "ProductVariant",
        related_name="template_suggested_for_links",
        required=True,
        on_delete="CASCADE",
    )
    sequence = Integer(
        default=10,
        description="Sequence",
    )


class ProductTemplateSales(Model):
    """Sales-specific fields on the product template (the base every variant inherits)."""

    __inherit__ = "Product"

    # === Sales Description (base for all variants) ===
    sale_description = Text(
        description="Sales Description",
        hint="Description shown on sales orders. A variant can override this; if both are empty, the product name is used.",
    )

    # === Optional Products (Cross-sell) — shared across every variant ===
    optional_products = ManyToMany(
        "ProductVariant",
        through="FkProductTemplateOptional",
        related_name="template_suggested_for",
        description="Optional Products",
        # These are also what an online store's Related Products section shows on this
        # product's page, so the hint has to say so: a merchant curating for quotes is
        # changing their shop at the same time, and a hint that named only quotes made that
        # a surprise.
        hint=(
            "Cross-sell items suggested whenever any variant of this product is added to a "
            "quote, and shown as related products on its online store page."
        ),
        # A cross-sell suggestion has to be something the customer can actually buy.
        filter="Q(sale_allowed=True)",
    )

    # === Invoicing ===
    # Per-product override of the sales order's invoice policy. "Follow the Sales
    # Order" (the default) means the product states no opinion and the line takes
    # its order's policy — itself defaulted from the company's Sales setting. Set
    # one of the other two when the product's nature decides the basis regardless
    # of the order: a fixed-price licence always bills ordered; a consultancy day
    # or a metered service always bills what was actually delivered.
    # "No opinion" is a named value, not a blank: the form draws this as a radio
    # group, which can neither show nor return to an empty state, and an empty
    # cell in a list reads as "nobody set this" rather than "deliberately inherits".
    # Lives on the template, not the variant: the billing basis follows what the
    # product *is*, which every size/colour of it shares.
    invoice_policy = Selection(
        choices=["Follow the Sales Order", "Ordered Quantities", "Delivered Quantities"],
        max_length=50,
        default="Follow the Sales Order",
        description="Invoicing Policy",
        hint="Billing basis for this product's lines. Follow the Sales Order bills each line by the policy of the order it is sold on; Ordered Quantities or Delivered Quantities bills this product that way on every order, whatever the order's own policy says.",
    )

    # === Sales Statistics — the template's, across every variant (the variant form counts
    # its own). Confirmed orders only, the same rows the variant's figures count.
    sales_count = Integer(
        description="Sales Count",
        calculate="compute_sales_count",
        store=False,
    )
    total_qty_sold = Float(
        description="Total Qty Sold",
        calculate="compute_sales_count",
        store=False,
        precision="uom__rounding",
        suffix_field="uom",
    )

    @Model.calculate()
    async def compute_sales_count(self):
        """One grouped query for the page, keyed by template."""
        for record in self:
            record.sales_count = 0
            record.total_qty_sold = 0.0
        ids = [record.id for record in self if record.id]
        if not ids:
            return
        rows = (
            await get_model("SaleOrderLine").filter(
                product_variant__product__in=ids,
                order__state__in=["Confirmed", "Done"],
            )
            .order_by()
            .annotate(lines_count=Count(), qty_total=Sum("quantity"))
            .group_by("product_variant__product__id")
            .all()
        )
        by_product = {row["product_variant__product__id"]: row for row in rows}
        for record in self:
            row = by_product.get(record.id) or {}
            record.sales_count = row.get("lines_count") or 0
            record.total_qty_sold = row.get("qty_total") or 0.0

    async def action_view_sales(self):
        """The confirmed sales orders selling any variant of this product."""
        return await _open_sale_orders(Q(product_variant__product=self.id))


class ProductSales(Model):
    """Sales-specific fields on a variant — the per-variant override layer."""

    __inherit__ = "ProductVariant"

    # === Sales Description (per-variant override) ===
    sale_description = Text(
        description="Sales Description",
        hint="Overrides the product's sales description for this variant. Leave empty to inherit the product's.",
    )

    # === Optional Products (Cross-sell) — extra suggestions for this variant only ===
    optional_products = ManyToMany(
        "ProductVariant",
        through="FkProductOptional",
        related_name="suggested_for",
        description="Optional Products",
        hint="Cross-sell items specific to this variant, added on top of the product's shared optional products.",
        filter="Q(sale_allowed=True)",
    )

    # === Invoicing (the product's setting, editable from here) ===
    # A user reaching a product from a sales order line lands on the VARIANT form, so a
    # template-only setting would be invisible exactly where it's questioned. Writable
    # related_field, like the other template settings on this model: the basis belongs to the
    # product, so editing it here edits the product's — every variant of it moves together.
    invoice_policy = Selection(
        choices=["Follow the Sales Order", "Ordered Quantities", "Delivered Quantities"],
        max_length=50,
        description="Invoicing Policy",
        hint="Billing basis for this product's lines, shared by every variant. Follow the Sales Order bills each line by the policy of the order it is sold on; Ordered Quantities or Delivered Quantities bills this product that way on every order, whatever the order's own policy says.",
        related_field="product__invoice_policy",
        store=False,
        readonly=False,
    )

    # === Sales Statistics ===
    sales_count = Integer(
        description="Sales Count",
        calculate="compute_sales_count",
        store=False,
    )

    total_qty_sold = Float(
        description="Total Qty Sold",
        calculate="compute_sales_count",
        store=False,
        precision="uom__rounding",
        suffix_field="uom",
    )

    # =========================================================================
    # EFFECTIVE (base + override) ACCESSORS
    # =========================================================================

    async def get_sale_description(self):
        """The description to show on a sales order: variant override, else the product's."""
        await self.fetch_related("product")
        return self.sale_description or (self.product.sale_description if self.product else None)

    async def get_optional_variants(self):
        """Cross-sell variants for this variant: the product's shared set unioned with this
        variant's own extras (deduped, product-level first)."""
        await self.fetch_related(
            "optional_products", "product", "product__optional_products"
        )
        result = {}
        if self.product:
            for variant in self.product.optional_products or []:
                result[variant.id] = variant
        for variant in self.optional_products or []:
            result[variant.id] = variant
        return list(result.values())

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_sales_count(self):
        """Compute sales statistics for this product.

        Both statistics come off the same rows, so they are one query — and one query
        for the whole PAGE, grouped by variant, not one per variant. A variant list, or
        a document whose lines are being repriced, computes every row it shows in a
        single call; asking per record made that a round trip per row.
        """
        SaleOrderLine = get_model("SaleOrderLine")

        for record in self:
            record.sales_count = 0
            record.total_qty_sold = 0.0
        ids = [record.id for record in self if record.id]
        if not ids:
            return

        rows = (
            await SaleOrderLine.filter(
                product_variant__in=ids,
                order__state__in=["Confirmed", "Done"],
            )
            .order_by()
            .annotate(lines_count=Count(), qty_total=Sum("quantity"))
            .group_by("product_variant__id")
            .all()
        )
        by_variant = {row["product_variant__id"]: row for row in rows}
        for record in self:
            row = by_variant.get(record.id) or {}
            record.sales_count = row.get("lines_count") or 0
            record.total_qty_sold = row.get("qty_total") or 0.0

    # =========================================================================
    # ACTIONS
    # =========================================================================

    @Model.method
    async def action_view_sales(cls, records):
        """The confirmed sales orders selling this variant — the ones Sales Orders counts."""
        return await _open_sale_orders(Q(product_variant=records[0].id))
