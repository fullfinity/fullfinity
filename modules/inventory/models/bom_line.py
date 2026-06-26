from fullfinity.engine.base import *


class BomLine(Model):
    """
    BoM component line - defines what products make up a BoM.

    Each line specifies a component product variant and the quantity needed
    per BoM quantity of the parent product.
    """

    _verbose_name = "BoM Line"
    _name_field = "component_variant"
    _order_by = ["sequence ASC", "id ASC"]

    bom = ManyToOne(
        "Bom",
        related_name="lines",
        required=True,
        description="Bill of Materials",
        on_delete="CASCADE",
    )

    component_variant = ManyToOne(
        "ProductVariant",
        related_name="used_in_boms",
        required=True,
        description="Component",
        on_delete="RESTRICT",
        hint="The product variant included in this BoM.",
    )

    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity",
        hint="Quantity of this component per BoM quantity.",
        precision="uom__rounding",
    )

    uom = ManyToOne(
        "UoM",
        related_name="bom_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="bom_lines_product_uom_cat",
        description="Product UoM Category",
        related_field="component_variant__product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    sequence = Integer(default=10, description="Sequence")

    company = ManyToOne(
        "Company",
        related_name="bom_lines",
        description="Company",
        on_delete="CASCADE",
    )

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("component_variant")
    async def on_component_variant_change(self):
        """Auto-set UoM from component product when variant changes."""
        if self.component_variant:
            await self.fetch_related("component_variant")
            await self.component_variant.fetch_related("product")
            product = self.component_variant.product
            if product:
                await product.fetch_related("uom")
                if product.uom:
                    self.uom = product.uom

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity or 0) <= 0:
            raise UserError("Component quantity must be greater than zero.")

    @Model.validate("uom", "component_variant")
    async def validate_uom_category(self):
        """Ensure selected UoM is compatible with component's UoM (same category)."""
        if not self.uom or not self.component_variant:
            return
        await self.fetch_related("uom", "component_variant")
        await self.component_variant.fetch_related("product")
        product = self.component_variant.product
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
                f"component UoM '{product_uom.name}' ({product_cat}). "
                "Please select a UoM from the same category."
            )

    @Model.validate("component_variant", "bom")
    async def validate_no_self_reference(self):
        """BoM cannot contain the same product as a component."""
        if self.component_variant and self.bom:
            await self.fetch_related("component_variant", "bom")
            await self.component_variant.fetch_related("product")
            await self.bom.fetch_related("product")
            if self.component_variant.product.id == self.bom.product.id:
                raise UserError("A BoM cannot contain its own product as a component.")

    @Model.validate("component_variant", "bom")
    async def validate_no_circular_reference(self):
        """Ensure adding this component doesn't create a circular BOM chain.

        Walks all BOM types (Kit and Normal) to detect cycles. This prevents
        infinite loops in both kit delivery explosion and multi-level MRP explosion.
        """
        if not self.component_variant or not self.bom:
            return
        await self.fetch_related("component_variant", "bom")
        await self.component_variant.fetch_related("product")
        await self.bom.fetch_related("product")

        component_product = self.component_variant.product
        if not component_product:
            return

        # Walk down the BOM chain (Kit + Normal) looking for cycles
        Bom = self.bom.__class__
        root_product_id = self.bom.product.id
        visited = {root_product_id}
        to_check = [component_product.id]

        while to_check:
            pid = to_check.pop()
            if pid in visited:
                raise UserError("Circular BOM reference detected. This component would create an infinite loop.")
            visited.add(pid)
            # Check all active BOM types for this product
            nested_boms = await Bom.filter(product=pid, active=True).all()
            for nested_bom in nested_boms:
                nested_lines = await self._iter_cycle_check_lines(nested_bom)
                for nl in nested_lines:
                    np = nl.component_variant.product if nl.component_variant else None
                    if np:
                        to_check.append(np.id)

    async def _iter_cycle_check_lines(self, bom):
        """Return the BomLines of `bom` that should be followed when checking
        for circular references. Base implementation returns all lines; the
        mrp module overrides this to exclude byproducts (outputs, not inputs)."""
        BomLine = self.__class__
        return await BomLine.filter(bom=bom).prefetch_related("component_variant", "component_variant__product").all()
