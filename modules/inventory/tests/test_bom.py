# SPDX-License-Identifier: Apache-2.0
"""
Bill of Materials (Kit) Tests

Tests for:
- BOM creation and validation
- Kit explosion (flattened components)
- Circular reference detection
- Nested kit resolution
- A Kit BoM leaving its product's own settings untouched
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.reports import generate_pdf_bytes


async def make_kit_product(name=None):
    """A product declared a kit — the prerequisite for holding a kit bill.

    Kit-ness is the product's declaration, so a bill can't be hung on an arbitrary
    stocked product any more (the validation refuses it). Tests that need a bill build
    their own parent here rather than borrowing a demo product, which also stops them
    depending on whatever demo data happens to be installed.
    """
    return await get_model("Product").create(
        name=name or f"Kit {uuid.uuid4().hex[:6]}", is_kit=True
    )


class TestBomCreation(TestCase):
    """Test BOM creation and validation."""

    async def test_create_basic_bom(self):
        """Test creating a basic BOM."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await make_kit_product()

        bom = await Bom.create(
            product=product,
            quantity=1.0,
        )
        self.assertIsNotNone(bom.id)
        # No kind on the bill — it follows the product, which is declared a kit.
        await bom.fetch_related("product")
        self.assertTrue(bom.product.is_kit)

    async def test_bom_quantity_validation(self):
        """Test that quantity must be greater than 0."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await make_kit_product()

        with self.assertRaises((UserError, Exception)):
            await Bom.create(
                product=product,
                quantity=0,
            )

    async def test_bom_negative_quantity_rejected(self):
        """Test that negative quantity is rejected."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await make_kit_product()

        with self.assertRaises((UserError, Exception)):
            await Bom.create(
                product=product,
                quantity=-1,
            )


class TestKitExplosion(TestCase):
    """Test kit BOM flattening (explosion) into components."""

    async def test_get_flattened_components(self):
        """Test flattening a simple BOM into leaf components."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # Find products for BOM
        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < 3:
            self.skipTest("fewer than 3 product variants available")

        comp1 = variants[1]
        comp2 = variants[2]
        parent_product = await make_kit_product("Flatten Kit")

        bom = await Bom.create(
            product=parent_product,
            quantity=1.0,
        )

        await BomLine.create(
            bom=bom,
            component_variant=comp1,
            quantity=2.0,
        )
        await BomLine.create(
            bom=bom,
            component_variant=comp2,
            quantity=3.0,
        )

        components = await bom.get_flattened_components(None)
        self.assertIsInstance(components, dict)
        self.assertGreaterEqual(len(components), 2)

    async def test_flattened_components_quantities(self):
        """Test that flattened quantities scale correctly."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < 2:
            self.skipTest("fewer than 2 product variants available")

        parent_product = await make_kit_product("Scaled Kit")

        bom = await Bom.create(
            product=parent_product,
            quantity=2.0,  # BOM for 2 units
        )
        await BomLine.create(
            bom=bom,
            component_variant=variants[1],
            quantity=4.0,
        )

        # For 1 unit of kit, we need 4/2 = 2 units of component
        components = await bom.get_flattened_components(None)
        if variants[1].id in components:
            self.assertAlmostEqual(components[variants[1].id], 2.0, places=2)


class TestBomUnit(TestCase):
    """A bill counts in its product's unit, however it is created."""

    async def test_a_bill_created_without_a_unit_takes_the_product_s(self):
        Bom = get_model("Bom")
        product = await make_kit_product()

        bom = await Bom.create(product=product, quantity=1.0)
        bom = await Bom.filter(id=bom.id).first()
        self.assertEqual(bom.uom_id, product.uom_id)

    async def test_picking_the_product_on_the_form_sets_the_unit(self):
        Bom = get_model("Bom")
        product = await make_kit_product()

        on_form = await Bom.new({"product": product.id, "quantity": 1.0}, False)
        on_form, changed = await on_form.trigger_ui_effects("product")
        self.assertEqual(on_form.uom.id, product.uom_id)
        self.assertIn("uom", changed)


