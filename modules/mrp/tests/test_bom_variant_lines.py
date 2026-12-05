# SPDX-License-Identifier: Apache-2.0
"""Manufacturing a variant from a product-level bill.

One bill for a desk in Bamboo and Oak: a frame for every desk, a top matched to the desk's
finish (written with the Bamboo top), and oak shavings given off only by Oak desks. What an
order plans, consumes, produces and an unbuild gives back are the variant's own.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_bom_variant_lines"
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.inventory.tests._variant_fixtures import make_attribute, make_product, variant_with


class TestManufacturingAVariant(TestCase):

    async def setUp(self):
        ProductVariant = get_model("ProductVariant")
        BomLine = get_model("BomLine")
        suffix = uuid.uuid4().hex[:4].upper()

        self.currency = await get_model("Currency").filter(name="USD").first()
        self.warehouse = await get_model("Warehouse").create(name=f"Desk WH {suffix}", code=f"D{suffix}")
        await self.warehouse.fetch_related("location_stock")
        self.stock = self.warehouse.location_stock

        self.finish, f = await make_attribute("Finish", ["Bamboo", "Oak"])
        self.bamboo, self.oak = f["Bamboo"], f["Oak"]
        self.desk = await make_product("Desk", [(self.finish, [self.bamboo, self.oak])], track_inventory=True)
        self.top = await make_product("Top", [(self.finish, [self.bamboo, self.oak])], track_inventory=True)
        frame = await get_model("Product").create(name=f"Frame {suffix}", track_inventory=True)
        shavings = await get_model("Product").create(name=f"Oak Shavings {suffix}", track_inventory=True)

        self.desk_bamboo = await variant_with(self.desk, self.bamboo)
        self.desk_oak = await variant_with(self.desk, self.oak)
        self.top_bamboo = await variant_with(self.top, self.bamboo)
        self.top_oak = await variant_with(self.top, self.oak)
        self.frame_v = await ProductVariant.filter(product=frame.id).first()
        self.shavings_v = await ProductVariant.filter(product=shavings.id).first()

        self.bom = await get_model("Bom").create(product=self.desk.id, quantity=1.0)
        await BomLine.create(bom=self.bom.id, component_variant=self.frame_v.id, quantity=1.0)
        await BomLine.create(
            bom=self.bom.id, component_variant=self.top_bamboo.id, quantity=1.0,
            matched_attributes=[["link", [self.finish.id]]],
        )
        await BomLine.create(
            bom=self.bom.id, component_variant=self.shavings_v.id, quantity=2.0,
            is_byproduct=True, variant_values=[["link", [self.oak.id]]],
        )

        StockLevel = get_model("StockLevel")
        for variant in (self.frame_v, self.top_bamboo, self.top_oak):
            await StockLevel.update_quantity(product_variant=variant, location=self.stock, quantity_change=10)

    async def _order(self, variant, quantity=1.0):
        MO = get_model("ManufacturingOrder")
        mo = await MO.create(
            product_variant=variant.id, bom=self.bom.id, quantity=quantity,
            warehouse=self.warehouse.id, currency=self.currency.id,
        )
        await mo.action_confirm()
        return await MO.filter(id=mo.id).get()

    async def _components(self, mo):
        lines = await get_model("ManufacturingOrderLine").filter(manufacturing_order=mo.id).all()
        return {line.product_variant_id: line.quantity for line in lines}

    async def _on_hand(self, variant):
        return await get_model("StockLevel").filter(
            product_variant=variant.id, location=self.stock.id
        ).sum("quantity") or 0

    async def test_an_order_consumes_the_components_of_its_variant(self):
        oak = await self._order(self.desk_oak, 3.0)
        self.assertEqual(await self._components(oak), {self.frame_v.id: 3.0, self.top_oak.id: 3.0})
        bamboo = await self._order(self.desk_bamboo, 2.0)
        self.assertEqual(await self._components(bamboo), {self.frame_v.id: 2.0, self.top_bamboo.id: 2.0})

    async def test_the_form_plans_from_the_chosen_variant(self):
        MO = get_model("ManufacturingOrder")
        mo = await MO.new({"warehouse": self.warehouse.id, "currency": self.currency.id, "quantity": 1.0})
        mo.bom = await get_model("Bom").filter(id=self.bom.id).get()
        mo, _changed = await mo.trigger_ui_effects("bom")
        # No variant yet: the components depend on it, so nothing is planned.
        self.assertEqual(list(mo.lines or []), [])

        mo.product_variant = self.desk_oak
        mo, _changed = await mo.trigger_ui_effects("product_variant")
        self.assertEqual(
            sorted(line.product_variant.id for line in mo.lines), sorted([self.frame_v.id, self.top_oak.id])
        )

    async def test_by_products_come_off_only_the_variants_they_are_for(self):
        Wizard = get_model("ProduceWizard")
        for variant in (self.desk_bamboo, self.desk_oak):
            mo = await self._order(variant, 1.0)
            wizard = await Wizard.new({"manufacturing_order": mo.id, "quantity": 1.0})
            await wizard.action_produce()
        self.assertAlmostEqual(await self._on_hand(self.shavings_v), 2.0)
        self.assertAlmostEqual(await self._on_hand(self.top_oak), 9.0)
        self.assertAlmostEqual(await self._on_hand(self.top_bamboo), 9.0)

    async def test_an_unbuild_gives_back_the_variants_own_components(self):
        mo = await self._order(self.desk_oak, 1.0)
        wizard = await get_model("ProduceWizard").new({"manufacturing_order": mo.id, "quantity": 1.0})
        await wizard.action_produce()
        unbuild = await get_model("UnbuildOrder").create(
            product=self.desk.id, product_variant=self.desk_oak.id, bom=self.bom.id, quantity=1.0,
            source_location=self.stock.id, dest_location=self.stock.id,
        )
        await unbuild.action_unbuild()
        self.assertAlmostEqual(await self._on_hand(self.top_oak), 10.0)
        self.assertAlmostEqual(await self._on_hand(self.top_bamboo), 10.0)
        self.assertAlmostEqual(await self._on_hand(self.desk_oak), 0.0)

    async def test_a_scrap_offers_the_variants_materials(self):
        mo = await self._order(self.desk_bamboo, 1.0)
        ids = await mo.material_variant_ids()
        self.assertIn(self.top_bamboo.id, ids)
        self.assertNotIn(self.top_oak.id, ids)
        self.assertNotIn(self.shavings_v.id, ids)
