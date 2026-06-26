from fullfinity.engine.base import *
from datetime import date


class ProductVendor(Model):
    """Vendor-specific pricing and lead time for a product."""

    _verbose_name = "Product Vendor"
    _name_field = "vendor"
    _order_by = ["sequence ASC", "min_qty ASC", "price ASC"]

    # === Vendor ===
    vendor = ManyToOne(
        "Contact",
        required=True,
        on_delete="CASCADE",
        related_name="product_vendor_entries",
        description="Vendor",
    )

    # === Product ===
    product = ManyToOne(
        "Product",
        required=True,
        on_delete="CASCADE",
        related_name="vendor_pricelists",
        description="Product",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        on_delete="CASCADE",
        related_name="vendor_pricelists",
        description="Product Variant",
        hint="Leave empty to apply to all variants",
    )

    # === Vendor Product Info ===
    vendor_product_name = Char(
        max_length=255,
        description="Vendor Product Name",
        hint="Product name used by the vendor",
    )
    vendor_product_code = Char(
        max_length=100,
        description="Vendor Code",
        hint="Product code/SKU used by the vendor",
    )
    vendor_uom = ManyToOne(
        "UoM",
        on_delete="SET NULL",
        related_name="product_vendor_entries",
        description="Vendor UoM",
        hint="Unit of measure used by the vendor. Price is per this UoM. Leave empty to use product's base UoM.",
    )

    # === Pricing ===
    price = Monetary(
        default=0.0,
        required=True,
        description="Price",
        currency_field="currency",
    )
    currency = ManyToOne(
        "Currency",
        on_delete="SET NULL",
        related_name="product_vendor_entries",
        description="Currency",
    )

    # === Conditions ===
    min_qty = Float(
        default=1.0,
        description="Min. Quantity",
        hint="Minimum quantity to get this price",
    )
    lead_time = Integer(
        default=0,
        description="Lead Time (Days)",
        hint="Number of days from order to delivery",
    )

    # === Validity ===
    date_start = Date(
        description="Start Date",
        hint="Price is valid from this date",
    )
    date_end = Date(
        description="End Date",
        hint="Price is valid until this date",
    )

    # === Ordering ===
    sequence = Integer(
        default=10,
        description="Sequence",
    )

    # === Company ===
    company = ManyToOne(
        "Company",
        on_delete="CASCADE",
        related_name="product_vendor_entries",
        description="Company",
    )

    # =========================================================================
    # VALIDATION
    # =========================================================================

    @Model.validate("vendor_uom", "product")
    async def validate_vendor_uom_category(self):
        """Ensure vendor_uom is compatible with product's base UoM (same category)."""
        if not self.vendor_uom or not self.product:
            return
        await self.fetch_related("vendor_uom", "product")
        await self.product.fetch_related("uom")
        product_uom = self.product.uom
        if not product_uom:
            return
        if not await self.vendor_uom.is_compatible(product_uom):
            await self.vendor_uom.fetch_related("category")
            await product_uom.fetch_related("category")
            vendor_cat = self.vendor_uom.category.name if self.vendor_uom.category else "No Category"
            product_cat = product_uom.category.name if product_uom.category else "No Category"
            raise UserError(
                f"Vendor UoM '{self.vendor_uom.name}' ({vendor_cat}) is not compatible with "
                f"product UoM '{product_uom.name}' ({product_cat}). "
                "Please select a UoM from the same category."
            )

    # =========================================================================
    # LOOKUP METHODS
    # =========================================================================

    async def get_best_vendor(cls, product, quantity=1.0, as_of_date=None, vendor=None, product_variant=None):
        """Find the best matching vendor pricelist entry for a product.

        Priority: variant-specific over product-level, then sequence ASC,
        highest qualifying min_qty, lowest price.

        Returns:
            ProductVendor instance or None
        """
        if as_of_date is None:
            as_of_date = date.today()

        ProductVendor = get_model("ProductVendor")

        filters = Q(product=product) & Q(min_qty__lte=quantity)

        if vendor:
            filters = filters & Q(vendor=vendor)

        # Date validity
        filters = filters & (Q(date_start__isnull=True) | Q(date_start__lte=as_of_date))
        filters = filters & (Q(date_end__isnull=True) | Q(date_end__gte=as_of_date))

        entries = (
            await ProductVendor.filter(filters)
            .prefetch_related("vendor", "vendor_uom")
            .order_by("sequence ASC", "min_qty DESC", "price ASC")
            .all()
        )

        if not entries:
            return None

        # Prefer variant-specific entries
        if product_variant:
            variant_id = product_variant if isinstance(product_variant, int) else product_variant.id
            for entry in entries:
                if entry.product_variant and entry.product_variant.id == variant_id:
                    return entry

        # Fall back to product-level entries (no variant)
        for entry in entries:
            if not entry.product_variant:
                return entry

        # Return first match regardless
        return entries[0]

    async def get_vendor_price(cls, product, vendor, quantity=1.0, as_of_date=None, product_variant=None):
        """Get the price from a specific vendor for a product.

        Returns:
            (price, currency, vendor_uom) tuple, or (None, None, None) if no match
        """
        entry = await cls.get_best_vendor(
            product=product,
            quantity=quantity,
            as_of_date=as_of_date,
            vendor=vendor,
            product_variant=product_variant,
        )
        if entry:
            await entry.fetch_related("currency", "vendor_uom")
            return entry.price, entry.currency, entry.vendor_uom
        return None, None, None
