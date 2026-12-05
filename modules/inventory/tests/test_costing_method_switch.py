# SPDX-License-Identifier: Apache-2.0
"""Costing method: pool maintenance, and changing the method on a category with stock.

The cost pool (`CostLayer.remaining_qty`) records which receipts are still on hand. That
is a fact about the STOCK, so it is maintained for every costing method — it used to be
depleted only under FIFO, which left it equal to total-ever-received under Standard and
Average and made a later switch to FIFO draw cost from receipts that were long gone.

Changing the method on a category that holds stock therefore goes through
`CostingMethodWizard`, which re-bases each pool at its current value and posts the
difference. A bare write of the field is refused.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_costing_method_switch
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class CostingHarness(TestCase):
    """Build a category / product / stock, and read the ledger back."""

    async def _category(self, name, method):
        return await get_model("ProductCategory").create(name=name, costing_method=method)

    async def _product(self, name, category, cost_price=0.0):
        Product = get_model("Product")
        product = await Product.create(
            name=name, track_inventory=True, category=category, cost_price=cost_price
        )
        variant = await get_model("ProductVariant").filter(product=product).first()
        return product, variant

    async def _warehouse(self, code):
        return await get_model("Warehouse").create(name=f"Costing WH {code}", code=code)

    async def _location(self, name, warehouse=None, location_type="Storage"):
        """A storage location, warehouse-backed when a company matters.

        A location no warehouse owns leaves its cost layers with no company, which is a
        real (if odd) state — the wizard shows those against the acting company. Tests that
        care about the company path pass a warehouse.
        """
        return await get_model("Location").create(
            name=name, location_type=location_type, warehouse=warehouse
        )

    async def _two_variant_product(self, name, category):
        """A product with two real variants.

        `ProductVariant.create` on an attribute-less product resolves to the single variant
        that already exists rather than making a second one, so the variants have to come
        from an attribute — which is also the only way a product genuinely has two.
        """
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        AttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        product = await Product.create(
            name=name, track_inventory=True, category=category, has_variants=True
        )
        attribute = await ProductAttribute.create(
            name=f"{name} Grade", display_type="Radio", default_create_variant="Always"
        )
        low = await ProductAttributeValue.create(attribute=attribute, name="Low")
        high = await ProductAttributeValue.create(attribute=attribute, name="High")

        line = await AttributeLine.create(product=product, attribute=attribute)
        # has_variants is on, so linking the values builds the variants
        await line.update(value_ids=[["link", low.id], ["link", high.id]])

        product = await Product.filter(id=product.id).first()
        variants = await ProductVariant.filter(product=product).order_by("id ASC").all()
        self.assertEqual(len(variants), 2, "fixture must have two distinct variants")
        return product, variants

    async def _receive(self, variant, location, qty, unit_cost, origin="in"):
        await get_model("TransferMove").record(
            product_variant=variant, quantity=qty, dest_location=location,
            move_type="Receipt", unit_cost=unit_cost, origin=origin,
        )

    async def _deliver(self, variant, location, qty, origin="out"):
        await get_model("TransferMove").record(
            product_variant=variant, quantity=qty, source_location=location,
            move_type="Delivery", origin=origin,
        )

    async def _pool(self, variant):
        """(open quantity, netted book value) — what `CostLayer.pool_state` reports."""
        return await get_model("CostLayer").pool_state(variant)

    async def _open_layers(self, variant):
        return (
            await get_model("CostLayer")
            .filter(product_variant=variant, remaining_qty__gt=0)
            .order_by("valuation_date ASC", "id ASC")
            .all()
        )


class PoolMaintenanceTest(CostingHarness):
    """`remaining_qty` tracks what is on hand, whatever the costing method."""

    async def test_average_depletes_the_pool(self):
        category = await self._category("Pool AVCO", "Average")
        _product, variant = await self._product("Pool AVCO Widget", category)
        location = await self._location("Pool AVCO Stock")

        await self._receive(variant, location, 10, 5.0)
        await self._deliver(variant, location, 4)

        pool_qty, _book = await self._pool(variant)
        self.assertAlmostEqual(pool_qty, 6.0, places=3)

    async def test_standard_depletes_the_pool(self):
        category = await self._category("Pool STD", "Standard")
        _product, variant = await self._product("Pool STD Widget", category, cost_price=8.0)
        location = await self._location("Pool STD Stock")

        await self._receive(variant, location, 10, 8.0)
        await self._deliver(variant, location, 3)

        pool_qty, _book = await self._pool(variant)
        self.assertAlmostEqual(pool_qty, 7.0, places=3)

    async def test_fifo_still_consumes_oldest_first(self):
        """The FIFO valuation itself is unchanged — the oldest receipt goes out first."""
        category = await self._category("Pool FIFO", "FIFO")
        _product, variant = await self._product("Pool FIFO Widget", category)
        location = await self._location("Pool FIFO Stock")

        await self._receive(variant, location, 10, 5.0, origin="fifo-r1")
        await self._receive(variant, location, 10, 9.0, origin="fifo-r2")
        await self._deliver(variant, location, 12)

        # 10 @ 5 + 2 @ 9 = 68 went out; 8 @ 9 = 72 remains.
        pool_qty, book = await self._pool(variant)
        self.assertAlmostEqual(pool_qty, 8.0, places=3)
        self.assertAlmostEqual(book, 72.0, places=2)

    async def test_depletion_persists_across_moves(self):
        """A second issue must not re-consume what the first already took.

        Asserted against the DATABASE as well as the ORM: the pool is read back by other
        workers and later requests, so an in-memory decrement that never reached the column
        would look correct here and be wrong everywhere else.
        """
        from fullfinity.engine.base import Model
        from fullfinity.engine.context import env_ctx

        CostLayer = get_model("CostLayer")
        category = await self._category("Pool Persist", "FIFO")
        _product, variant = await self._product("Pool Persist Widget", category)
        location = await self._location("Pool Persist Stock")

        await self._receive(variant, location, 10, 4.0, origin="pp-r1")
        await self._receive(variant, location, 10, 6.0, origin="pp-r2")
        await self._deliver(variant, location, 10, origin="pp-out1")

        # Read the COLUMN, not the ORM: a write buffered in the session's dirty cache
        # would satisfy every ORM read here and still be missing for the next worker.
        # `flush` is what a request commit does, so settle it first and then look.
        await Model.flush("CostLayer")
        stored = await env_ctx.get().conn.fetchval(
            "SELECT COALESCE(SUM(remaining_qty), 0) FROM costlayer "
            "WHERE product_variant_id = $1",
            variant.id,
        )
        self.assertAlmostEqual(float(stored), 10.0, places=3)

        # The first receipt is spent, so this one comes out of the second at 6.00.
        await self._deliver(variant, location, 5, origin="pp-out2")
        issue = (
            await CostLayer.filter(product_variant=variant, quantity__lt=0)
            .order_by("id DESC")
            .first()
        )
        self.assertAlmostEqual(float(issue.unit_cost), 6.0, places=2)

    async def test_internal_move_does_not_revalue_stock(self):
        """An internal move relocates stock; the GL posts nothing for one, so the
        subledger must not change value either."""
        category = await self._category("Pool Internal", "FIFO")
        _product, variant = await self._product("Pool Internal Widget", category)
        source = await self._location("Pool Internal A")
        dest = await self._location("Pool Internal B")

        await self._receive(variant, source, 10, 4.0, origin="int-r1")
        await self._receive(variant, source, 10, 12.0, origin="int-r2")
        _qty_before, book_before = await self._pool(variant)

        await get_model("TransferMove").record(
            product_variant=variant, quantity=15,
            source_location=source, dest_location=dest,
            move_type="Internal", origin="int-move",
        )

        qty_after, book_after = await self._pool(variant)
        self.assertAlmostEqual(qty_after, 20.0, places=3)
        self.assertAlmostEqual(book_after, book_before, places=2)

    async def test_outgoing_cost_follows_the_moving_variant(self):
        """Average valued every issue at the product's FIRST variant's cost, whatever
        actually moved — the product-level resolution answers for whichever variant sorts
        first, and a multi-variant product's variants are received at different prices."""
        CostLayer = get_model("CostLayer")

        category = await self._category("Pool Variants", "Average")
        product, variants = await self._two_variant_product("Pool Variant Widget", category)
        first, second = variants[0], variants[1]
        location = await self._location("Pool Variant Stock")

        await self._receive(first, location, 10, 3.0, origin="var-a")
        await self._receive(second, location, 10, 21.0, origin="var-b")
        await self._deliver(second, location, 2, origin="var-out")

        issue = (
            await CostLayer.filter(product_variant=second, quantity__lt=0)
            .order_by("id DESC")
            .first()
        )
        self.assertAlmostEqual(float(issue.unit_cost), 21.0, places=2)


