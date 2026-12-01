# SPDX-License-Identifier: Apache-2.0
"""
Tests for ManufacturingOrder.action_scrap method.

Tests:
- action_scrap creates a ScrapOrder linked to the MO
- action_scrap validates state (Confirmed, In Progress or Done)
- a done order scraps its output, from where it sits, and offers no components

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module mrp -k "test_mo_scrap"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestManufacturingOrderScrap(TestCase):
    """Test ManufacturingOrder.action_scrap method."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Product = get_model("Product")
        Warehouse = get_model("Warehouse")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        cls.warehouse = await Warehouse.filter().first()
        if not cls.warehouse:
            return

        # Create finished product
        cls.finished = await Product.create(
            name="Scrap Test Finished",
            track_inventory=True,
        )
        cls.finished_variant = await get_model("ProductVariant").filter(product=cls.finished.id).first()

        # Create component
        cls.component = await Product.create(
            name="Scrap Test Component",
            track_inventory=True,
        )
        cls.component_variant = await get_model("ProductVariant").filter(product=cls.component.id).first()

        if not cls.finished_variant or not cls.component_variant:
            return

        # Create BOM (must be Normal type for manufacturing orders)
        cls.bom = await Bom.create(
            product=cls.finished.id,
            quantity=1,
        )
        await BomLine.create(
            bom=cls.bom.id,
            component_variant=cls.component_variant.id,
            quantity=2,
        )

        # Seed component stock so an MO can actually be produced to Done (the
        # produce flow reserves components from the warehouse stock location).
        await cls.warehouse.fetch_related("location_stock")
        await get_model("StockLevel").create(
            product_variant=cls.component_variant,
            location=cls.warehouse.location_stock,
            quantity=100,
        )

    async def _create_mo(self, quantity=1, **kwargs):
        """Helper to create a manufacturing order."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        if not self.warehouse or not self.finished_variant:
            return None

        return await ManufacturingOrder.create(
            product_variant=self.finished_variant.id,
            bom=self.bom.id,
            quantity=quantity,
            warehouse=self.warehouse.id,
            **kwargs,
        )

    async def test_scrap_draft_raises(self):
        """Cannot scrap from Draft state."""
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        with self.assertRaises(UserError):
            await mo.action_scrap()

    async def _stock(self):
        await self.warehouse.fetch_related("location_stock")
        return self.warehouse.location_stock

    async def test_scrap_confirmed_opens_a_new_scrap_on_the_component_shelf(self):
        """Scrap opens an UNSAVED scrap for the order, taking stock from where its
        components sit — not from Production, which holds nothing until the run is
        produced, so a scrap from there could never be validated."""
        ScrapOrder = get_model("ScrapOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")
        await mo.action_confirm()

        result = await mo.action_scrap()
        self.assertEqual(result["record_id"], "new")
        self.assertEqual(result["ctx"]["default_manufacturing_order"], mo.id)
        self.assertEqual(result["ctx"]["default_source_location"], (await self._stock()).id)
        self.assertIsNone(await ScrapOrder.filter(manufacturing_order=mo.id).first())

    async def test_scrap_in_progress_opens_a_new_scrap(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")
        await mo.action_confirm()
        await mo.action_start()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "In Progress")

        result = await mo.action_scrap()
        self.assertEqual(result["ctx"]["default_manufacturing_order"], mo.id)

    async def test_a_damaged_component_scrapped_from_the_order_validates(self):
        """The whole point of the button: a component broken mid-run leaves stock."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")
        await mo.action_confirm()
        stock = await self._stock()
        before = await StockLevel.filter(
            product_variant=self.component_variant.id, location=stock.id).sum("quantity")

        # On the form, picking the order points the scrap at where its components sit…
        draft = await ScrapOrder.new({"product_variant": self.component_variant.id})
        draft.manufacturing_order = mo
        draft, _changed = await draft.trigger_ui_effects("manufacturing_order")
        self.assertEqual(draft.source_location.id, stock.id)
        # …and through the API, naming the order alone does the same.
        scrap = (await ScrapOrder.create(
            manufacturing_order=mo.id, product_variant=self.component_variant.id, quantity=1,
        ))[0]
        self.assertEqual(scrap.source_location_id, stock.id)
        await scrap.action_validate()

        after = await StockLevel.filter(
            product_variant=self.component_variant.id, location=stock.id).sum("quantity")
        self.assertAlmostEqual(before - after, 1.0)
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).get()
        self.assertEqual(mo.scrap_count, 1)

    async def _done_mo(self, quantity=2):
        mo = await self._create_mo(quantity=quantity)
        if not mo:
            self.skipTest("no manufacturing order fixture")
        await mo.action_confirm()
        await mo.action_start()
        # ProduceWizard is transient: instantiate it in memory, as the form does.
        wizard = await get_model("ProduceWizard").new(
            {"manufacturing_order": mo.id, "quantity": mo.quantity}
        )
        await wizard.action_produce()
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).get()
        self.assertEqual(mo.state, "Done")
        return mo

    async def test_scrap_from_a_done_order_takes_its_output_from_stock(self):
        """A done order's components are consumed, so what is left to scrap is what it made,
        where that now sits. Scrap used to be refused outright once the order was done."""
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")
        mo = await self._done_mo()
        output = await mo.output_location()
        self.assertIsNotNone(output)

        result = await mo.action_scrap()
        self.assertEqual(result["record_id"], "new")
        self.assertEqual(result["ctx"]["default_manufacturing_order"], mo.id)
        self.assertEqual(result["ctx"]["default_product_variant"], self.finished_variant.id)
        self.assertEqual(result["ctx"]["default_source_location"], output.id)

        before = await StockLevel.filter(
            product_variant=self.finished_variant.id, location=output.id).sum("quantity")
        # Naming the order alone, through the API, lands on the same shelf.
        scrap = (await ScrapOrder.create(
            manufacturing_order=mo.id, product_variant=self.finished_variant.id, quantity=1,
        ))[0]
        self.assertEqual(scrap.source_location_id, output.id)
        await scrap.action_validate()
        after = await StockLevel.filter(
            product_variant=self.finished_variant.id, location=output.id).sum("quantity")
        self.assertAlmostEqual(before - after, 1.0)

    async def test_a_done_order_offers_only_what_it_made_to_scrap(self):
        """Its components were used up by the run: the picker stops offering them, and a
        scrap of one against the order is refused."""
        from fullfinity.engine.context import name_search_ctx

        mo = await self._done_mo()
        token = name_search_ctx.set({"order_materials": mo.id})
        try:
            offered = await get_model("ProductVariant").name_search(term="Scrap Test", limit=20)
        finally:
            name_search_ctx.reset(token)
        offered_ids = {v.id for v in offered}
        self.assertIn(self.finished_variant.id, offered_ids)
        self.assertNotIn(self.component_variant.id, offered_ids)

        with self.assertRaises(UserError) as caught:
            await get_model("ScrapOrder").create(
                manufacturing_order=mo.id, product_variant=self.component_variant.id, quantity=1,
            )
        self.assertIn("by-products", str(caught.exception))

    async def test_scrap_cancelled_raises(self):
        """Cannot scrap from Cancelled state."""
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        await mo.action_cancel()

        with self.assertRaises(UserError):
            await mo.action_scrap()

    async def test_a_scrap_of_an_unrelated_product_is_refused_against_the_order(self):
        """Linked to an order, a scrap is of something it makes or uses — the picker used to
        offer every stocked product, and the save accepted any of them."""
        ScrapOrder = get_model("ScrapOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")
        await mo.action_confirm()
        stranger = await get_model("Product").create(name="Scrap Test Stranger", track_inventory=True)
        stranger_variant = await get_model("ProductVariant").filter(product=stranger.id).first()
        stock = await self._stock()
        with self.assertRaises(UserError):
            await ScrapOrder.create(
                product_variant=stranger_variant.id, manufacturing_order=mo.id, quantity=1,
                source_location=stock.id,
            )

        from fullfinity.engine.context import name_search_ctx

        token = name_search_ctx.set({"order_materials": mo.id})
        try:
            offered = await get_model("ProductVariant").name_search(term="Scrap Test", limit=20)
        finally:
            name_search_ctx.reset(token)
        offered_ids = {v.id for v in offered}
        self.assertIn(self.component_variant.id, offered_ids)
        self.assertIn(self.finished_variant.id, offered_ids)
        self.assertNotIn(stranger_variant.id, offered_ids)

    async def test_a_component_the_order_holds_can_be_scrapped_from_it(self):
        """The order reserved the only two units of a component; one breaks. The scrap used to
        be refused as 'reserved for other documents' — the document being the order itself."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ScrapOrder = get_model("ScrapOrder")
        StockLevel = get_model("StockLevel")
        if not self.warehouse:
            self.skipTest("no warehouse fixture")
        finished = await Product.create(name="Scrap Held Finished", track_inventory=True)
        finished_v = await ProductVariant.filter(product=finished.id).first()
        part = await Product.create(name="Scrap Held Part", track_inventory=True)
        part_v = await ProductVariant.filter(product=part.id).first()
        bom = await get_model("Bom").create(product=finished.id, quantity=1)
        await get_model("BomLine").create(bom=bom.id, component_variant=part_v.id, quantity=2)
        stock = await self._stock()
        await StockLevel.create(product_variant=part_v, location=stock, quantity=2)

        mo = await get_model("ManufacturingOrder").create(
            product_variant=finished_v.id, bom=bom.id, quantity=1, warehouse=self.warehouse.id,
        )
        await mo.action_confirm()
        level = await StockLevel.filter(product_variant=part_v.id, location=stock.id).first()
        await level.compute_reserved_quantity()
        self.assertAlmostEqual(level.reserved_quantity, 2.0)  # the order holds both

        scrap = (await ScrapOrder.create(
            manufacturing_order=mo.id, product_variant=part_v.id, quantity=1,
        ))[0]
        self.assertEqual(scrap.source_location_id, stock.id)
        await scrap.action_validate()
        self.assertAlmostEqual(
            await StockLevel.filter(product_variant=part_v.id, location=stock.id).sum("quantity"), 1.0
        )
