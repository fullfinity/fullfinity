# SPDX-License-Identifier: Apache-2.0
"""A product-level bill serving several variants.

A line can be limited to some variants (`variant_values`) and can take its component's
variant from the variant being made (`matched_attributes`). Both are read in one place,
`Bom.lines_for(variant)`, which every reader of a bill goes through; these tests pin what
that answers, and that the readers built on it (kits, cost, the structure tree, a kit's
stock) answer the same.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError

from fullfinity.modules.inventory.tests._variant_fixtures import make_attribute, make_product, variant_with


class VariantBillBase(TestCase):
    """A desk in two finishes and two sizes, built from one product-level bill:

    - a frame, for every desk;
    - an edge band, only for Bamboo desks;
    - a top that comes in both finishes, matched to the desk's finish;
    - a long leg set, only for Large desks.
    """

    is_kit = False

    async def setUp(self):
        BomLine = get_model("BomLine")
        ProductVariant = get_model("ProductVariant")

        self.finish, f = await make_attribute("Finish", ["Bamboo", "Oak"])
        self.bamboo, self.oak = f["Bamboo"], f["Oak"]
        self.size, s = await make_attribute("Size", ["Small", "Large"])
        self.small, self.large = s["Small"], s["Large"]

        kind = {"is_kit": True} if self.is_kit else {"track_inventory": True}
        self.desk = await make_product(
            "Desk", [(self.finish, [self.bamboo, self.oak]), (self.size, [self.small, self.large])], **kind
        )
        self.top = await make_product(
            "Desk Top", [(self.finish, [self.bamboo, self.oak])], track_inventory=True
        )
        self.frame = await get_model("Product").create(
            name=f"Frame {uuid.uuid4().hex[:4]}", track_inventory=True, cost_price=40.0
        )
        self.band = await get_model("Product").create(
            name=f"Edge Band {uuid.uuid4().hex[:4]}", track_inventory=True, cost_price=5.0
        )
        self.legs = await get_model("Product").create(
            name=f"Long Legs {uuid.uuid4().hex[:4]}", track_inventory=True, cost_price=15.0
        )
        self.frame_v = await ProductVariant.filter(product=self.frame.id).first()
        self.band_v = await ProductVariant.filter(product=self.band.id).first()
        self.legs_v = await ProductVariant.filter(product=self.legs.id).first()
        self.top_bamboo = await variant_with(self.top, self.bamboo)
        self.top_oak = await variant_with(self.top, self.oak)
        await self.top_bamboo.update(cost=30.0)
        await self.top_oak.update(cost=70.0)

        self.bom = await get_model("Bom").create(product=self.desk.id, quantity=1.0)
        self.frame_line = await BomLine.create(bom=self.bom.id, component_variant=self.frame_v.id, quantity=1.0)
        self.band_line = await BomLine.create(
            bom=self.bom.id, component_variant=self.band_v.id, quantity=2.0,
            variant_values=[["link", [self.bamboo.id]]],
        )
        # Written with the Bamboo top; the desk's own finish picks the one consumed.
        self.top_line = await BomLine.create(
            bom=self.bom.id, component_variant=self.top_bamboo.id, quantity=1.0,
            matched_attributes=[["link", [self.finish.id]]],
        )
        self.legs_line = await BomLine.create(
            bom=self.bom.id, component_variant=self.legs_v.id, quantity=4.0,
            variant_values=[["link", [self.large.id]]],
        )
        self.bom = await get_model("Bom").filter(id=self.bom.id).first()

    async def consumed(self, variant):
        return {component.id: line.quantity for line, component in await self.bom.lines_for(variant)}


class TestLinesForVariant(VariantBillBase):

    async def test_each_variant_consumes_its_own_components(self):
        bamboo_small = await variant_with(self.desk, self.bamboo, self.small)
        oak_large = await variant_with(self.desk, self.oak, self.large)

        self.assertEqual(
            await self.consumed(bamboo_small),
            {self.frame_v.id: 1.0, self.band_v.id: 2.0, self.top_bamboo.id: 1.0},
        )
        self.assertEqual(
            await self.consumed(oak_large),
            {self.frame_v.id: 1.0, self.top_oak.id: 1.0, self.legs_v.id: 4.0},
        )

    async def test_values_of_one_attribute_are_alternatives(self):
        """Limiting a line to Bamboo OR Oak is every finish — the line applies throughout."""
        await self.band_line.update(variant_values=[["link", [self.oak.id]]])
        oak_small = await variant_with(self.desk, self.oak, self.small)
        self.assertIn(self.band_v.id, await self.consumed(oak_small))

    async def test_values_of_different_attributes_must_all_match(self):
        await self.band_line.update(variant_values=[["link", [self.large.id]]])  # Bamboo AND Large
        self.assertNotIn(self.band_v.id, await self.consumed(await variant_with(self.desk, self.bamboo, self.small)))
        self.assertIn(self.band_v.id, await self.consumed(await variant_with(self.desk, self.bamboo, self.large)))

    async def test_a_bill_that_varies_refuses_to_guess_the_variant(self):
        with self.assertRaises(UserError):
            await self.bom.lines_for(None)

    async def test_a_bill_tied_to_one_variant_answers_for_it_without_being_told(self):
        oak_large = await variant_with(self.desk, self.oak, self.large)
        await self.bom.update(product_variant=oak_large.id)
        bom = await get_model("Bom").filter(id=self.bom.id).first()
        consumed = {c.id for _line, c in await bom.lines_for(None)}
        self.assertEqual(consumed, {self.frame_v.id, self.top_oak.id, self.legs_v.id})

    async def test_an_unconditional_bill_needs_no_variant(self):
        BomLine = get_model("BomLine")
        plain = await get_model("Bom").create(product=self.desk.id, quantity=1.0, reference="Plain")
        await BomLine.create(bom=plain.id, component_variant=self.frame_v.id, quantity=1.0)
        self.assertEqual([c.id for _l, c in await plain.lines_for(None)], [self.frame_v.id])

    async def test_an_archived_match_is_refused_not_replaced(self):
        await self.top_oak.update(active=False)
        with self.assertRaises(UserError):
            await self.bom.lines_for(await variant_with(self.desk, self.oak, self.small))

    async def test_a_dynamic_combination_is_made_when_a_bill_needs_it(self):
        """A component whose finish is Dynamic has no variant until one is needed; the bill
        needing it makes it, as choosing it on an order would."""
        ProductVariant = get_model("ProductVariant")
        finish, f = await make_attribute("Dyn Finish", ["Ash", "Teak"], mode="Dynamic")
        desk = await make_product("Dyn Desk", [(finish, [f["Ash"], f["Teak"]])], track_inventory=True)
        top = await make_product("Dyn Top", [(finish, [f["Ash"], f["Teak"]])], track_inventory=True)
        ash_top, _vv, _nv = await top.get_or_create_variant([f["Ash"].id])
        teak_desk, _vv, _nv = await desk.get_or_create_variant([f["Teak"].id])
        self.assertIsNone((await top.find_variant([f["Teak"].id]))[0])

        bom = await get_model("Bom").create(product=desk.id, quantity=1.0)
        await get_model("BomLine").create(
            bom=bom.id, component_variant=ash_top.id, quantity=1.0,
            matched_attributes=[["link", [finish.id]]],
        )
        bom = await get_model("Bom").filter(id=bom.id).first()
        [(_line, consumed)] = await bom.lines_for(teak_desk)
        made = await ProductVariant.filter(id=consumed.id).prefetch_related("attribute_values").first()
        self.assertEqual(made.product_id, top.id)
        self.assertEqual([v.id for v in made.attribute_values], [f["Teak"].id])


class TestVariantLineValidation(VariantBillBase):

    async def test_a_line_cannot_be_limited_to_a_value_the_product_is_not_made_in(self):
        _attr, other = await make_attribute("Colour", ["Red"])
        with self.assertRaises(ValidationError):
            await self.frame_line.update(variant_values=[["link", [other["Red"].id]]])

    async def test_matching_needs_the_attribute_on_the_component(self):
        with self.assertRaises(ValidationError):
            await self.frame_line.update(matched_attributes=[["link", [self.finish.id]]])

    async def test_matching_needs_the_attribute_on_the_product_being_made(self):
        colour, c = await make_attribute("Colour", ["Red", "Blue"])
        panel = await make_product("Panel", [(colour, [c["Red"], c["Blue"]])], track_inventory=True)
        red_panel = await variant_with(panel, c["Red"])
        with self.assertRaises(ValidationError):
            await get_model("BomLine").create(
                bom=self.bom.id, component_variant=red_panel.id, quantity=1.0,
                matched_attributes=[["link", [colour.id]]],
            )


class TestCostAndStructurePerVariant(VariantBillBase):

    async def test_cost_is_the_variants_own(self):
        bamboo_small = await variant_with(self.desk, self.bamboo, self.small)
        oak_large = await variant_with(self.desk, self.oak, self.large)
        # frame 40 + band 2×5 + bamboo top 30
        self.assertAlmostEqual((await self.bom.explode(bamboo_small))["cost"], 80.0)
        # frame 40 + oak top 70 + legs 4×15
        self.assertAlmostEqual((await self.bom.explode(oak_large))["cost"], 170.0)

    async def test_read_without_a_variant_the_tree_is_one_per_variant(self):
        root = await self.bom.explode(None)
        self.assertIsNone(root["cost"])
        self.assertEqual({c["kind"] for c in root["children"]}, {"Variant"})
        self.assertEqual(sorted(round(c["cost"], 2) for c in root["children"]), [80.0, 110.0, 140.0, 170.0])

    async def test_structure_report_shares_are_of_each_variants_own_total(self):
        data = await (await get_model("BomStructureReport").new({})).ui_structure(bom_id=self.bom.id)
        self.assertIsNone(data["total_cost"])
        variants = [r for r in data["rows"] if r["kind"] == "Variant"]
        self.assertEqual(len(variants), 4)
        for variant_row in variants:
            self.assertEqual(variant_row["cost_share"], 100.0)

    async def test_structure_pdf_renders_per_variant(self):
        """The printed tree carries no total when the bill is shown per variant."""
        data = await self.bom.report_structure_data()
        self.assertIsNone(data["structure_total"])


class TestKitPerVariant(VariantBillBase):

    is_kit = True

    async def test_a_kit_explodes_into_its_variants_components(self):
        oak_small = await variant_with(self.desk, self.oak, self.small)
        flat = await self.bom.get_flattened_components(oak_small)
        self.assertEqual(flat, {self.frame_v.id: 1.0, self.top_oak.id: 1.0})

    async def test_kit_stock_is_counted_per_variant_and_summed_for_the_product(self):
        StockLevel = get_model("StockLevel")
        warehouse = await get_model("Warehouse").filter().first()
        await warehouse.fetch_related("location_stock")
        location = warehouse.location_stock
        for variant, qty in [(self.frame_v, 10), (self.top_oak, 3), (self.top_bamboo, 1), (self.band_v, 10)]:
            await StockLevel.update_quantity(product_variant=variant, location=location, quantity_change=qty)

        oak_small = await variant_with(self.desk, self.oak, self.small)
        bamboo_small = await variant_with(self.desk, self.bamboo, self.small)
        self.assertEqual((await oak_small.kit_quantities())[0], 3)  # three oak tops
        self.assertEqual((await bamboo_small.kit_quantities())[0], 1)  # one bamboo top
        # Large desks need long legs, of which there are none.
        self.assertEqual((await (await variant_with(self.desk, self.oak, self.large)).kit_quantities())[0], 0)

        desk = await get_model("Product").filter(id=self.desk.id).first()
        self.assertEqual(desk.qty_on_hand, 4)


class TestDuplicateKeepsVariantLines(VariantBillBase):

    async def test_a_duplicated_bill_keeps_what_each_line_is_for(self):
        copy = await self.bom.clone()
        lines = await get_model("BomLine").filter(bom=copy.id).prefetch_related(
            "variant_values", "matched_attributes"
        ).all()
        by_component = {l.component_variant_id: l for l in lines}
        self.assertEqual([v.id for v in by_component[self.band_v.id].variant_values], [self.bamboo.id])
        self.assertEqual([a.id for a in by_component[self.top_bamboo.id].matched_attributes], [self.finish.id])


class TestVariantRuleInWords(VariantBillBase):
    """The grid reads each line's two variant settings as one phrase, so a bill is read
    without learning either term."""

    async def rule(self, line, **vals):
        if vals:
            await line.update(**vals)
        line = await get_model("BomLine").filter(id=line.id).first()
        return line.variant_rule

    async def test_a_line_every_variant_uses_says_nothing(self):
        self.assertEqual(await self.rule(self.frame_line), "")

    async def test_a_limited_line_names_its_values(self):
        self.assertEqual(await self.rule(self.band_line), "Bamboo only")

    async def test_values_of_one_attribute_read_as_alternatives(self):
        rule = await self.rule(self.band_line, variant_values=[["link", [self.oak.id]]])
        self.assertEqual(rule, "Bamboo or Oak only")

    async def test_values_of_different_attributes_read_as_all_of_them(self):
        rule = await self.rule(self.band_line, variant_values=[["link", [self.large.id]]])
        self.assertEqual(rule, "Bamboo, Large only")

    async def test_a_matched_line_names_the_attribute(self):
        self.assertEqual(await self.rule(self.top_line), f"Matches {self.finish.name}")

    async def test_both_read_together(self):
        rule = await self.rule(self.top_line, variant_values=[["link", [self.large.id]]])
        self.assertEqual(rule, f"Large only · Matches {self.finish.name}")
