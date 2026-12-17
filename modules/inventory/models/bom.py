# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.utils import is_zero, round_float


class Bom(Model):
    """Bill of Materials — what a product is made of.

    Just the component list, deliberately. What to DO with it is answered by whoever owns
    the question: the product declares whether it is a kit (a bundle that explodes into
    these components whenever it moves) or a thing built from them, and mrp adds the
    manufacturing detail — routing, component picking, and the vendor when the work is
    subcontracted.
    """

    _verbose_name = "Bill of Materials"
    _name_field = "product"
    _track = True
    _order_by = ["sequence ASC", "id ASC"]
    _collaborate = True

    product = ManyToOne(
        "Product",
        related_name="boms",
        required=True,
        description="Product",
        on_delete="CASCADE",
        hint="The product this BoM is for.",
        # Mirrors `check_product_can_have_bom` below: a bill needs somewhere to land, which
        # a kit (explodes into components) or a stock-tracked product (receives what it
        # builds) both give it. Scoping to kits ALONE was wrong — a bill on a manufactured
        # product lists what is consumed to build it, and that is the whole manufacturing
        # case. The constraint still does the enforcing; this only keeps the picker from
        # offering a product the save would refuse.
        filter="Q(is_kit=True) | Q(track_inventory=True)",
        # The variant's own product when a variant is named (`compute_product`).
        calculate="compute_product",
        store=True,
        readonly=False,
    )

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="boms",
        on_delete="CASCADE",
        description="Product Variant",
        hint="Optional: tie this BoM to a specific variant. Leave empty to apply to all variants.",
        filter="Q(product=product)",
    )

    # NO `type` field — deliberately. A bill says what a product is made of; what to DO
    # with that list is answered elsewhere, by whoever owns the question:
    #
    #   * explode-or-build → `Product.is_kit`. The product declares whether it is a bundle
    #     that explodes whenever it moves. A bill on a kit lists what it explodes into; a
    #     bill on anything else lists what is consumed to build it. One declaration per
    #     product, so a bill's kind can never contradict it and nothing has to police the
    #     pair.
    #   * who performs the work → the subcontractor named on the bill (contributed by mrp)
    #     and, for the actual run, on the manufacturing order itself.
    #
    # It used to be a `type` Selection carrying both questions at once, which cost us twice.
    # "Kit" as a choice meant two records could claim to answer "is this a kit" and disagree.
    # "Subcontract" as a choice pinned one vendor to a recipe, so two vendors needed two
    # bills that `find_bom` could only tell apart by `sequence` — and every resolver had to
    # remember to ask for the UNION of the production types, which is what made a
    # subcontracted product report "has no Bill of Materials" and left its MO form, reorder
    # rule and on-demand procurement with nothing to build from.

    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity",
        hint="Number of units this BoM produces.",
        precision="uom__rounding",
        suffix_field="uom",
    )

    uom = ManyToOne(
        "UoM",
        related_name="boms",
        description="Unit of Measure",
        on_delete="RESTRICT",
        hint="Unit of measure for the BoM quantity. Defaults to the product's UoM.",
        filter="Q(category=product_uom_category)",
        calculate="compute_uom",
        store=True,
        readonly=False,
    )
    # The UoM picker beside it only offers units the product is actually
    # measured in, and a Q can only reach two relations deep from the record —
    # so the category is surfaced here for it to compare against.
    product_uom_category = ManyToOne(
        "UoMCategory",
        related_name="boms_product_uom_cat",
        description="Product UoM Category",
        related_field="product__uom__category",
        store=False,
        on_delete="SET NULL",
    )

    # Declared explicitly (rather than left to the reverse relation auto-created from
    # BomLine.bom) purely to opt into cloning: components ARE the bill of materials, so a
    # duplicated BoM without them would be empty.
    lines = OneToMany(
        "BomLine",
        related_name="bom",
        description="Components",
        clone=True,
    )

    # A product may have several BoMs at once — a kit and a manufacturing bill, one per
    # variant, a rework route — and with the display name coming from `product` alone they
    # are indistinguishable in every list, picker and message line. This is the label that
    # tells them apart. Optional: a product with a single BoM needs no name for it.
    reference = Char(
        max_length=64,
        description="Reference",
        hint="Short label distinguishing this BoM from others for the same product, e.g. "
             "'Retail Kit' or 'EU Assembly'. Shown wherever the BoM is named.",
    )

    # What kind of bill this is, read from the product that declares it. Once "Kit" stops
    # being a `type` choice, nothing on the bill itself says whether it explodes or builds
    # — and a list of bills where the two look identical is unreadable. Read-only: the
    # product owns the declaration, this only surfaces it.
    is_kit = Boolean(
        default=False,
        description="Kit",
        hint="This bill belongs to a kit: it lists what the bundle explodes into, rather "
        "than what is consumed to build it.",
        related_field="product__is_kit",
        store=False,
        readonly=True,
    )

    # `clone=False` for the same reason the revision fields are: applying an ECO archives
    # the revision it supersedes, so duplicating one would otherwise hand back a BoM that
    # is archived on arrival — created, but invisible in every list until the user thinks
    # to unarchive it. A duplicate is a new bill, and a new bill is in play.
    active = Boolean(default=True, clone=False, description="Active")
    sequence = Integer(default=10, description="Sequence")

    async def get_display_name(self):
        """Product name, qualified by this BoM's own reference when it has one.

        The base implementation resolves `_name_field = "product"` to the product's
        display name, which is right but not sufficient once a product has more than one
        BoM. Qualify rather than replace: the product is still what the reader is looking
        for, the reference only says *which* bill.

        Called as `Model.get_display_name(self)` rather than via `super()` on purpose —
        this method is invoked with a RecordList, not a model instance, so zero-arg
        `super()` raises ("obj must be an instance or subtype of type"). Delegating keeps
        the base's batched name resolution; reimplementing it here would turn one query
        into a fetch per row on every list that renders a BoM."""
        result = await Model.get_display_name(self)
        for record in self:
            if record.reference:
                base = record.display_name or ""
                record.display_name = f"{base} — {record.reference}" if base else record.reference
                result = record.display_name
        return result

    # lines OneToMany is auto-created from BomLine.bom

    # =========================================================================
    # DERIVED FROM THE PRODUCT
    # =========================================================================
    # A bill names its product (or one variant of it) and counts in that product's unit.
    # That holds on every path — the form, an import, the API, another module — where it
    # used to live in the form's effects with a copy of the unit alone in `create`. Each
    # value is the caller's once given (editable computes).

    @Model.calculate("product_variant")
    async def compute_product(self):
        """A variant answers which product; without one the bill keeps the product it
        names (a product-level bill is the normal shape)."""
        await self.fetch_related("product_variant", "product_variant__product")
        for bom in self:
            variant = bom.product_variant
            bom.product = variant.product if variant and variant.product else bom.product

    @Model.calculate("product")
    async def compute_uom(self):
        await self.fetch_related("product", "product__uom")
        for bom in self:
            bom.uom = bom.product.uom if bom.product else None

    @Model.ui_effect("product")
    async def on_product_change(self):
        """A variant of another product no longer applies once the product changes."""
        await self.fetch_related("product_variant")
        variant = self.product_variant
        if variant and (not self.product or variant.product_id != self.product.id):
            self.product_variant = None

    # =========================================================================
    # A NEW UNIT KEEPS THE RECIPE
    # =========================================================================

    async def update(cls, records, **vals):
        """Changing a saved bill's unit keeps what the bill means.

        A bill reads "this quantity, in this unit, takes these components", so the unit is
        part of every line's meaning: a bill for 1 desk taking 1 top, switched to Dozens,
        used to say 1 dozen desks take 1 top — every order then built from a twelfth of the
        parts, and nothing on screen said so. Here the unit change carries the recipe across:

        * the old quantity is restated in the new unit when that is a whole number (1 Dozen
          → 12 Units), and the components stand as they are;
        * otherwise the quantity stays and the components are rescaled (1 Unit → 1 Dozen
          takes 12 tops).

        A component edited in the same save is left as typed — it was written against the
        new unit. Changing the quantity or the product in the same save says what the bill
        now is, so the components follow the quantity given and nothing else is guessed.
        """
        if "uom" not in vals or "product" in vals:
            return await super().update(records, **vals)

        UoM = get_model("UoM")
        new_uom = vals["uom"]
        if new_uom is not None and not isinstance(new_uom, Model):
            new_uom = await UoM.filter(id=new_uom).first()
        edited = _edited_line_ids(vals.get("lines"))

        plans = []
        for bom in records:
            if not bom.id or not new_uom:
                continue
            await bom.fetch_related("uom")
            old_uom = bom.uom
            if not old_uom or old_uom.id == new_uom.id or old_uom.category_id != new_uom.category_id:
                continue
            # One new unit, in old units (a Dozen is 12 Units).
            per_new = await new_uom.convert(1.0, old_uom, round_result=False)
            old_qty = bom.quantity
            if "quantity" in vals:
                new_qty = vals["quantity"]
                restate = None
            else:
                restated = old_qty / per_new
                whole = round_float(restated, digits=0)
                restate = whole if whole >= 1 and is_zero(restated - whole, digits=6) else None
                new_qty = restate or old_qty
            # How far each component must move for the bill to mean what it did.
            line_factor = new_qty * per_new / old_qty
            plans.append((bom, per_new, line_factor, restate))

        result = await super().update(records, **vals)

        BomLine = get_model("BomLine")
        for bom, per_new, line_factor, restate in plans:
            if restate is not None:
                # No `uom` in these vals, so this does not come back through the rescale.
                await bom.update(quantity=restate)
            if not is_zero(line_factor - 1.0, digits=9):
                lines = await BomLine.filter(bom=bom.id).all()
                for line in lines:
                    if line.id in edited:
                        continue
                    await line.update(quantity=line.quantity * line_factor)
            await bom._rescale_for_unit(per_new)
        return result

    async def _rescale_for_unit(self, per_new):
        """Restate what this bill counts PER UNIT for a new unit worth ``per_new`` of the
        old one. Nothing in the base bill is per unit; manufacturing extends this for its
        operations' time per unit."""
        return None

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity) <= 0:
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
                t(
                    "UoM '{uom}' ({uom_cat}) is not compatible with "
                    "product UoM '{product_uom}' ({product_cat}). "
                    "Please select a UoM from the same category.",
                    uom=self.uom.name,
                    uom_cat=uom_cat,
                    product_uom=product_uom.name,
                    product_cat=product_cat,
                )
            )

    @Model.validate("product_variant", "product")
    async def validate_variant_belongs_to_product(self):
        """Ensure the selected variant belongs to the selected product."""
        if self.product_variant and self.product:
            await self.fetch_related("product_variant", "product")
            await self.product_variant.fetch_related("product")
            if self.product_variant.product.id != self.product.id:
                raise UserError("The selected variant does not belong to the selected product.")

    @Model.validate("product")
    async def validate_bill_has_somewhere_to_land(self):
        """A bill on a non-kit product means the product is BUILT, so it must hold stock.

        With no `type` on the bill, what a bill means follows from its product: on a declared
        kit it lists what the bundle explodes into; on anything else it lists what is
        consumed to build the thing. There is nothing left to validate about the two agreeing
        — one declaration per product makes them agree by construction. What does still need
        checking is the build case having somewhere to put its output: producing receives
        finished units into a location, and an untracked product has nowhere to receive them,
        so the order runs to Done and creates nothing.

        This used to be papered over by a hook that switched `track_inventory` on behind the
        operator's back — the kind of silent rewrite that made a product's own settings
        untrustworthy. Refusing loudly puts the decision back with the person who owns it.

        A kit is exempt: it is never stocked, which the paired `Product` validation enforces
        from the other side.
        """
        if not self.product_id:
            return
        await self.fetch_related("product")
        product = self.product
        if not product or product.is_kit or product.track_inventory:
            return
        raise ValidationError(
            t(
                "'{product}' is neither a kit nor stock-tracked, so a bill has nowhere to "
                "land. Mark it a kit, or enable Track Inventory.",
                product=product.name,
            )
        )

    # =========================================================================
    # METHODS
    # =========================================================================

    async def find_bom(cls, product, product_variant=None):
        """Find the best-matching BoM for a product/variant combination.

        Resolution order:
        1. If variant provided: look for variant-specific BoM
        2. Fall back to template-level BoM (product_variant is null)

        There is no kind to ask for: what the bill MEANS follows from its product, so a
        caller that has a product already knows whether the answer is "what this explodes
        into" or "what this is built from". Callers used to pass `type="Kit"` (or the union
        of the production types) and a caller that forgot found nothing — which is exactly
        how a subcontracted product came to report "has no Bill of Materials".

        Args:
            product: Product instance or ID
            product_variant: ProductVariant instance or ID (optional)

        Returns:
            Bom instance or None
        """
        filters = {"product": product, "active": True}

        # Step 1: Try variant-specific BoM
        if product_variant:
            bom = await cls.filter(**filters, product_variant=product_variant).first()
            if bom:
                return bom

        # Step 2: Fall back to template-level BoM (no variant)
        return await cls.filter(**filters, product_variant__isnull=True).first()

    async def lines_for(self, variant):
        """The lines of this bill that apply when ``variant`` is made, each with the
        component it consumes for it: ``[(line, component_variant), …]`` in line order.

        THE question every reader of a bill asks — manufacturing orders, by-products, kits,
        unbuild, cost and planning all come through here — so a line limited to some
        variants, or matching its component to the variant being made, means the same thing
        to all of them. Reading ``bom.lines`` directly answers "what is written on the bill",
        which for a product-level bill is not what any one variant consumes.

        ``variant`` (record or id) is the variant being made. It is required: a caller that
        does not know it should say ``None``, which is answered for a bill tied to one
        variant, for a product that has only one, and for a bill whose lines do not depend
        on the variant — and refused otherwise, rather than guessed.
        """
        BomLine = get_model("BomLine")
        lines = await BomLine.filter(bom=self).prefetch_related(
            "component_variant",
            "component_variant__product",
            "uom",
            "variant_values",
            "matched_attributes",
        ).all()
        if not any(line.is_conditional() for line in lines):
            return [(line, line.component_variant) for line in lines if line.component_variant]

        variant = await self._variant_being_made(variant)
        if variant is None:
            await self.fetch_related("product")
            raise UserError(
                t(
                    "'{bill}' uses different components for different variants of "
                    "'{product}'. Choose the variant to make.",
                    bill=self.display_name,
                    product=self.product.name if self.product else "",
                )
            )
        chosen = await self.variant_values_by_attribute(variant)
        out = []
        for line in lines:
            if not line.component_variant or not line.applies_to(chosen):
                continue
            out.append((line, await line.component_for(chosen, variant)))
        return out

    async def _variant_being_made(self, variant):
        """``variant`` as a record, or the one this bill can only be making."""
        ProductVariant = get_model("ProductVariant")
        if variant is not None:
            if isinstance(variant, int):
                return await ProductVariant.filter(id=variant).first()
            return variant
        if self.product_variant_id:
            return await ProductVariant.filter(id=self.product_variant_id).first()
        only = await ProductVariant.filter(product=self.product_id).limit(2).all()
        return only[0] if len(only) == 1 else None

    async def variant_values_by_attribute(self, variant):
        """``{attribute_id: value_id}`` of a variant — what a line's conditions are read
        against."""
        await variant.fetch_related("attribute_values")
        return {v.attribute_id: v.id for v in variant.attribute_values or []}

    async def varies_by_variant(self):
        """Whether what this bill consumes depends on which variant is being made: some line
        is limited to certain values or matches its component to the product's, and the bill
        is not already tied to one variant."""
        if self.product_variant_id:
            return False
        BomLine = get_model("BomLine")
        lines = await BomLine.filter(bom=self).prefetch_related("variant_values", "matched_attributes").all()
        return any(line.is_conditional() for line in lines)

    async def get_flattened_components(self, variant, visited=None):
        """Recursively flatten BOM into leaf components.

        Nested kits are expanded so the result contains only non-kit variants.
        Returns dict {variant_id: qty_per_one_unit} — each quantity in that COMPONENT's own
        unit of measure, per 1 unit (in the product's own unit) of this BOM's product.

        Example: Kit A (qty=1) has 2x Kit B + 1x C
                 Kit B (qty=1) has 3x D + 1x E
                 Result: {D: 6, E: 2, C: 1}

        Units are converted, not assumed. A bill line carries its own `uom` (defaulted to the
        component's, but only validated to be in the same CATEGORY, so "2 g" of a part
        stocked in kg is legitimate and was being read as 2 kg). Every caller feeds these
        numbers straight into a transfer plan or a stock comparison in the component's own
        unit, so the conversion belongs here — once — rather than at each of them. Rounding is
        deliberately off through the recursion: rounding 2 g into kg at each level would land
        on zero.
        """
        if visited is None:
            visited = set()

        await self.fetch_related("product", "uom")
        product_id = self.product.id

        if product_id in visited:
            raise UserError(t("Circular BOM reference detected for '{product}'.", product=self.product.name))
        visited = visited | {product_id}

        Bom = get_model("Bom")

        # "Per 1 unit of the product" means the PRODUCT's unit, so a bill written per dozen
        # normalizes here rather than leaving every caller to notice.
        bom_qty = self.quantity or 1.0
        await self.product.fetch_related("uom")
        if self.uom and self.product.uom and self.uom.id != self.product.uom.id:
            bom_qty = await self.uom.convert(bom_qty, self.product.uom, round_result=False)
        if not bom_qty:
            return {}

        result = {}

        for line, component in await self.lines_for(variant):
            if not line.quantity or line.quantity <= 0:
                continue
            if line.is_byproduct_output():
                continue

            await component.fetch_related("product")
            component_product = component.product

            line_qty = line.quantity
            if component_product:
                await component_product.fetch_related("uom")
                if line.uom and component_product.uom and line.uom.id != component_product.uom.id:
                    line_qty = await line.uom.convert(
                        line_qty, component_product.uom, round_result=False
                    )

            qty_per_unit = line_qty / bom_qty

            if component_product and component_product.is_kit:
                nested_bom = await Bom.find_bom(
                    product=component_product,
                    product_variant=component,
                )
                if nested_bom:
                    nested = await nested_bom.get_flattened_components(component, visited=visited)
                    for vid, nested_qty in nested.items():
                        result[vid] = result.get(vid, 0) + qty_per_unit * nested_qty
                    continue

            vid = component.id
            result[vid] = result.get(vid, 0) + qty_per_unit

        return result

    async def action_structure_report(self):
        """Open the read-only BoM Cost & Structure tree for this BoM."""
        return await get_action(
            identifier="bom_structure_report_action",
            ctx={"bom_id": self.id, "active_id": self.id},
        )

    async def report_structure_data(self):
        """Template data for the printed BoM Cost & Structure PDF.

        Reuses the same explosion/flattening as the on-screen tree (via
        BomStructureReport.ui_structure) so the PDF and the interactive view show
        identical numbers. Keys are merged into the report's per-record context.
        """
        BomStructureReport = get_model("BomStructureReport")
        report = await BomStructureReport.new({})
        data = await report.ui_structure(bom_id=self.id)
        return {
            "structure_rows": data["rows"],
            "structure_currency": data["currency"],
            "structure_total": data["total_cost"],
        }

    async def get_component_lines(self, variant):
        """Return the components ``variant`` consumes, normalized to *one unit* of the BoM's
        product.

        Each entry is ``(component_variant, qty_per_unit, line_uom)`` where
        ``qty_per_unit = line.quantity / bom.quantity`` (in ``line_uom``). This is the
        single seam both the cost/structure explosion and the planning explosion read
        from, so the "which components, how many per unit" question is answered in one
        place. Read through `lines_for`, so a line for other variants is left out and a
        matched component is the variant's own. By-products are outputs, not components,
        and lines with a zero/blank quantity are skipped.
        """
        bom_qty = self.quantity or 1.0
        out = []
        for line, component in await self.lines_for(variant):
            if not line.quantity or line.is_byproduct_output():
                continue
            out.append((component, line.quantity / bom_qty, line.uom))
        return out

    async def explode(self, variant, quantity=None, _visited=None):
        """Explode this BoM into a multi-level cost/structure tree for ``quantity`` units.

        Returns a single root node (the product being built) whose ``children`` are the
        component nodes (each recursively exploded when the component itself has a BoM)
        plus this level's operation nodes. ``cost`` on every node is the rolled-up total
        for its whole sub-tree; a bought/leaf component costs ``qty × unit_cost`` at the
        product's effective (Standard/Average/FIFO) cost. Cycle-guarded — a product that
        reappears down its own tree raises, matching the BomLine circular-reference guard.

        ``variant`` is the variant being made (see `lines_for`). Left ``None`` on a bill whose
        components depend on the variant, the root carries one tree per variant instead
        (kind "Variant"), each costed on its own — there is no single answer to explode.

        Material cost only in the base module; the mrp module extends
        ``_explode_operation_nodes`` to fold in work-center operation cost.
        """
        # `product__uom` too: the root node falls back to the product's UoM when the BoM
        # declares none of its own.
        await self.fetch_related("product", "product__uom", "uom")
        product = self.product
        if quantity is None:
            quantity = self.quantity or 1.0

        if _visited is None:
            _visited = frozenset()
        if variant is None and await self.varies_by_variant():
            variant = await self._variant_being_made(None)
            if variant is None:
                return await self._explode_each_variant(quantity, _visited)
        if product and product.id in _visited:
            raise UserError(t("Circular BOM reference detected for '{product}'.", product=product.name))
        _visited = _visited | ({product.id} if product else frozenset())

        Bom = get_model("Bom")
        children = []
        material_cost = 0.0

        for component, qty_per_unit, line_uom in await self.get_component_lines(variant):
            await component.fetch_related("product")
            comp_product = component.product
            comp_uom = None
            if comp_product:
                await comp_product.fetch_related("uom")
                comp_uom = comp_product.uom
            need_qty = qty_per_unit * quantity  # in line_uom

            # Quantity expressed in the component product's own UoM (for costing and for
            # scaling a nested explosion, both of which speak the product UoM).
            qty_in_product_uom = need_qty
            if line_uom and comp_uom and line_uom.id != comp_uom.id:
                qty_in_product_uom = await line_uom.convert(need_qty, comp_uom, round_result=False)

            nested = (
                await Bom.find_bom(product=comp_product.id, product_variant=component.id)
                if comp_product
                else None
            )
            if nested:
                node = await nested.explode(component, quantity=qty_in_product_uom, _visited=_visited)
                node["kind"] = "Component"
                node["variant_id"] = component.id
                node["name"] = component.name
                node["qty"] = need_qty
                node["uom"] = line_uom.name if line_uom else node.get("uom", "")
                children.append(node)
                material_cost += node["cost"]
            else:
                # The component's OWN cost: matched lines make a Bamboo desk consume the
                # Bamboo top, and the product-level figure would be some other variant's.
                unit_cost = await component.get_cost_price()
                cost = qty_in_product_uom * (unit_cost or 0.0)
                children.append(
                    {
                        "kind": "Component",
                        "variant_id": component.id,
                        "product_id": comp_product.id if comp_product else None,
                        "name": component.name,
                        "qty": need_qty,
                        "uom": (line_uom.name if line_uom else (comp_uom.name if comp_uom else "")),
                        "unit_cost": unit_cost or 0.0,
                        "cost": cost,
                        "manufactured": False,
                        "children": [],
                    }
                )
                material_cost += cost

        op_nodes, op_cost = await self._explode_operation_nodes(quantity)
        children.extend(op_nodes)

        if variant is None:
            variant_id = self.product_variant_id
        else:
            variant_id = variant if isinstance(variant, int) else variant.id
        return {
            "kind": "Product",
            "variant_id": variant_id,
            "product_id": product.id if product else None,
            "name": product.name if product else "",
            "qty": quantity,
            "uom": self.uom.name if self.uom else (product.uom.name if product and product.uom else ""),
            "unit_cost": None,
            "cost": material_cost + op_cost,
            "manufactured": True,
            "children": children,
        }

    async def _explode_each_variant(self, quantity, _visited):
        """The explosion of a product-level bill that consumes different components for
        different variants, read without one: a "Variant" node per active variant, each the
        whole tree for that variant. The root's cost is left out — the variants cost
        different amounts and there is no one figure that is right."""
        ProductVariant = get_model("ProductVariant")
        await self.fetch_related("product", "product__uom", "uom")
        product = self.product
        variants = await ProductVariant.filter(product=self.product_id).order_by("id ASC").all()
        children = []
        for variant in variants:
            node = await self.explode(variant, quantity=quantity, _visited=_visited)
            node["kind"] = "Variant"
            node["name"] = variant.display_name
            children.append(node)
        return {
            "kind": "Product",
            "variant_id": None,
            "product_id": product.id if product else None,
            "name": product.name if product else "",
            "qty": quantity,
            "uom": self.uom.name if self.uom else (product.uom.name if product and product.uom else ""),
            "unit_cost": None,
            "cost": None,
            "manufactured": True,
            "children": children,
        }

    async def _explode_operation_nodes(self, quantity):
        """Seam for the mrp module to append work-center operation cost nodes.

        Base (material-only) BoMs have no operations, so this returns nothing. The mrp
        module overrides it to return ``(operation_nodes, total_operation_cost)``.
        """
        return [], 0.0

    # =========================================================================
    # HOOKS
    # =========================================================================

    # NOTE: creating a Kit BoM deliberately writes NOTHING to its product.
    #
    # It used to set `track_inventory = False` and `procurement_trigger = "To Stock"`,
    # reasoning that a kit holds no stock of its own and is never bought or made. Both
    # facts are true; persisting them into those two columns was not the way to record
    # them. `track_inventory` is an operator's decision ("is this thing stocked"), and a
    # BoM overwriting it destroyed an answer the system had no way to restore — nothing
    # recomputed it, so deactivating the Kit BoM left the product a non-stock item
    # forever. The write was also order-dependent once mrp shipped a counterpart hook
    # that set it back to True for a Normal BoM: a product carrying both kinds ended up
    # with whichever value happened to be written last.
    #
    # `is_kit` already holds the fact, computed from exactly this condition and stored on
    # the product row, so it is free to read and reverses itself the moment the Kit BoM
    # goes away. Every consumer asks it directly — `product.track_inventory and not
    # product.is_kit` at the stock/valuation sites, `Q(is_kit=False)` in count-sheet
    # filters, `_plan_procurement_trigger` for supply timing.


def _edited_line_ids(commands):
    """Ids of the existing lines a save writes to (``edit``/``delete``/``unlink``/``set``):
    those carry what the user typed against the new unit, so they are not rescaled."""
    ids = set()
    for command in commands or []:
        if not isinstance(command, (list, tuple)) or not command:
            continue
        verb = command[0]
        if verb in ("edit", "delete", "unlink") and len(command) >= 2:
            target = command[1]
            for item in target if isinstance(target, (list, tuple)) else [target]:
                if isinstance(item, int):
                    ids.add(item)
        elif verb == "set" and len(command) >= 2:
            ids.update(i for i in command[1] if isinstance(i, int))
    return ids