class CostingMethodGuardTest(CostingHarness):
    """The field refuses a bare write once there is stock to re-value."""

    async def test_bare_change_refused_when_stock_on_hand(self):
        category = await self._category("Guard Cat", "Average")
        _product, variant = await self._product("Guard Widget", category)
        location = await self._location("Guard Stock")
        await self._receive(variant, location, 5, 6.0)

        with self.assertRaises(UserError):
            await category.update(costing_method="FIFO")

        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "Average")

    async def test_form_locks_the_method_while_stock_is_held(self):
        """The form draws the method read-only from the same answer the write guard gives,
        so the user is not offered a choice the save then refuses."""
        held = await self._category("Lock Held Cat", "Average")
        _product, variant = await self._product("Lock Held Widget", held)
        await self._receive(variant, await self._location("Lock Held Stock"), 5, 6.0)
        empty = await self._category("Lock Empty Cat", "Average")

        categories = await get_model("ProductCategory").filter(id__in=[held.id, empty.id]).all()
        by_id = {c.id: c.holds_stock for c in categories}
        self.assertTrue(by_id[held.id])
        self.assertFalse(by_id[empty.id])

    async def test_change_allowed_when_nothing_on_hand(self):
        """Setting the method before a category is used is the normal case."""
        category = await self._category("Guard Empty Cat", "Standard")
        await self._product("Guard Empty Widget", category)

        await category.update(costing_method="FIFO")
        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "FIFO")

    async def test_change_allowed_once_stock_is_gone(self):
        category = await self._category("Guard Drained Cat", "Average")
        _product, variant = await self._product("Guard Drained Widget", category)
        location = await self._location("Guard Drained Stock")
        await self._receive(variant, location, 5, 6.0)
        await self._deliver(variant, location, 5)

        await category.update(costing_method="FIFO")
        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "FIFO")