class TestBomExplode(TestCase):
    """Test the multi-level BoM explosion + cost rollup that backs the tree report."""

    async def _variants(self, n):
        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < n:
            self.skipTest(f"fewer than {n} product variants available")
        return variants

    async def test_explode_single_level(self):
        """A one-level BoM explodes to a product root whose children are its lines."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        variants = await self._variants(3)
        comp1, comp2 = variants[1], variants[2]
        parent_product = await make_kit_product()

        bom = await Bom.create(product=parent_product, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=comp1, quantity=2.0)
        await BomLine.create(bom=bom, component_variant=comp2, quantity=3.0)

        root = await bom.explode(None)
        self.assertEqual(root["kind"], "Product")
        # Two component children (operations only appear with mrp installed).
        components = [c for c in root["children"] if c["kind"] == "Component"]
        self.assertEqual(len(components), 2)
        qtys = sorted(c["qty"] for c in components)
        self.assertEqual(qtys, [2.0, 3.0])
        # Root cost is the rollup of its children.
        self.assertAlmostEqual(root["cost"], sum(c["cost"] for c in root["children"]), places=4)

    async def test_explode_quantity_scales(self):
        """Exploding for N units scales component quantities by N / bom.quantity."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        variants = await self._variants(2)
        comp = variants[1]
        parent_product = await make_kit_product()

        bom = await Bom.create(product=parent_product, quantity=2.0)  # BoM makes 2
        await BomLine.create(bom=bom, component_variant=comp, quantity=4.0)

        root = await bom.explode(None, quantity=6.0)  # want 6 units -> 3 batches -> 12 components
        comp_node = next(c for c in root["children"] if c["kind"] == "Component")
        self.assertAlmostEqual(comp_node["qty"], 12.0, places=4)

    async def test_report_ui_structure_rows(self):
        """The report data_method returns a flat tree: a root row with nested children."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        BomStructureReport = get_model("BomStructureReport")
        variants = await self._variants(3)
        comp1, comp2 = variants[1], variants[2]
        parent_product = await make_kit_product()

        bom = await Bom.create(product=parent_product, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=comp1, quantity=2.0)
        await BomLine.create(bom=bom, component_variant=comp2, quantity=3.0)

        report = await BomStructureReport.new({})
        result = await report.ui_structure(bom_id=bom.id)
        rows = result["rows"]
        # Root product + a "Components" section + 2 component rows = 4 rows.
        self.assertEqual(len(rows), 4)
        roots = [r for r in rows if r["parent"] is None]
        self.assertEqual(len(roots), 1)
        self.assertEqual(roots[0]["kind"], "Product")
        # The product's only direct child is the "Components" type section.
        sections = [r for r in rows if r["parent"] == roots[0]["id"]]
        self.assertEqual(len(sections), 1)
        self.assertEqual(sections[0]["name"], "Components")
        # The two components hang off that section.
        comps = [r for r in rows if r["parent"] == sections[0]["id"]]
        self.assertEqual(len(comps), 2)
        self.assertTrue(all(c["kind"] == "Component" for c in comps))
        # The root carries the whole cost => 100% share.
        self.assertAlmostEqual(roots[0]["cost_share"], 100.0, places=1)

    async def test_report_no_bom_is_empty(self):
        """A product with no BoM yields an empty tree, not an error."""
        BomStructureReport = get_model("BomStructureReport")
        report = await BomStructureReport.new({})
        result = await report.ui_structure(bom_id=999999999)
        self.assertEqual(result["rows"], [])


class TestBomStructurePrint(TestCase):
    """End-to-end PDF rendering of the BoM Cost & Structure report."""

    async def setUp(self):
        admin = await self.ensure_admin_user()
        if not admin.default_company:
            company = await get_model("Company").filter().first()
            if company:
                await admin.update(default_company=company.id)
        self.act_as(admin)

    async def _bom_with_lines(self):
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < 3:
            self.skipTest("fewer than 3 product variants available")
        c1, c2 = variants[1], variants[2]
        parent_product = await make_kit_product()
        bom = await Bom.create(product=parent_product, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=c1, quantity=2.0)
        await BomLine.create(bom=bom, component_variant=c2, quantity=1.0)
        return bom

    async def test_report_data_carries_depth_and_branch(self):
        """The print data_method returns tree rows with depth + is_branch flags."""
        bom = await self._bom_with_lines()
        data = await bom.report_structure_data()
        rows = data["structure_rows"]
        self.assertTrue(rows)
        root = rows[0]
        self.assertEqual(root["depth"], 0)
        self.assertTrue(root["is_branch"])  # the product root has children
        # Leaf components are deeper and not branches.
        leaves = [r for r in rows if r["kind"] == "Component"]
        self.assertTrue(all(not lf["is_branch"] and lf["depth"] > 0 for lf in leaves))

    async def test_renders_pdf(self):
        """The ReportAction renders a real PDF via the template + data_method."""
        bom = await self._bom_with_lines()
        report = await get_model("ReportAction").filter(identifier="bom_structure_print").first()
        self.assertIsNotNone(report)
        content, filename, media_type = await generate_pdf_bytes(
            report_id=report.id, model="Bom", instance_ids=[bom.id]
        )
        self.assertEqual(media_type, "application/pdf")
        self.assertEqual(content[:5], b"%PDF-")
        self.assertTrue(filename.endswith(".pdf"))


class TestKitIsADeclaration(TestCase):
    """Kit-ness is what the operator declares, and the bill must agree with it.

    It used to be derived from "does an active Kit BoM exist", which put intent behind
    data: a product only became a kit once its bill was saved, and archiving that bill
    silently turned the phantom back into a stocked product with no stock and no cost
    layers. Declared instead, the bill never moves the declaration on its own.

    The reverse does NOT hold: the declaration is free to move while a bill is live, and
    re-purposes it. That is what a bill with no kind of its own is for.
    """

    async def _kit_with_bill(self, name):
        product = await make_kit_product(name)
        bom = await get_model("Bom").create(product=product, quantity=1.0)
        return product, bom

    async def _reread(self, product):
        return await get_model("Product").filter(id=product.id).bypass_cache().first()

    async def test_declaring_a_kit_clears_its_stock_settings(self):
        """The ui effect: a kit holds no stock, so those settings stop applying."""
        product = await get_model("Product").create(
            name="Declared Kit", track_inventory=True, allow_negative_stock=True
        )
        product.is_kit = True
        await product.on_is_kit_change()
        self.assertFalse(product.track_inventory)
        self.assertFalse(product.allow_negative_stock)

    async def test_a_kit_cannot_track_inventory(self):
        """The validation behind the effect, for writes that never touch a form."""
        with self.assertRaises(ValidationError):
            await get_model("Product").create(
                name="Stocked Kit", is_kit=True, track_inventory=True
            )

    async def test_a_declared_kit_is_not_stocked_by_default(self):
        kit = await make_kit_product("Plain Kit")
        fresh = await self._reread(kit)
        self.assertTrue(fresh.is_kit)
        self.assertFalse(fresh.track_inventory)

    async def test_a_bill_on_a_stocked_product_is_a_production_bill(self):
        """No longer refused: with no kind on the bill, what it means follows its product.

        On a stocked product the same component list means "what is consumed to build this",
        which is a perfectly good bill — it just needs mrp to act on it.
        """
        stocked = await get_model("Product").create(name="Stocked With Bill", track_inventory=True)
        bom = await get_model("Bom").create(product=stocked, quantity=1.0)
        self.assertIsNotNone(bom.id)
        await bom.fetch_related("product")
        self.assertFalse(bom.product.is_kit)

    async def test_a_bill_needs_a_kit_or_a_stocked_product(self):
        """Neither a kit nor stocked means the bill has nothing to do — refused loudly."""
        neither = await get_model("Product").create(name="Service With Bill", track_inventory=False)
        with self.assertRaises(ValidationError):
            await get_model("Bom").create(product=neither, quantity=1.0)

    async def test_a_live_bill_does_not_freeze_the_declaration(self):
        """The flip is the operator's to make, bill or no bill.

        This used to raise while any active bill existed ("archive the bill first"), which
        an operator could satisfy by archiving, flipping and unarchiving — the identical end
        state, three clicks later. The bill carries no kind of its own precisely so the
        product's declaration can be the single answer, so re-purposing it is the mechanism
        rather than damage, and the bill survives the flip untouched.
        """
        product, bom = await self._kit_with_bill("Kit With Bill")
        await product.update(is_kit=False, track_inventory=True)

        flipped = await self._reread(product)
        self.assertFalse(flipped.is_kit)

        surviving = await get_model("Bom").filter(id=bom.id).bypass_cache().first()
        self.assertIsNotNone(surviving, "the flip re-reads the bill, it does not destroy it")
        self.assertTrue(surviving.active)
        await surviving.fetch_related("product")
        self.assertFalse(
            surviving.product.is_kit,
            "same component list, now read as what is consumed to build the product",
        )

    async def test_archiving_the_bill_does_not_re_nature_the_product(self):
        """Archiving a bill says nothing about what the product IS.

        The declaration is the operator's, so it survives its bill being archived — the
        drift direction this class exists to pin. (Archiving is no longer a precondition
        for flipping; see `test_a_live_bill_does_not_freeze_the_declaration`.)
        """
        product, bom = await self._kit_with_bill("Kit Then Archived")
        await bom.update(active=False)

        still = await self._reread(product)
        self.assertTrue(still.is_kit, "the declaration is the operator's, not the bill's")

    async def test_kit_is_excluded_from_count_sheets(self):
        """A bundle has no physical unit to count — the components on the shelf do."""
        InventoryCount = get_model("InventoryCount")
        Warehouse = get_model("Warehouse")

        warehouse = await Warehouse.filter().first()
        if not warehouse:
            self.skipTest("no warehouse fixture")
        await warehouse.fetch_related("location_stock")
        if not warehouse.location_stock:
            self.skipTest("warehouse has no stock location")

        kit, _bom = await self._kit_with_bill("Kit Off The Count Sheet")

        count = await InventoryCount.create(
            name="Kit Is Excluded From Count Sheets",
            location=warehouse.location_stock,
            product_filter="All",
        )
        await count.action_start()

        await count.fetch_related("lines", "lines__product_variant")
        counted = set()
        for line in count.lines or []:
            if line.product_variant:
                await line.product_variant.fetch_related("product")
                counted.add(line.product_variant.product.id)
        self.assertNotIn(kit.id, counted)


class TestKitDeclarationFromTheVariantForm(TestCase):
    """The variant form is a peer editing surface, and its edits reach the template.

    A variant form is what opens from a sales order line, a receipt or the register, so the
    mirrored flags on it (Track Inventory, Allow Negative Stock, Can be Sold/Purchased — and
    Is a Kit) are editable there and propagate back to the product. `is_kit` was briefly
    read-only on the variant, which made it the one flag in that group a user could see but
    not set, and left Track Inventory locked with nothing on screen explaining why.
    """

    async def _variant_of(self, product):
        return await get_model("ProductVariant").filter(product=product).first()

    async def test_declaring_a_kit_on_the_variant_reaches_the_product(self):
        product = await get_model("Product").create(name="Variant Declares Kit", track_inventory=True)
        variant = await self._variant_of(product)

        await variant.update(is_kit=True)

        fresh = await get_model("Product").filter(id=product.id).bypass_cache().first()
        self.assertTrue(fresh.is_kit, "the write must propagate to the template")
        self.assertFalse(fresh.track_inventory, "and carry its consequence with it")

    async def test_the_variant_effect_clears_the_stock_flags_before_saving(self):
        """What the user watches happen on screen, rather than a refusal after saving."""
        product = await get_model("Product").create(
            name="Variant Effect Kit", track_inventory=True, allow_negative_stock=True
        )
        variant = await self._variant_of(product)
        await variant.fetch_related("product")

        variant.is_kit = True
        await variant.on_is_kit_change()

        self.assertFalse(variant.track_inventory)
        self.assertFalse(variant.allow_negative_stock)

    async def test_untracking_on_the_variant_clears_allow_negative(self):
        """Parity with the template form, which has always done this."""
        product = await get_model("Product").create(
            name="Variant Untrack", track_inventory=True, allow_negative_stock=True
        )
        variant = await self._variant_of(product)

        variant.track_inventory = False
        await variant.on_track_inventory_change()

        self.assertFalse(variant.allow_negative_stock)


class TestKitShippingWeightRollsUpFromItsBill(TestCase):
    """A kit is weighed by what it explodes into, never by a number typed onto the bundle.

    A kit line carries the BUNDLE's variant — explosion happens further down, into transfer
    plans — so every line-walking consumer used to read the kit's own `weight` field. Nothing
    kept that in step with the bill, and the carrier's parcel builder weighs the component
    rows the explosion produced, so the same order could be weighed two different ways. The
    rollup makes the two agree by construction.
    """

    async def _variant_of(self, product):
        return await get_model("ProductVariant").filter(product=product).first()

    async def _kit_of(self, components, kit_weight=0.0):
        """A kit whose bill is `[(component_product, qty_per_kit), ...]`."""
        Product = get_model("Product")
        kit = await Product.create(
            name=f"Weigh Kit {uuid.uuid4().hex[:6]}", is_kit=True, weight=kit_weight
        )
        bom = await get_model("Bom").create(product=kit, quantity=1.0)
        for component, qty in components:
            await get_model("BomLine").create(
                bom=bom, component_variant=await self._variant_of(component), quantity=qty
            )
        return kit

    async def _part(self, weight):
        return await get_model("Product").create(
            name=f"Weigh Part {uuid.uuid4().hex[:6]}", track_inventory=True, weight=weight
        )

    async def test_a_kits_weight_is_the_sum_of_its_components(self):
        kit = await self._kit_of([(await self._part(2.0), 3.0), (await self._part(0.5), 4.0)])
        variant = await self._variant_of(kit)

        self.assertAlmostEqual(await variant.effective_shipping_weight(), 8.0, places=3)

    async def test_a_weight_typed_onto_the_kit_is_ignored(self):
        """The regression: the bundle never ships as itself, so its own field is not read."""
        kit = await self._kit_of([(await self._part(2.0), 3.0)], kit_weight=999.0)
        variant = await self._variant_of(kit)

        self.assertAlmostEqual(await variant.effective_shipping_weight(), 6.0, places=3)

    async def test_a_kit_with_no_bill_weighs_nothing_rather_than_its_typed_weight(self):
        kit = await get_model("Product").create(name="Billless Kit", is_kit=True, weight=42.0)
        variant = await self._variant_of(kit)

        self.assertEqual(await variant.effective_shipping_weight(), 0.0)

    async def test_a_nested_kit_totals_its_real_contents(self):
        """Flattening recurses to leaf components, so a kit of kits is not weighed as zero."""
        inner = await self._kit_of([(await self._part(1.5), 2.0)])          # 3.0
        outer = await get_model("Product").create(
            name=f"Outer Kit {uuid.uuid4().hex[:6]}", is_kit=True
        )
        outer_bom = await get_model("Bom").create(product=outer, quantity=1.0)
        await get_model("BomLine").create(
            bom=outer_bom, component_variant=await self._variant_of(inner), quantity=2.0
        )

        variant = await self._variant_of(outer)
        self.assertAlmostEqual(await variant.effective_shipping_weight(), 6.0, places=3)

    async def test_a_plain_product_still_weighs_itself(self):
        part = await self._part(7.25)
        variant = await self._variant_of(part)

        self.assertAlmostEqual(await variant.effective_shipping_weight(), 7.25, places=3)

    async def test_a_variant_override_still_wins_on_a_plain_product(self):
        part = await self._part(7.25)
        variant = await self._variant_of(part)
        await variant.update(weight=1.5)

        fresh = await get_model("ProductVariant").filter(id=variant.id).bypass_cache().first()
        self.assertAlmostEqual(await fresh.effective_shipping_weight(), 1.5, places=3)


class TestFlattenConvertsComponentUnits(TestCase):
    """A bill line's own unit is honoured, not assumed to be the component's.

    `BomLine.uom` defaults to the component's unit but is validated only to be in the same
    CATEGORY, so "2 g" of a part stocked in kg is a legitimate bill. Flattening used to
    return the raw number, so that line read as 2 kg downstream — a 1000x error reaching
    every caller: kit availability, the kit explosion on a sale and a purchase, the
    manufacturing picking, and the shipping-weight rollup.
    """

    async def _uom_pair(self):
        """(stock_unit, line_unit) in one category, line_unit smaller — e.g. (kg, g)."""
        UoM = get_model("UoM")
        big = await UoM.filter(identifier="uom_kg").first()
        small = await UoM.filter(identifier="uom_g").first()
        if not big or not small:
            self.skipTest("no Kilogram/Gram pair in this database")
        return big, small

    async def _part_in(self, name, uom):
        product = await get_model("Product").create(
            name=f"{name} {uuid.uuid4().hex[:6]}", track_inventory=True, uom=uom.id
        )
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def test_a_line_in_another_unit_is_converted_to_the_components_own(self):
        kg, g = await self._uom_pair()
        part = await self._part_in("Flatten Grams", kg)

        kit = await make_kit_product("Flatten Grams Kit")
        bom = await get_model("Bom").create(product=kit.id, quantity=1)
        await get_model("BomLine").create(
            bom=bom.id, component_variant=part.id, quantity=2, uom=g.id
        )

        flat = await bom.get_flattened_components(None)
        self.assertAlmostEqual(
            flat[part.id], 0.002, places=6, msg="2 g of a kg-stocked part is 0.002 kg"
        )

    async def test_a_line_already_in_the_components_unit_is_untouched(self):
        kg, _g = await self._uom_pair()
        part = await self._part_in("Flatten Same", kg)

        kit = await make_kit_product("Flatten Same Kit")
        bom = await get_model("Bom").create(product=kit.id, quantity=1)
        await get_model("BomLine").create(
            bom=bom.id, component_variant=part.id, quantity=2, uom=kg.id
        )

        self.assertAlmostEqual((await bom.get_flattened_components(None))[part.id], 2.0)

    async def test_conversion_survives_nesting(self):
        """Rounding stays off through the recursion — rounding grams into kg lands on zero."""
        kg, g = await self._uom_pair()
        leaf = await self._part_in("Flatten Nested Leaf", kg)

        inner = await make_kit_product("Flatten Nested Inner")
        inner_bom = await get_model("Bom").create(product=inner.id, quantity=1)
        await get_model("BomLine").create(
            bom=inner_bom.id, component_variant=leaf.id, quantity=2, uom=g.id
        )
        inner_variant = await get_model("ProductVariant").filter(product=inner.id).first()

        outer = await make_kit_product("Flatten Nested Outer")
        outer_bom = await get_model("Bom").create(product=outer.id, quantity=1)
        await get_model("BomLine").create(
            bom=outer_bom.id, component_variant=inner_variant.id, quantity=3
        )

        flat = await outer_bom.get_flattened_components(None)
        self.assertAlmostEqual(flat[leaf.id], 0.006, places=6)
