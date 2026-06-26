from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class Bom(Model):
    """
    Bill of Materials - defines what components make up a product.

    Currently supports Kit type (phantom BOM): the product itself is never
    stocked, it "explodes" into component lines at delivery creation time.

    MRP can later extend this model with additional types (Normal,
    Subcontracting) and fields (operation, routing, work center).
    """

    _verbose_name = "Bill of Materials"
    _name_field = "product"
    _track = True
    _order_by = ["sequence ASC", "id ASC"]

    product = ManyToOne(
        "Product",
        related_name="boms",
        required=True,
        description="Product",
        on_delete="CASCADE",
        hint="The product this BoM is for.",
    )

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="boms",
        on_delete="CASCADE",
        description="Product Variant",
        hint="Optional: tie this BoM to a specific variant. Leave empty to apply to all variants.",
    )

    type = Selection(
        choices=["Kit"],
        default="Kit",
        description="BoM Type",
        hint="Kit: Components are delivered instead of the product itself.",
    )

    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity",
        hint="Number of units this BoM produces.",
        precision="uom__rounding",
    )

    uom = ManyToOne(
        "UoM",
        related_name="boms",
        description="Unit of Measure",
        on_delete="RESTRICT",
        hint="Unit of measure for the BoM quantity. Defaults to the product's UoM.",
    )

    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")

    # lines OneToMany is auto-created from BomLine.bom

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("product")
    async def on_product_change(self):
        """Auto-set UoM from product when product changes. Clear variant."""
        self.product_variant = None
        if self.product:
            await self.fetch_related("product")
            await self.product.fetch_related("uom")
            if self.product.uom:
                self.uom = self.product.uom

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Auto-set product from variant when variant is selected."""
        if self.product_variant:
            await self.fetch_related("product_variant")
            await self.product_variant.fetch_related("product")
            if self.product_variant.product:
                self.product = self.product_variant.product
                await self.product.fetch_related("uom")
                if self.product.uom:
                    self.uom = self.product.uom

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity or 0) <= 0:
            raise UserError("BoM quantity must be greater than zero.")

    @Model.validate("uom", "product")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with product's UoM (same category)."""
        if not self.uom or not self.product:
            return
        await self.fetch_related("uom", "product")
        await self.product.fetch_related("uom")
        product_uom = self.product.uom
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

    @Model.validate("product_variant", "product")
    async def validate_variant_belongs_to_product(self):
        """Ensure the selected variant belongs to the selected product."""
        if self.product_variant and self.product:
            await self.fetch_related("product_variant", "product")
            await self.product_variant.fetch_related("product")
            if self.product_variant.product.id != self.product.id:
                raise UserError("The selected variant does not belong to the selected product.")

    # =========================================================================
    # METHODS
    # =========================================================================

    async def find_bom(cls, product, product_variant=None, type=None):
        """Find the best-matching BoM for a product/variant combination.

        Resolution order:
        1. If variant provided: look for variant-specific BoM
        2. Fall back to template-level BoM (product_variant is null)

        Args:
            product: Product instance or ID
            product_variant: ProductVariant instance or ID (optional)
            type: BoM type string ("Kit", "Normal", etc.)

        Returns:
            Bom instance or None
        """
        filters = {"product": product, "active": True}
        if type:
            filters["type"] = type

        # Step 1: Try variant-specific BoM
        if product_variant:
            bom = await cls.filter(**filters, product_variant=product_variant).first()
            if bom:
                return bom

        # Step 2: Fall back to template-level BoM (no variant)
        return await cls.filter(**filters, product_variant__isnull=True).first()

    async def get_flattened_components(self, visited=None):
        """Recursively flatten BOM into leaf components.

        Nested kits are expanded so the result contains only non-kit variants.
        Returns dict {variant_id: qty_per_one_unit} normalized to 1 unit of
        this BOM's product.

        Example: Kit A (qty=1) has 2x Kit B + 1x C
                 Kit B (qty=1) has 3x D + 1x E
                 Result: {D: 6, E: 2, C: 1}
        """
        if visited is None:
            visited = set()

        await self.fetch_related("product")
        product_id = self.product.id

        if product_id in visited:
            raise UserError(f"Circular BOM reference detected for '{self.product.name}'.")
        visited = visited | {product_id}

        BomLine = get_model("BomLine")
        Bom = get_model("Bom")

        bom_qty = self.quantity or 1.0
        lines = await BomLine.filter(bom=self).prefetch_related("component_variant", "component_variant__product").all()

        result = {}

        for line in lines:
            if not line.quantity or line.quantity <= 0:
                continue

            qty_per_unit = line.quantity / bom_qty
            component_product = line.component_variant.product if line.component_variant else None

            if component_product and component_product.is_kit:
                nested_bom = await Bom.find_bom(
                    product=component_product,
                    product_variant=line.component_variant,
                    type="Kit",
                )
                if nested_bom:
                    nested = await nested_bom.get_flattened_components(visited=visited)
                    for vid, nested_qty in nested.items():
                        result[vid] = result.get(vid, 0) + qty_per_unit * nested_qty
                    continue

            vid = line.component_variant.id
            result[vid] = result.get(vid, 0) + qty_per_unit

        return result

    # =========================================================================
    # HOOKS
    # =========================================================================

    async def create(cls, records):
        """After creating a Kit BOM, auto-disable product inventory tracking."""
        result = await super().create(records)

        for bom in result:
            if bom.type == "Kit":
                await bom.fetch_related("product")
                if bom.product and bom.product.track_inventory:
                    await bom.product.update(track_inventory=False)

        return result
