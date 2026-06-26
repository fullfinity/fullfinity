from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductVariant(Model):
    """
    A specific variant of a product defined by attribute values.
    e.g., T-Shirt (Red, Large) or T-Shirt (Blue, Small)

    The base Product acts as a template. ProductVariant represents
    the actual sellable/purchasable item with specific attributes.
    """

    _verbose_name = "Product"
    _name_field = "name"
    _track = True
    _order_by = ["product ASC", "id ASC"]

    active = Boolean(default=True, description="Active")
    product = ManyToOne(
        "Product",
        related_name="variants",
        required=True,
        description="Product Template",
        on_delete="CASCADE",
        hint="The base product this variant belongs to",
    )

    # Variant-specific identifiers
    default_code = Char(
        max_length=100,
        description="SKU",
        hint="Unique code for this variant (auto-generated if empty)",
    )
    barcode = Char(
        max_length=100,
        description="Barcode",
        hint="Unique barcode for this variant",
    )

    # Attribute values that define this variant
    attribute_values = ManyToMany(
        "ProductAttributeValue",
        related_name="variants",
        through="FkVariantAttributeValue",
        description="Attribute Values",
    )

    # Variant-specific pricing (optional - falls back to product if not set)
    extra_price = Monetary(
        default=0.0,
        description="Extra Price",
        currency_field="currency",
        hint="Additional price on top of product's base price",
    )
    cost_extra = Monetary(
        default=0.0,
        description="Extra Cost",
        currency_field="currency",
        hint="Additional cost on top of product's base cost",
    )

    # Reference to currency (from product)
    currency = ManyToOne(
        "Currency",
        related_name="product_variants",
        description="Currency",
        on_delete="SET NULL",
        related_field="product__currency",
        store=False,
    )

    # Related fields from product template (writable - changes propagate back to template)
    category = ManyToOne(
        "ProductCategory",
        related_name="product_variants",
        description="Product Category",
        on_delete="RESTRICT",
        related_field="product__category",
        store=False,
        readonly=False,
    )
    uom = ManyToOne(
        "UoM",
        related_name="product_variants",
        description="Unit of Measure",
        on_delete="SET NULL",
        related_field="product__uom",
        store=False,
        readonly=False,
    )
    track_inventory = Boolean(
        description="Track Inventory",
        related_field="product__track_inventory",
        store=False,
        readonly=False,
    )
    allow_negative_stock = Boolean(
        description="Allow Negative Stock",
        related_field="product__allow_negative_stock",
        store=False,
        readonly=False,
    )
    sale_allowed = Boolean(
        description="Sale Enabled",
        related_field="product__sale_allowed",
        store=False,
        readonly=False,
    )
    purchase_allowed = Boolean(
        description="Purchase Enabled",
        related_field="product__purchase_allowed",
        store=False,
        readonly=False,
    )
    description = Text(
        description="Description",
        related_field="product__description",
        store=False,
        readonly=False,
    )
    company = ManyToOne(
        "Company",
        related_name="product_variants",
        description="Company",
        on_delete="CASCADE",
        related_field="product__company",
        store=False,
    )

    # Base prices from template (read-only - user adjusts via extra_price/cost_extra)
    sale_price = Monetary(
        description="Base Sale Price",
        currency_field="currency",
        related_field="product__sale_price",
        store=False,
    )
    cost_price = Monetary(
        description="Base Cost Price",
        currency_field="currency",
        related_field="product__cost_price",
        store=False,
    )

    # Variant-specific image (optional - falls back to product image)
    image = File(
        description="Variant Image",
        public=True,
    )

    # Weight/volume overrides
    weight = Float(
        default=0.0,
        precision=3,
        description="Weight",
        hint="Weight override for this variant",
    )
    volume = Float(
        default=0.0,
        precision=3,
        description="Volume",
        hint="Volume override for this variant",
    )

    # Name from product template
    name = Char(
        max_length=255,
        description="Name",
        related_field="product__name",
        store=True,
    )

    async def get_display_name(self) -> str:
        """Generate display name from product name + attribute values."""
        await self.fetch_related("attribute_values", "product")

        # Build name with attributes
        base_name = self.name or "New Variant"
        if self.attribute_values:
            value_names = [v.name for v in self.attribute_values]
            full_name = f"{base_name} ({', '.join(value_names)})"
        else:
            full_name = base_name

        code = self.default_code or (self.product and self.product.default_code)
        if code:
            self.display_name = f"[{code}] {full_name}"
        else:
            self.display_name = full_name

    async def get_sale_price(self):
        """Get sale price including variant extra."""
        await self.fetch_related("product")
        if self.product:
            base_price = self.product.sale_price or 0
            return base_price + (self.extra_price or 0)
        return self.extra_price or 0

    async def get_cost_price(self):
        """Get cost price including variant extra."""
        await self.fetch_related("product")
        if self.product:
            base_cost = self.product.cost_price or 0
            return base_cost + (self.cost_extra or 0)
        return self.cost_extra or 0

    async def name_search(cls, term=None, limit=5, filters=None, operator="icontains"):
        """
        Search variants by code, barcode, or name.

        Handles formats like:
        - "[IP004-V2] iPhone 14 Pro" -> extracts code "IP004-V2"
        - "IP004-V2" -> searches by code
        - "iPhone 14 Pro" -> searches by variant_name

        Args:
            operator: 'eq' for exact match (imports), 'icontains' for fuzzy (dropdowns)
        """
        import re

        if not term:
            return await super().name_search(term=term, limit=limit, filters=filters, operator=operator)

        # Check if term has [CODE] format - extract the code
        bracket_match = re.match(r"\[([^\]]+)\]", term.strip())
        if bracket_match:
            code = bracket_match.group(1)
            search_q = Q(default_code=code) | Q(default_code=code) | Q(barcode=code)
        else:
            if operator == "eq":
                search_q = Q(default_code=term) | Q(default_code=term) | Q(barcode=term) | Q(product__name=term)
            else:
                search_q = (
                    Q(default_code__icontains=term)
                    | Q(default_code__icontains=term)
                    | Q(barcode__icontains=term)
                    | Q(product__name__icontains=term)
                )

        # Combine with caller restrictions
        filters = (filters & search_q) if filters else search_q
        return await super().name_search(limit=limit, filters=filters)

    async def create(cls, records):
        """
        Override create to:
        1. Auto-create Product template if 'product' not provided (bidirectional)
        2. Merge with existing default variant if product already has one
        3. Auto-generate variant_code if not provided

        When 'product' is omitted, template-level fields (related_field on this model,
        or fields not defined here at all) are extracted and used to create a Product.
        This is fully dynamic — custom modules adding fields to Product automatically
        flow through without needing to maintain a hardcoded list.

        When 'product' IS provided and that product already has a single default
        variant (no attribute values), the existing variant is updated instead of
        creating a duplicate. This supports the pattern where YAML defines
        both Product and ProductVariant explicitly.
        """
        Product = get_model("Product")

        merged = []
        to_create = []

        for record in records:
            if not isinstance(record, dict):
                to_create.append(record)
                continue

            if "product" not in record:
                # No product template — auto-create one.
                # Forward fields that belong to the Product template:
                #   - Fields not defined on ProductVariant at all (e.g. default_code)
                #   - Fields defined as related_field on ProductVariant (e.g. name, category)
                # Fields that exist on both Product and ProductVariant as independent
                # stored fields — they should be copied to the template as well
                shared_fields = {"image"}
                template_data = {}
                for key in list(record.keys()):
                    if key in ("identifier", "apply_once"):
                        continue
                    field_obj = cls._fields.get(key)
                    if field_obj is None or field_obj.related_field:
                        template_data[key] = record.pop(key)
                    elif key in shared_fields:
                        template_data[key] = record[key]  # copy, don't pop — keep on variant too

                product = await Product.create(ctx={"skip_default_variant": True}, **template_data)
                record["product"] = product[0]
                to_create.append(record)
            else:
                # Product specified — check for existing default variant to merge
                product_val = record["product"]
                product_id = product_val.id if hasattr(product_val, "id") else product_val
                existing = await cls.filter(product=product_id).first()
                if existing:
                    await existing.fetch_related("attribute_values")
                    if not existing.attribute_values:
                        # Merge into existing default variant
                        update_vals = {k: v for k, v in record.items() if k != "product"}
                        if update_vals:
                            await existing.update(**update_vals)
                        merged.append(existing)
                        continue
                to_create.append(record)

        result = await super().create(to_create) if to_create else RecordList()

        for instance in result:
            if not instance.default_code:
                await instance.fetch_related("product", "attribute_values")

                if instance.product:
                    # Generate code: PRODUCT_CODE-VALUE1-VALUE2
                    base_code = instance.product.default_code or str(instance.product.id)

                    if instance.attribute_values:
                        value_codes = [v.name[:3].upper() for v in instance.attribute_values]
                        variant_code = f"{base_code}-{'-'.join(value_codes)}"
                    else:
                        variant_code = f"{base_code}-V{instance.id}"

                    await instance.update(default_code=variant_code)

        # Combine merged and newly created instances
        if merged:
            return RecordList(list(merged) + list(result))
        return result

    async def delete(cls, records):
        """Cascade to the template when its last variant is removed.

        A product template with no variants is a meaningless orphan, so once the last
        variant of a product is deleted the template is deleted with it — keeping the
        "every product has at least one variant" invariant true on deletion as well as
        at creation. (Deleting the product itself already CASCADEs to its variants.)
        Archived variants do not count — a template left with only archived variants is
        removed too (the cascade takes those archived variants with it).
        """
        Product = get_model("Product")

        # Capture the affected templates before their variants are gone.
        product_ids = set()
        for record in records:
            await record.fetch_related("product")
            if record.product:
                product_ids.add(record.product.id)

        result = await super().delete(records)

        # Drop any template left with no ACTIVE variants.
        for product_id in product_ids:
            still_has_variant = await cls.filter(product=product_id).first()
            if not still_has_variant:
                product = await Product.filter(id=product_id).first()
                if product:
                    await product.delete()

        return result


class FkVariantAttributeValue(Model):
    """Junction table for ProductVariant <-> ProductAttributeValue"""

    variant = ManyToOne(
        "ProductVariant",
        related_name="variant_attribute_links",
        on_delete="CASCADE",
    )
    attribute_value = ManyToOne(
        "ProductAttributeValue",
        related_name="variant_links",
        on_delete="CASCADE",
    )
