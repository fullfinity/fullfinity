# SPDX-License-Identifier: Apache-2.0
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
        suffix_field="uom",
    )

    uom = ManyToOne(
        "UoM",
        related_name="bom_lines",
        description="Unit of Measure",
        on_delete="RESTRICT",
        filter="Q(category=product_uom_category)",
        calculate="compute_uom",
        store=True,
        readonly=False,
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

    # =========================================================================
    # VARIANTS
    # =========================================================================
    # A product-level bill serves every variant of its product, so a line needs two ways to
    # say how it depends on which one is being made. Without them a desk sold in Bamboo and
    # Oak needed a bill per variant (every shared line copied into each, and drifting), or
    # one bill in which every desk consumed both tops.
    #
    # Both are answered in one place — `Bom.lines_for(variant)` — which every reader of a
    # bill goes through: manufacturing orders, kits, unbuild, cost and planning.

    variant_values = ManyToMany(
        "ProductAttributeValue",
        related_name="bom_lines_limited",
        through="FkBomLineValue",
        description="Used For",
        hint="Use this component only for variants with these values. Leave empty to use it "
             "for every variant. Values of one attribute are alternatives (Bamboo or Oak); "
             "values of different attributes must all match.",
        filter="Q(product_lines__product=bom_product)",
    )

    matched_attributes = ManyToMany(
        "ProductAttribute",
        related_name="bom_lines_matched",
        through="FkBomLineAttribute",
        description="Matches",
        hint="Consume the component's variant that matches the product being made on these "
             "attributes: a Bamboo desk takes the Bamboo top. The component chosen above "
             "stands for the rest of its attributes.",
        filter="Q(product_lines__product=bom_product) & Q(product_lines__product=component_product)",
    )

    # The two pickers above read as one sentence in the grid — "Walnut only", "Matches Top
    # Finish" — so a bill is read without learning either term; the pickers themselves sit in
    # the line's panel.
    variant_rule = Char(
        description="Variants",
        hint="Which variants use this line. Blank means every variant does.",
        calculate="compute_variant_rule",
        store=False,
    )

    # The two products the pickers above are scoped by.
    bom_product = ManyToOne(
        "Product",
        related_name="bom_lines_as_parent",
        description="Product",
        related_field="bom__product",
        store=False,
        on_delete="SET NULL",
    )
    component_product = ManyToOne(
        "Product",
        related_name="bom_lines_as_component",
        description="Component Product",
        related_field="component_variant__product",
        store=False,
        on_delete="SET NULL",
    )

    @Model.calculate("component_variant")
    async def compute_uom(self):
        """The component's own unit, on every path — the form, an import, the API, another
        module. Left blank, the line's quantity has no unit anywhere it is shown and every
        consumer has to guess one. The caller's unit stands once given (an editable
        compute); a change of component derives it again, and a line with no component
        measures nothing."""
        await self.fetch_related(
            "component_variant", "component_variant__product", "component_variant__product__uom"
        )
        for line in self:
            variant = line.component_variant
            product = variant.product if variant else None
            line.uom = product.uom if product else None

    @Model.calculate("variant_values", "matched_attributes")
    async def compute_variant_rule(self):
        """The line's two variant settings said in words. Values of one attribute are
        alternatives ("Oak or Walnut"), values of different attributes must all match
        ("Oak, Large"); a line naming neither is blank — every variant uses it."""
        await self.fetch_related("variant_values", "matched_attributes")
        for line in self:
            groups = {}
            for value in line.variant_values or []:
                groups.setdefault(value.attribute_id, []).append(value.name)
            parts = []
            if groups:
                alternatives = []
                for names in groups.values():
                    phrase = names[0]
                    for name in names[1:]:
                        phrase = t("{left} or {right}", left=phrase, right=name)
                    alternatives.append(phrase)
                parts.append(t("{values} only", values=", ".join(alternatives)))
            attributes = [attribute.name for attribute in line.matched_attributes or []]
            if attributes:
                parts.append(t("Matches {attributes}", attributes=", ".join(attributes)))
            line.variant_rule = t("{used_for} · {matches}", used_for=parts[0], matches=parts[1]) \
                if len(parts) == 2 else (parts[0] if parts else "")

    def required_qty(self, ratio):
        """How much of this line making ``ratio`` times the bill's quantity requires, in the
        line's own unit — the one answer every order built from the bill reads.

        Rounded UP to what that unit can hold. One desk from a bill written per dozen needs
        1/12 of a desk top; a top counted in whole Units cannot be split, so the order needs
        one. Scaled exactly, the order asked for 0.08 Units, which the screen showed as 0 and
        nobody could pick — the build went ahead short of a part, and nothing said so.
        """
        qty = self.quantity * ratio
        if qty <= 0 or not self.uom:
            return qty
        return self.uom.round_qty(qty, method="UP")

    def is_byproduct_output(self):
        """Whether this line is something the bill PRODUCES rather than consumes. Nothing in
        a plain bill is; manufacturing adds by-products."""
        return False

    def is_conditional(self):
        """Whether this line's answer depends on the variant being made."""
        return bool(self.variant_values or self.matched_attributes)

    def applies_to(self, chosen):
        """Whether this line is used for a variant whose values are ``chosen``
        (``{attribute_id: value_id}``). Values of one attribute are alternatives; every
        attribute the line names must match. A line naming none applies to every variant."""
        wanted = {}
        for value in self.variant_values or []:
            wanted.setdefault(value.attribute_id, set()).add(value.id)
        return all(chosen.get(attribute_id) in ids for attribute_id, ids in wanted.items())

    async def component_for(self, chosen, variant):
        """The component variant this line consumes when ``variant`` (whose values are
        ``chosen``) is made.

        With no matched attributes that is the component as written. Otherwise the written
        component's values are kept for every other attribute and the matched ones are taken
        from the variant being made, and the component's variant for that combination is
        looked up — or, for a combination never generated (a Dynamic attribute), made, the
        same way choosing it on an order would make it.
        """
        component = self.component_variant
        if not self.matched_attributes:
            return component
        await component.fetch_related("product", "attribute_values")
        product = component.product
        values = {v.attribute_id: v.id for v in component.attribute_values or []}
        wanted = dict(values)
        for attribute in self.matched_attributes:
            value_id = chosen.get(attribute.id)
            if value_id is None:
                await variant.fetch_related("product")
                raise UserError(
                    t(
                        "'{variant}' has no {attribute}, so the line for '{component}' cannot "
                        "pick the matching variant of it.",
                        variant=variant.display_name,
                        attribute=attribute.name,
                        component=product.name,
                    )
                )
            wanted[attribute.id] = value_id
        if wanted == values:
            return component

        offered = await _variant_values_offered(product.id)
        missing = [
            value_id for attribute_id, value_id in wanted.items()
            if value_id not in offered.get(attribute_id, ())
        ]
        if missing:
            ProductAttributeValue = get_model("ProductAttributeValue")
            names = [v.name for v in await ProductAttributeValue.filter(id__in=missing).all()]
            raise UserError(
                t(
                    "'{component}' is not made in {values}, which '{variant}' needs.",
                    component=product.name,
                    values=summarize_list(names),
                    variant=variant.display_name,
                )
            )

        match, _variant_values, _line_values = await product.find_variant(list(wanted.values()))
        if match is None:
            # A Dynamic combination nobody has ordered yet. Making it is what choosing it
            # anywhere else would do; the bill saying it is needed is the same request, and
            # the person reading or running this bill need not hold product rights for it.
            with elevate():
                match, _variant_values, _line_values = await product.get_or_create_variant(
                    list(wanted.values())
                )
        elif not match.active:
            raise UserError(
                t(
                    "'{component}' is archived, and '{variant}' needs it. Restore it, or "
                    "change the line in the bill of materials.",
                    component=match.display_name,
                    variant=variant.display_name,
                )
            )
        return match

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("variant_values", "bom")
    async def validate_variant_values(self):
        """A line can only be limited to values its product is made in."""
        await self.fetch_related("variant_values", "variant_values__attribute", "bom", "bom__product")
        if not self.variant_values or not self.bom:
            return
        offered = await _variant_values_offered(self.bom.product_id)
        stray = [v for v in self.variant_values if v.id not in offered.get(v.attribute_id, ())]
        if stray:
            raise ValidationError(
                t(
                    "'{product}' has no variants in {values}, so a component cannot be "
                    "limited to them.",
                    product=self.bom.product.name,
                    values=summarize_list(
                        [f"{v.attribute.name}: {v.name}" if v.attribute else v.name for v in stray]
                    ),
                )
            )

    @Model.validate("matched_attributes", "component_variant", "bom")
    async def validate_matched_attributes(self):
        """Matching needs the attribute on both sides: the product being made has to vary
        by it, and the component has to come in it."""
        await self.fetch_related(
            "matched_attributes", "bom", "bom__product", "component_variant", "component_variant__product"
        )
        if not self.matched_attributes or not self.bom or not self.component_variant:
            return
        made = await _variant_values_offered(self.bom.product_id)
        consumed = await _variant_values_offered(self.component_variant.product_id)
        for attribute in self.matched_attributes:
            if attribute.id not in made:
                raise ValidationError(
                    t(
                        "'{product}' has no variants by {attribute}, so there is nothing to "
                        "match the component on.",
                        product=self.bom.product.name,
                        attribute=attribute.name,
                    )
                )
            if attribute.id not in consumed:
                raise ValidationError(
                    t(
                        "'{component}' has no variants by {attribute}, so it cannot follow "
                        "the product being made on it.",
                        component=self.component_variant.product.name,
                        attribute=attribute.name,
                    )
                )

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) <= 0:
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
                t(
                    "UoM '{uom}' ({uom_cat}) is not compatible with "
                    "component UoM '{product_uom}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom=product_uom.name,
                    product_cat=product_cat,
                )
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


