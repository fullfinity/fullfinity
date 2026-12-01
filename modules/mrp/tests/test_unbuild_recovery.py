# SPDX-License-Identifier: Apache-2.0
"""What an unbuild order gives back.

- A lot-tracked component comes back under the lot the original order consumed. It used
  to be impossible: the recovery move named no lot, and stock refuses a tracked product
  without one — so any product with a tracked component could not be unbuilt at all.
- Without the original order there is no honest lot to name, so it is refused in words.
- A by-product is not recovered: it came off the line beside the product, never inside it.
- The bill's own unit is respected: a bill written for a dozen gives back a twelfth per unit.
- Choosing the original order fills in the product, bill and lot.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_unbuild_recovery"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.mrp.tests._production_fixtures import lot_tracked_production, produce


class TestUnbuildRecovery(TestCase):

    async def _unbuild(self, fx, quantity, **vals):
        UnbuildOrder = get_model("UnbuildOrder")
        stock = fx["warehouse"].location_stock
        return await UnbuildOrder.create(
            product=fx["finished"].id, product_variant=fx["finished_v"].id, bom=fx["bom"].id,
            quantity=quantity, source_location=stock.id, dest_location=stock.id, **vals,
        )

    async def _on_hand(self, variant, location, lot=None):
        filters = {"product_variant": variant.id, "location": location.id}
        if lot:
            filters["lot"] = lot.id
        return await get_model("StockLevel").filter(**filters).sum("quantity") or 0

    async def test_tracked_component_returns_to_the_lot_consumed(self):
        fx = await lot_tracked_production(self, suffix="UB1")
        mo = await produce(fx, 3, lot_name="FIN-UB1")
        stock = fx["warehouse"].location_stock
        self.assertAlmostEqual(await self._on_hand(fx["comp_v"], stock, fx["comp_lot"]), 44.0)

        finished_lot = await get_model("Lot").filter(name="FIN-UB1").get()
        unbuild = await self._unbuild(fx, 1, manufacturing_order=mo.id, lot=finished_lot.id)
        await unbuild.action_unbuild()

        self.assertAlmostEqual(await self._on_hand(fx["comp_v"], stock, fx["comp_lot"]), 46.0)
        self.assertAlmostEqual(await self._on_hand(fx["finished_v"], stock, finished_lot), 2.0)

    async def test_tracked_component_without_the_order_is_refused(self):
        fx = await lot_tracked_production(self, suffix="UB2")
        await produce(fx, 1, lot_name="FIN-UB2")
        finished_lot = await get_model("Lot").filter(name="FIN-UB2").get()
        unbuild = await self._unbuild(fx, 1, lot=finished_lot.id)
        with self.assertRaises(UserError) as caught:
            await unbuild.action_unbuild()
        self.assertIn("Original Manufacturing Order", str(caught.exception))

    async def test_choosing_the_order_fills_product_bill_and_lot(self):
        """On the form, as the order is picked."""
        fx = await lot_tracked_production(self, suffix="UB3")
        mo = await produce(fx, 1, lot_name="FIN-UB3")
        stock = fx["warehouse"].location_stock
        unbuild = await get_model("UnbuildOrder").new(
            {"source_location": stock.id, "dest_location": stock.id}
        )
        unbuild.manufacturing_order = mo
        unbuild, changed = await unbuild.trigger_ui_effects("manufacturing_order")
        self.assertEqual(unbuild.product.id, fx["finished"].id)
        self.assertEqual(unbuild.product_variant.id, fx["finished_v"].id)
        self.assertEqual(unbuild.bom.id, fx["bom"].id)
        self.assertEqual(unbuild.lot.name, "FIN-UB3")
        self.assertIn("bom", changed)

    async def test_an_unbuild_named_by_its_order_alone_is_complete(self):
        """Through the API, with nothing but the order: product, variant, bill, unit and
        lot come from it, and the recovery runs."""
        fx = await lot_tracked_production(self, suffix="UB4")
        mo = await produce(fx, 2, lot_name="FIN-UB4")
        stock = fx["warehouse"].location_stock
        unbuild = (await get_model("UnbuildOrder").create(
            manufacturing_order=mo.id, quantity=1,
            source_location=stock.id, dest_location=stock.id,
        ))[0]
        unbuild = await get_model("UnbuildOrder").filter(id=unbuild.id).first()
        self.assertEqual(unbuild.product_id, fx["finished"].id)
        self.assertEqual(unbuild.product_variant_id, fx["finished_v"].id)
        self.assertEqual(unbuild.bom_id, fx["bom"].id)
        self.assertEqual(unbuild.uom_id, mo.uom_id)
        await unbuild.fetch_related("lot")
        self.assertEqual(unbuild.lot.name, "FIN-UB4")
        await unbuild.action_unbuild()
        self.assertAlmostEqual(await self._on_hand(fx["comp_v"], stock, fx["comp_lot"]), 50.0 - 2 * 2 + 2)

    async def test_an_unbuild_named_by_its_product_resolves_the_rest(self):
        """Through the API with only the product: its variant, bill and unit, as the form
        picks them; a bill given by the caller stands."""
        fx = await lot_tracked_production(self, suffix="UB5")
        stock = fx["warehouse"].location_stock
        Unbuild = get_model("UnbuildOrder")
        unbuild = (await Unbuild.create(
            product=fx["finished"].id, quantity=1,
            source_location=stock.id, dest_location=stock.id,
        ))[0]
        unbuild = await Unbuild.filter(id=unbuild.id).first()
        await fx["finished"].fetch_related("uom")
        self.assertEqual(unbuild.product_variant_id, fx["finished_v"].id)
        self.assertEqual(unbuild.bom_id, fx["bom"].id)
        self.assertEqual(unbuild.uom_id, fx["finished"].uom.id)

    async def test_an_order_cannot_be_unbuilt_beyond_what_it_produced(self):
        """The same order used to be unbuildable any number of times."""
        fx = await lot_tracked_production(self, suffix="UB6")
        mo = await produce(fx, 2, lot_name="FIN-UB6")
        stock = fx["warehouse"].location_stock
        Unbuild = get_model("UnbuildOrder")
        first = (await Unbuild.create(
            manufacturing_order=mo.id, quantity=2, source_location=stock.id, dest_location=stock.id,
        ))[0]
        await first.action_unbuild()
        with self.assertRaises(UserError) as caught:
            await Unbuild.create(
                manufacturing_order=mo.id, quantity=1, source_location=stock.id, dest_location=stock.id,
            )
        self.assertIn(mo.name, str(caught.exception))

    async def test_an_order_names_what_is_taken_apart(self):
        """Another product, or a lot the order did not produce, is refused while the order
        is named — the product used to be changeable, and the order silently dropped."""
        fx = await lot_tracked_production(self, suffix="UB7")
        mo = await produce(fx, 1, lot_name="FIN-UB7")
        stock = fx["warehouse"].location_stock
        Unbuild = get_model("UnbuildOrder")
        unbuild = (await Unbuild.create(
            manufacturing_order=mo.id, quantity=1, source_location=stock.id, dest_location=stock.id,
        ))[0]
        with self.assertRaises(UserError):
            await unbuild.update(product=fx["comp"].id)
        stranger = await get_model("Lot").create(name="FIN-UB7-X", product=fx["finished"].id, lot_type="Lot")
        with self.assertRaises(UserError):
            await unbuild.update(lot=stranger.id)

    async def test_the_lot_picker_offers_the_orders_lots(self):
        from fullfinity.engine.context import name_search_ctx

        fx = await lot_tracked_production(self, suffix="UB8")
        mo = await produce(fx, 1, lot_name="FIN-UB8")
        await get_model("Lot").create(name="FIN-UB8-OTHER", product=fx["finished"].id, lot_type="Lot")
        token = name_search_ctx.set({"produced_by_order": mo.id})
        try:
            offered = await get_model("Lot").name_search(term="FIN-UB8", limit=20)
        finally:
            name_search_ctx.reset(token)
        self.assertEqual([lot.name for lot in offered], ["FIN-UB8"])


class TestUnbuildQuantities(TestCase):

    async def _fixture(self, suffix, bom_uom=None, bom_qty=1.0):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        currency = await get_model("Currency").filter(name="USD").first()
        company = await get_model("Company").create(name=f"Unbuild Co {suffix}", currency=currency)
        warehouse = await get_model("Warehouse").create(name=f"Unbuild WH {suffix}", code=f"U{suffix}", company=company)
        await warehouse.fetch_related("location_stock")
        finished = await Product.create(name=f"Unbuild Finished {suffix}", track_inventory=True, company=company)
        comp = await Product.create(name=f"Unbuild Component {suffix}", track_inventory=True, company=company)
        scrap = await Product.create(name=f"Unbuild Offcut {suffix}", track_inventory=True, company=company)
        finished_v = await ProductVariant.filter(product=finished.id).first()
        comp_v = await ProductVariant.filter(product=comp.id).first()
        scrap_v = await ProductVariant.filter(product=scrap.id).first()
        bom_vals = {"product": finished.id, "quantity": bom_qty}
        if bom_uom:
            bom_vals["uom"] = bom_uom.id
        bom = await get_model("Bom").create(**bom_vals)
        await get_model("BomLine").create(bom=bom.id, component_variant=comp_v.id, quantity=24.0)
        await get_model("BomLine").create(bom=bom.id, component_variant=scrap_v.id, quantity=1.0, is_byproduct=True)
        await get_model("StockLevel").update_quantity(
            product_variant=finished_v, location=warehouse.location_stock, quantity_change=10)
        unbuild = await get_model("UnbuildOrder").create(
            product=finished.id, product_variant=finished_v.id, bom=bom.id, quantity=2,
            source_location=warehouse.location_stock.id, dest_location=warehouse.location_stock.id,
        )
        return warehouse.location_stock, comp_v, scrap_v, unbuild

    async def _on_hand(self, variant, location):
        return await get_model("StockLevel").filter(
            product_variant=variant.id, location=location.id).sum("quantity") or 0

    async def test_by_products_are_not_recovered(self):
        stock, comp_v, scrap_v, unbuild = await self._fixture("BP")
        await unbuild.action_unbuild()
        self.assertAlmostEqual(await self._on_hand(comp_v, stock), 48.0)
        self.assertAlmostEqual(await self._on_hand(scrap_v, stock), 0.0)

    async def test_bill_written_in_dozens(self):
        dozen = await get_model("UoM").filter(name="Dozens").first()
        if not dozen:
            self.skipTest("no Dozens unit seeded")
        # 1 dozen finished needs 24 components → unbuilding 2 units gives back 4.
        stock, comp_v, _scrap_v, unbuild = await self._fixture("DZ", bom_uom=dozen)
        await unbuild.action_unbuild()
        self.assertAlmostEqual(await self._on_hand(comp_v, stock), 4.0)

    async def test_a_done_order_opens_an_unbuild_of_what_is_left(self):
        """The Unbuild button names the order; the order names the rest — product, bill,
        lot and the quantity still to take apart, less earlier unbuilds."""
        fx = await lot_tracked_production(self, suffix="UB8")
        mo = await produce(fx, 3, lot_name="FIN-UB8")
        stock = fx["warehouse"].location_stock
        Unbuild = get_model("UnbuildOrder")

        result = await mo.action_unbuild()
        self.assertEqual(result["record_id"], "new")
        self.assertEqual(result["ctx"]["default_manufacturing_order"], mo.id)

        # The form the button opens: naming the order proposes all 3.
        draft = await Unbuild.new({"source_location": stock.id, "dest_location": stock.id})
        draft.manufacturing_order = mo
        draft, _changed = await draft.trigger_ui_effects("manufacturing_order")
        self.assertAlmostEqual(draft.quantity, 3.0)
        self.assertEqual(draft.lot.name, "FIN-UB8")

        first = (await Unbuild.create(
            manufacturing_order=mo.id, quantity=1, source_location=stock.id, dest_location=stock.id,
        ))[0]
        await first.action_unbuild()
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).get()
        self.assertEqual(mo.unbuild_count, 1)

        # Named by the order alone, an unbuild proposes what is left: 2.
        second = (await Unbuild.create(
            manufacturing_order=mo.id, source_location=stock.id, dest_location=stock.id,
        ))[0]
        self.assertAlmostEqual(second.quantity, 2.0)
        await second.action_unbuild()

        with self.assertRaises(UserError) as caught:
            await mo.action_unbuild()
        self.assertIn(mo.name, str(caught.exception))

    async def test_only_a_done_order_can_be_unbuilt(self):
        fx = await lot_tracked_production(self, suffix="UB9")
        mo = await get_model("ManufacturingOrder").create(
            product_variant=fx["finished_v"].id, bom=fx["bom"].id, quantity=1,
            warehouse=fx["warehouse"].id, currency=fx["currency"].id,
        )
        await mo.action_confirm()
        with self.assertRaises(UserError):
            await mo.action_unbuild()