class CostingMethodWizardTest(CostingHarness):
    """The switch: re-base each pool, post the difference, then change the method."""

    async def _wizard(self, category, new_method):
        Wizard = get_model("CostingMethodWizard")
        instance = await Wizard.new({}, True, ctx={"active_id": category.id})
        instance.new_method = new_method
        await instance.on_new_method_change()
        return instance

    async def test_average_to_fifo_preserves_value(self):
        category = await self._category("Switch AVCO", "Average")
        _product, variant = await self._product("Switch AVCO Widget", category)
        warehouse = await self._warehouse("CAVC")
        location = await self._location("Switch AVCO Stock", warehouse=warehouse)

        await self._receive(variant, location, 10, 5.0, origin="sw-r1")
        await self._receive(variant, location, 10, 9.0, origin="sw-r2")
        await self._deliver(variant, location, 5, origin="sw-out")
        _qty_before, book_before = await self._pool(variant)

        wizard = await self._wizard(category, "FIFO")
        self.assertAlmostEqual(float(wizard.revaluation), 0.0, places=2)
        await wizard.action_confirm()

        qty_after, book_after = await self._pool(variant)
        self.assertAlmostEqual(qty_after, 15.0, places=3)
        self.assertAlmostEqual(book_after, book_before, places=2)

        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "FIFO")

    async def test_inventory_manager_can_apply_the_switch(self):
        """Cost layers grant write to no group; re-basing them is the system's bookkeeping for
        a change the manager is allowed to make, so Apply must not be refused for the user."""
        category = await self._category("Switch Role Cat", "Standard")
        _product, variant = await self._product("Switch Role Widget", category, cost_price=4.0)
        location = await self._location("Switch Role Stock", warehouse=await self._warehouse("CSRL"))
        await self._receive(variant, location, 10, 4.0, origin="sw-role")

        wizard = await self._wizard(category, "Average")
        async with self.act_as_role("inventory_manager_group"):
            await wizard.action_confirm()

        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "Average")

    async def test_switch_to_fifo_rebases_the_pool_to_on_hand(self):
        """The headline case: after the switch, FIFO draws on what is on hand — at the
        value it was carried at — not on every receipt the product ever had."""
        category = await self._category("Switch Rebase", "Average")
        _product, variant = await self._product("Switch Rebase Widget", category)
        location = await self._location("Switch Rebase Stock")

        await self._receive(variant, location, 10, 5.0, origin="rb-r1")
        await self._deliver(variant, location, 8, origin="rb-out")

        wizard = await self._wizard(category, "FIFO")
        await wizard.action_confirm()

        # One layer, holding exactly the two units still on the shelf.
        layers = await self._open_layers(variant)
        self.assertEqual(len(layers), 1)
        self.assertAlmostEqual(float(layers[0].remaining_qty), 2.0, places=3)
        self.assertAlmostEqual(float(layers[0].unit_cost), 5.0, places=2)

        # And the next unit out costs what that stock is carried at, not the price of the
        # first receipt of a pool that was never depleted.
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertAlmostEqual(float(await variant.get_cost_price()), 5.0, places=2)

    async def test_switch_to_standard_revalues(self):
        category = await self._category("Switch Std", "Average")
        _product, variant = await self._product(
            "Switch Std Widget", category, cost_price=4.0
        )
        warehouse = await self._warehouse("CSTD")
        location = await self._location("Switch Std Stock", warehouse=warehouse)

        await self._receive(variant, location, 10, 7.0, origin="std-r1")
        _qty_before, book_before = await self._pool(variant)
        self.assertAlmostEqual(book_before, 70.0, places=2)

        wizard = await self._wizard(category, "Standard")
        # 10 units carried at 70.00, restated to the standard cost of 4.00 → a 30.00 loss.
        self.assertAlmostEqual(float(wizard.revaluation), -30.0, places=2)
        await wizard.action_confirm()

        qty_after, book_after = await self._pool(variant)
        self.assertAlmostEqual(qty_after, 10.0, places=3)
        self.assertAlmostEqual(book_after, 40.0, places=2)

    async def test_switch_to_standard_refused_without_a_cost(self):
        """Standard carries stock at the cost set on the product — applying it to a
        product that has none would write the stock off entirely."""
        category = await self._category("Switch NoCost", "Average")
        _product, variant = await self._product("Switch NoCost Widget", category)
        location = await self._location("Switch NoCost Stock")
        await self._receive(variant, location, 4, 11.0)

        wizard = await self._wizard(category, "Standard")
        self.assertTrue(wizard.missing_standard_cost)
        with self.assertRaises(UserError):
            await wizard.action_confirm()

        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "Average")

    async def test_switching_to_the_same_method_is_refused(self):
        category = await self._category("Switch Same", "FIFO")
        _product, variant = await self._product("Switch Same Widget", category)
        location = await self._location("Switch Same Stock")
        await self._receive(variant, location, 2, 3.0)

        wizard = await self._wizard(category, "FIFO")
        with self.assertRaises(UserError):
            await wizard.action_confirm()

    async def test_empty_category_switches_with_no_revaluation(self):
        category = await self._category("Switch Empty", "Standard")
        await self._product("Switch Empty Widget", category, cost_price=2.0)

        wizard = await self._wizard(category, "Average")
        result = await wizard.action_confirm()
        self.assertEqual(result["type"], "close")

        category = await get_model("ProductCategory").filter(id=category.id).first()
        self.assertEqual(category.costing_method, "Average")

    async def test_effective_date_dates_the_rebase_layers(self):
        category = await self._category("Switch Dated", "Average")
        _product, variant = await self._product("Switch Dated Widget", category)
        location = await self._location("Switch Dated Stock")
        await self._receive(variant, location, 6, 2.0)

        wizard = await self._wizard(category, "FIFO")
        wizard.effective_date = date(2030, 1, 15)
        await wizard.action_confirm()

        layers = await self._open_layers(variant)
        self.assertEqual(len(layers), 1)
        self.assertEqual(layers[0].valuation_date.date(), date(2030, 1, 15))

    async def test_issue_before_any_layer_is_not_rebased_back_into_stock(self):
        """Stock issued before any layer existed leaves a negative layer in the netted
        ledger with nothing on hand behind it. A switch restates what the stock on hand is
        CARRIED at — its open layers — so that old issue's value is neither put back into
        stock nor spread over the units still on the shelf."""
        category = await self._category("Switch PreLayer", "Standard")
        _product, variant = await self._product("Switch PreLayer Widget", category, cost_price=10.0)
        warehouse = await self._warehouse("CPRE")
        front = await self._location("Switch PreLayer Front", warehouse=warehouse)
        back = await self._location("Switch PreLayer Back", warehouse=warehouse)

        # 4 on the front shelf from before any layer (an opening balance with no cost
        # history) go out at the standard — a -40.00 layer — then 6 come into the back.
        await get_model("StockLevel").create(product_variant=variant, location=front, quantity=4)
        await self._deliver(variant, front, 4, origin="pre-out")
        await self._receive(variant, back, 6, 10.0, origin="pre-in")
        qty, ledger = await self._pool(variant)
        self.assertAlmostEqual(qty, 6.0, places=3)
        self.assertAlmostEqual(ledger, 20.0, places=2)

        # To FIFO: value-preserving — the six units stay at 10.00, not 20.00 / 6.
        wizard = await self._wizard(category, "FIFO")
        self.assertAlmostEqual(float(wizard.value_before), 60.0, places=2)
        self.assertAlmostEqual(float(wizard.value_after), 60.0, places=2)
        self.assertAlmostEqual(float(wizard.revaluation), 0.0, places=2)
        await wizard.action_confirm()
        layers = await self._open_layers(variant)
        self.assertEqual([(l.location_id, l.remaining_qty, l.remaining_value) for l in layers],
                         [(back.id, 6.0, 60.0)])
        self.assertAlmostEqual(float(layers[0].unit_cost), 10.0, places=4)
        self.assertEqual(await self._pool(variant), (6.0, 20.0))

        # Back to Standard at 10.00: the stock is already at standard, so nothing is
        # revalued — re-basing the netted 20.00 would have put the old issue's 40.00 back.
        wizard = await self._wizard(category, "Standard")
        self.assertAlmostEqual(float(wizard.revaluation), 0.0, places=2)
        await wizard.action_confirm()
        layers = await self._open_layers(variant)
        self.assertEqual([(l.location_id, l.remaining_qty, l.remaining_value) for l in layers],
                         [(back.id, 6.0, 60.0)])
        self.assertEqual(await self._pool(variant), (6.0, 20.0))

        # And each location's ledger still equals what its open layers carry: the back
        # holds 60.00, the front still owes the 40.00 its issue took.
        CostLayer = get_model("CostLayer")
        for location, expected in ((back, 60.0), (front, -40.0)):
            rows = await CostLayer.filter(product_variant=variant, location=location).values_list(
                "total_cost", flat=True).all()
            self.assertAlmostEqual(round(sum(float(v) for v in rows), 2), expected, places=2)


