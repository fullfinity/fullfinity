import uuid
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class ProductTag(Model):
    _verbose_name = "Product Tag"
    name = Char(max_length=50, required=True)
    color = Integer(default=0, description="Tag Color")
    active = Boolean(default=True, description="Active")


class Product(Model):
    _verbose_name = "Product Template"
    _track = True

    name = Char(max_length=255, description="Product Name", required=True)
    active = Boolean(default=True, description="Active")
    image = File(description="Image", public=True)
    default_code = Char(max_length=100, description="SKU", required=True)
    barcode = Char(max_length=100, description="Barcode")
    category = ManyToOne(
        "ProductCategory",
        related_name="products",
        description="Product Category",
        on_delete="RESTRICT",
        required=True,
    )
    uom = ManyToOne(
        "UoM",
        related_name="products",
        description="Unit of Measure",
        on_delete="SET NULL",
        default=lambda self: self.get_default_uom(),
    )
    track_inventory = Boolean(
        default=True,
        description="Track Inventory",
        hint="Enable to track stock levels for this product",
    )
    allow_negative_stock = Boolean(
        default=False,
        description="Allow Negative Stock",
        hint="Allow stock to go below zero",
    )
    sale_allowed = Boolean(description="Sale Enabled")
    purchase_allowed = Boolean(description="Purchase Enabled")
    is_gift_card = Boolean(default=False, description="Is Gift Card")
    description = Text(description="Description")
    cost_price = Monetary(default=0.0, description="Cost Price", currency_field="currency", company_scoped=True)
    sale_price = Monetary(default=0.0, description="Sale Price", currency_field="currency", company_scoped=True)
    currency = ManyToOne(
        "Currency",
        related_name="products",
        description="Currency",
        on_delete="SET NULL",
        default=lambda self: self.get_company_currency(),
        company_scoped=True,
    )
    company = ManyToOne(
        "Company",
        related_name="products",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    tags = ManyToMany(
        "ProductTag",
        related_name="products",
        through="FkProductProductTag",
        description="Tags",
    )

    # Variant configuration
    has_variants = Boolean(
        default=False,
        description="Has Variants",
        hint="Enable to create product variants with different attributes (size, color, etc.)",
    )

    # Computed variant count
    variant_count = Integer(
        default=0,
        description="Variants",
        calculate="compute_variant_count",
        store=False,
    )

    # Attribute lines (which attributes apply to this product)
    attribute_lines = OneToMany(
        related_model="ProductTemplateAttributeLine",
        related_name="product",
        description="Attributes",
    )

    # Variants of this product
    variants = OneToMany(
        related_model="ProductVariant",
        related_name="product",
        description="Variants",
    )

    async def get_display_name(self) -> str:
        self.display_name = f"[{self.default_code}] {self.name}"

    async def get_company_currency(self):
        user_obj = (
            await get_model("User")
            .filter(id=env_ctx.get().user_id)
            .prefetch_related("default_company", "default_company__currency")
            .first()
        )
        if user_obj:
            return user_obj.default_company.currency

    async def get_default_uom(self):
        """Get default UoM - prefer 'Unit' by identifier, fallback to first available."""
        UoM = get_model("UoM")
        # Try to find by identifier first
        uom = await UoM.filter(identifier="uom_unit").first()
        if uom:
            return uom
        # Fallback to first available UoM
        return await UoM.filter().first()

    @Model.ui_effect("track_inventory")
    async def on_track_inventory_change(self):
        """Clear allow_negative_stock when track_inventory is disabled."""
        if not self.track_inventory:
            self.allow_negative_stock = False

    async def compute_variant_count(self):
        """Count the number of active variants for this product."""
        ProductVariant = get_model("ProductVariant")
        count = await ProductVariant.filter(product=self, active=True).count()
        self.variant_count = count

    async def create(cls, records):
        """
        Override create to automatically create a default variant.
        Every product has at least one variant (even without attributes).
        This ensures consistent handling across sales, purchases, and inventory.
        """
        for rec in records:
            if not rec.get("default_code"):
                rec["default_code"] = f"PROD-{uuid.uuid4().hex[:8].upper()}"
            # Map legacy product_type to track_inventory
            product_type = rec.pop("product_type", None)
            if product_type and "track_inventory" not in rec:
                rec["track_inventory"] = product_type == "Storable"
            if not rec.get("category"):
                cat = await get_model("ProductCategory").filter().first()
                if cat:
                    rec["category"] = cat.id

        result = await super().create(records)

        for instance in result:
            # Skip default variant creation if explicitly disabled via context
            if getattr(instance, "_ctx", {}).get("skip_default_variant"):
                continue

            # Create default variant (no attribute values)
            # Copy image from template so the variant inherits it
            ProductVariant = get_model("ProductVariant")
            variant_data = {"product": instance, "default_code": instance.default_code}
            if instance.image:
                variant_data["image"] = instance.image
            await ProductVariant.create(**variant_data)

        return result

    async def update(cls, records, **vals):
        """
        Override update to cascade archive/unarchive to variants.
        When product template is archived, all variants are archived too.
        """
        result = await super().update(records, **vals)

        # Handle archive cascade
        if "active" in vals:
            for record in records:
                ProductVariant = get_model("ProductVariant")

                if vals["active"] is False:
                    # Archive all active variants when product is archived
                    variants = await ProductVariant.filter(product=record).all()
                    for variant in variants:
                        if variant.active:
                            await variant.update(active=False)
                else:
                    # Unarchive: reactivate the default variant (or valid attribute variants).
                    # Must use include_archived() since all variants were archived.
                    variants = await ProductVariant.filter(product=record).include_archived().all()
                    if record.has_variants:
                        # Sync variants will reactivate the correct ones
                        await record._sync_variants()
                    else:
                        # Reactivate only the default variant (no attributes)
                        for variant in variants:
                            await variant.fetch_related("attribute_values")
                            if not variant.attribute_values:
                                await variant.update(active=True)
                                break

        return result

    async def _sync_variants(self):
        """
        Synchronize variants with current attribute configuration.
        Called automatically when attribute lines or values change.

        - Creates missing variants for new value combinations
        - Archives variants whose value combinations are no longer valid
        - Reactivates archived variants if their combinations become valid again
        - Handles the default variant (no attributes): archived when attributes exist,
          reactivated when no attributes
        """
        if not self.has_variants:
            return

        await self.fetch_related("attribute_lines")

        ProductVariant = get_model("ProductVariant")
        from itertools import product as cartesian_product

        # Get all existing variants (including archived) so we can reactivate them.
        all_variants = (
            await ProductVariant.filter(product=self).include_archived().prefetch_related("attribute_values").all()
        )

        existing_combos = {}  # combo_set -> variant
        default_variant = None  # The variant with no attribute values

        for v in all_variants:
            combo = frozenset(av.id for av in v.attribute_values)
            if not combo:  # Empty set = default variant
                default_variant = v
            existing_combos[combo] = v

        # Get all attribute values per attribute line (only for auto-create attributes)
        value_sets = []
        if self.attribute_lines:
            for line in self.attribute_lines:
                await line.fetch_related("attribute", "value_ids")

                if line.attribute.create_variant != "Always":
                    continue

                if line.value_ids:
                    value_sets.append(list(line.value_ids))

        created_count = 0
        archived_count = 0
        reactivated_count = 0

        if not value_sets:
            # No auto-create attributes - archive all attribute-based variants
            # and reactivate the default variant
            for combo, variant in existing_combos.items():
                if combo:  # Has attributes - archive it
                    if variant.active:
                        await variant.update(active=False)
                        archived_count += 1
                else:  # Default variant - reactivate if archived
                    if not variant.active:
                        await variant.update(active=True)
                        reactivated_count += 1

            # Create default variant only if the product genuinely has no variants at all.
            # If attribute-based variants exist (even archived), the product is a variant
            # product and should not get a "default" variant just because its attribute
            # lines were removed — that would be unexpected.
            if default_variant is None:
                has_attribute_variants = any(combo for combo in existing_combos)
                if not has_attribute_variants:
                    await ProductVariant.create(product=self)
                    created_count += 1

            return {
                "created": created_count,
                "archived": archived_count,
                "reactivated": reactivated_count,
            }

        # We have attribute-based variants to create
        # Archive the default variant (if exists and active)
        if default_variant and default_variant.active:
            await default_variant.update(active=False)
            archived_count += 1

        # Generate all valid combinations (cartesian product)
        valid_combinations = list(cartesian_product(*value_sets))
        valid_combo_sets = {frozenset(v.id for v in combo) for combo in valid_combinations}

        # Archive variants with invalid combinations (excluding default)
        for combo, variant in existing_combos.items():
            if not combo:  # Skip default variant, already handled
                continue
            if combo not in valid_combo_sets:
                if variant.active:
                    await variant.update(active=False)
                    archived_count += 1
            else:
                # Reactivate if was archived but combo is now valid
                if not variant.active:
                    await variant.update(active=True)
                    reactivated_count += 1

        # Create missing variants
        for combo in valid_combinations:
            combo_ids = frozenset(v.id for v in combo)

            if combo_ids not in existing_combos:
                # Create new variant
                variant = await ProductVariant.create(product=self)
                await variant.update(attribute_values=[["L", v.id] for v in combo])
                created_count += 1

        return {
            "created": created_count,
            "archived": archived_count,
            "reactivated": reactivated_count,
        }

    async def action_generate_variants(self):
        """
        Manually trigger variant synchronization.
        Creates missing variants and archives invalid ones.
        """
        if not self.has_variants:
            raise UserError("Enable 'Has Variants' before generating variants.")

        await self.fetch_related("attribute_lines")

        if not self.attribute_lines:
            raise UserError("Add attribute lines before generating variants.")

        # Check if any attribute lines are configured for automatic creation.
        # Dynamic attributes don't auto-generate variants, so if all lines are
        # Dynamic there's nothing to do and we return a warning.
        has_always_lines = False
        for line in self.attribute_lines:
            await line.fetch_related("attribute")
            if line.attribute and line.attribute.create_variant == "Always":
                has_always_lines = True
                break

        if not has_always_lines:
            return {
                "type": "notification",
                "message": "No attributes configured for automatic variant creation.",
                "notification_type": "warning",
            }

        result = await self._sync_variants()

        if not result:
            return {
                "type": "notification",
                "message": "No attributes configured for automatic variant creation.",
                "notification_type": "warning",
            }

        messages = []
        if result["created"] > 0:
            messages.append(f"Created {result['created']} new variants")
        if result["archived"] > 0:
            messages.append(f"Archived {result['archived']} obsolete variants")
        if result["reactivated"] > 0:
            messages.append(f"Reactivated {result['reactivated']} variants")

        if messages:
            return {
                "type": "notification",
                "message": ". ".join(messages) + ".",
                "notification_type": "success",
            }
        else:
            return {
                "type": "notification",
                "message": "All variants are up to date.",
                "notification_type": "info",
            }

    async def action_view_variants(self):
        """Open list of variants for this product."""
        from fullfinity.engine.core.models.action_builder import get_action

        return await get_action(
            identifier="product_variant_action",
            global_filter=f"Q(product__eq={self.id})",
            ctx={"default_product": self.id},
        )

    async def name_search(cls, term=None, limit=None, filters=None, operator="icontains"):
        if term:
            search_q = Q(name__icontains=term) | Q(default_code__icontains=term)
            filters = (filters & search_q) if filters else search_q
            return await super().name_search(limit=limit, filters=filters)
        return await super().name_search(term=term, limit=limit, filters=filters)


class FkProductProductTag(Model):
    product = ManyToOne("Product", related_name="product_tags", on_delete="CASCADE")
    product_tag = ManyToOne("ProductTag", related_name="tag_products", on_delete="CASCADE")