class FkBomLineValue(Model):
    _verbose_name = "BoM Line Variant Value"
    _unique_together = [("line", "value")]

    line = ManyToOne("BomLine", related_name="variant_value_links", on_delete="CASCADE")
    # RESTRICT: removing a value a bill is limited to would quietly widen that line to
    # every variant.
    value = ManyToOne("ProductAttributeValue", related_name="bom_line_links", on_delete="RESTRICT")


class FkBomLineAttribute(Model):
    _verbose_name = "BoM Line Matched Attribute"
    _unique_together = [("line", "attribute")]

    line = ManyToOne("BomLine", related_name="matched_attribute_links", on_delete="CASCADE")
    # RESTRICT for the same reason: dropping the link would turn a matched line into one
    # consuming the written component for every variant.
    attribute = ManyToOne("ProductAttribute", related_name="bom_line_links", on_delete="RESTRICT")


async def _variant_values_offered(product_id):
    """``{attribute_id: {value_id, …}}`` — the values a product's VARIANTS are made in.

    Only attributes that create variants count: a Never attribute's value rides on the order
    line, so no variant carries it and nothing could match it.
    """
    Line = get_model("ProductTemplateAttributeLine")
    lines = await Line.filter(
        product=product_id, create_variant__in=["Always", "Dynamic"]
    ).prefetch_related("value_ids").all()
    offered = {}
    for line in lines:
        offered.setdefault(line.attribute_id, set()).update(v.id for v in line.value_ids or [])
    return offered