class CostFieldChoiceTest(CostingHarness):
    """The product form shows the editable seed while it IS the cost, and the derived cost
    once receipts take over — whatever seed was (or was not) typed."""

    async def test_received_without_a_seed_shows_the_derived_cost(self):
        category = await self._category("Choice AVCO", "Average")
        product, variant = await self._product("Choice Widget", category)
        location = await self._location("Choice Stock")

        product = await get_model("Product").filter(id=product.id).first()
        self.assertFalse(product.cost_from_receipts, "nothing received yet: the seed is the cost")

        await self._receive(variant, location, 4, 10.0)

        product = await get_model("Product").filter(id=product.id).first()
        self.assertTrue(product.cost_from_receipts)
        self.assertAlmostEqual(float(product.current_cost), 10.0, places=2)
        variant = await get_model("ProductVariant").filter(id=variant.id).first()
        self.assertTrue(variant.cost_from_receipts)
        self.assertAlmostEqual(float(variant.current_cost), 10.0, places=2)

    async def test_standard_always_shows_the_seed(self):
        category = await self._category("Choice STD", "Standard")
        product, variant = await self._product("Choice Std Widget", category, cost_price=3.0)
        await self._receive(variant, await self._location("Choice Std Stock"), 4, 10.0)

        product = await get_model("Product").filter(id=product.id).first()
        self.assertFalse(product.cost_from_receipts)


class StockLevelValueTest(CostingHarness):
    """Stock on hand is valued from the open cost layers at its location — the same pool the
    ledger values. The column it used to read was never written, so it was 0 everywhere."""

    async def test_on_hand_row_carries_the_received_cost(self):
        category = await self._category("Level AVCO", "Average")
        _product, variant = await self._product("Level Widget", category)
        location = await self._location("Level Stock")
        await self._receive(variant, location, 4, 10.0, origin="lvl-1")
        await self._receive(variant, location, 4, 20.0, origin="lvl-2")

        level = await get_model("StockLevel").filter(product_variant=variant, location=location).first()
        self.assertAlmostEqual(float(level.unit_cost), 15.0, places=2)
        self.assertAlmostEqual(float(level.total_value), 120.0, places=2)
