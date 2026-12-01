# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import child_of, get_model


class TestLocation(TestCase):
    """Test Location model."""

    async def test_create_location(self):
        """Test creating a location."""
        Location = get_model("Location")

        location = await Location.create(
            name="Stock Room A",
            location_type="Storage",
        )

        self.assertIsNotNone(location.id)
        self.assertEqual(location.name, "Stock Room A")
        self.assertEqual(location.location_type, "Storage")

    async def test_location_hierarchy(self):
        """Test location parent-child hierarchy."""
        Location = get_model("Location")

        parent = await Location.create(
            name="Warehouse Zone",
            location_type="Group",
        )

        child = await Location.create(
            name="Shelf A",
            location_type="Storage",
            parent=parent,
        )

        await child.fetch_related("parent")
        self.assertEqual(child.parent.id, parent.id)

    async def test_location_complete_name(self):
        """Test computed complete_name for nested locations."""
        Location = get_model("Location")

        parent = await Location.create(
            name="Zone A",
            location_type="Group",
        )

        child = await Location.create(
            name="Shelf 1",
            location_type="Storage",
            parent=parent,
        )

        # Reload to get computed field
        child = await Location.filter(id=child.id).first()
        self.assertIn("Zone A", child.complete_name)
        self.assertIn("Shelf 1", child.complete_name)

    async def test_location_type_types(self):
        """Test different location types."""
        Location = get_model("Location")

        storage = await Location.create(name="Storage Loc", location_type="Storage")
        supplier = await Location.create(name="Supplier Loc", location_type="Supplier")
        customer = await Location.create(name="Customer Loc", location_type="Customer")
        adjustment = await Location.create(name="Adjustment", location_type="Adjustment")
        group = await Location.create(name="Container", location_type="Group")

        self.assertTrue(storage.is_storage_location())
        self.assertFalse(supplier.is_storage_location())
        self.assertTrue(supplier.is_logical_location())
        self.assertTrue(customer.is_logical_location())
        self.assertTrue(adjustment.is_logical_location())
        self.assertFalse(group.is_storage_location())

    async def test_scrap_location(self):
        """Test scrap location flag."""
        Location = get_model("Location")

        scrap = await Location.create(
            name="Scrap",
            location_type="Disposal",
            is_scrap=True,
        )

        self.assertTrue(scrap.is_scrap)
        self.assertEqual(scrap.location_type, "Disposal")


class TestWarehouse(TestCase):
    """Test Warehouse model."""

    async def test_create_warehouse_auto_locations(self):
        """Test that creating a warehouse auto-creates default locations."""
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company")

        warehouse = await Warehouse.create(
            name="Main Warehouse",
            code="MAIN",
            company=company,
        )

        self.assertIsNotNone(warehouse.id)
        self.assertEqual(warehouse.name, "Main Warehouse")
        self.assertEqual(warehouse.code, "MAIN")

        # Check auto-created locations
        await warehouse.fetch_related("location_root", "location_stock")
        self.assertIsNotNone(warehouse.location_root)
        self.assertIsNotNone(warehouse.location_stock)
        self.assertEqual(warehouse.location_root.location_type, "Group")
        self.assertEqual(warehouse.location_stock.location_type, "Storage")

    async def test_warehouse_code_unique_per_company(self):
        """Test that warehouse code must be unique per company."""
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company 2")

        await Warehouse.create(
            name="Warehouse A",
            code="UNIQUE-WH",
            company=company,
        )

        with self.assertRaises(Exception):
            await Warehouse.create(
                name="Warehouse B",
                code="UNIQUE-WH",
                company=company,
            )

    async def test_switching_steps_creates_the_new_locations(self):
        """Raising a live warehouse to three steps adds Input/QC/Output/Packing.

        The step presets are normally changed on an EXISTING warehouse, where the
        location relations are unfetched — handing one of those to the new location as
        its parent used to fail the cycle guard and 500 the save.
        """
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Steps Co")
        warehouse = await Warehouse.create(name="Steps WH", code="STEPS", company=company)

        # Re-read PAST the identity map, so the location relations are genuinely
        # unfetched — exactly the state the record is in when the form posts an update.
        # A plain re-read returns the cached instance, whose relations are still resolved,
        # and never reproduces this.
        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await warehouse.update(reception_steps="Three-Step", delivery_steps="Three-Step")

        warehouse = await Warehouse.filter(id=warehouse.id).first()
        await warehouse.fetch_related(
            "location_root", "location_input", "location_quality",
            "location_output", "location_packing",
        )
        for name in ("location_input", "location_quality", "location_output", "location_packing"):
            location = getattr(warehouse, name)
            self.assertIsNotNone(location, f"{name} should have been created")
            self.assertEqual(location.parent_id, warehouse.location_root.id)


class TestMultiStepChainNavigation(TestCase):
    """A three-step delivery is three transfers; each must be able to reach the others."""

    async def setUp(self):
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")
        Product = get_model("Product")
        StockLevel = get_model("StockLevel")

        self.company = await Company.create(name="Chain Co")
        warehouse = await Warehouse.create(name="Chain WH", code="CHN", company=self.company)
        # Switch presets the way the form does — past the identity map, so the location
        # relations are unfetched exactly as they are on a posted update.
        warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await warehouse.update(delivery_steps="Three-Step")
        self.warehouse = await Warehouse.filter(id=warehouse.id).bypass_cache().first()
        await self.warehouse.fetch_related("location_stock")

        self.product = await Product.create(name="Chain Prod", track_inventory=True)
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.warehouse.location_stock, quantity_change=10
        )

    async def test_every_leg_is_created_with_both_locations(self):
        """The bug this guards: a leg with no destination confirms and reserves stock,
        then fails at Mark Done with the demand lines already readonly."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        customer = await Location.filter(location_type="Customer").first()
        delivery_tt = await TransferType.filter(code="CHN-OUT", warehouse=self.warehouse.id).first()
        transfer = await Transfer.create(
            transfer_type=delivery_tt, warehouse=self.warehouse,
            source_location=self.warehouse.location_stock, dest_location=customer,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=2)
        await transfer.action_confirm()

        legs = await Transfer.filter(warehouse=self.warehouse.id).all()
        self.assertGreater(len(legs), 1, "three-step delivery should raise chained transfers")
        for leg in legs:
            self.assertIsNotNone(leg.source_location_id, f"{leg.name} has no source location")
            self.assertIsNotNone(leg.dest_location_id, f"{leg.name} has no destination location")

    async def test_each_leg_can_reach_the_others(self):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        customer = await Location.filter(location_type="Customer").first()
        delivery_tt = await TransferType.filter(code="CHN-OUT", warehouse=self.warehouse.id).first()
        transfer = await Transfer.create(
            transfer_type=delivery_tt, warehouse=self.warehouse,
            source_location=self.warehouse.location_stock, dest_location=customer,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=2)
        await transfer.action_confirm()

        legs = await Transfer.filter(warehouse=self.warehouse.id).all()
        leg_ids = {leg.id for leg in legs}
        for leg in legs:
            reachable = set(await leg._chain_transfer_ids())
            self.assertEqual(
                reachable, leg_ids - {leg.id},
                f"{leg.name} should reach every other leg of the flow",
            )

    async def test_the_shipment_is_the_last_leg_and_waits_for_the_picks(self):
        """Pick → pack → ship, in that order.

        Built the other way round the customer-facing transfer was a DIRECT delivery
        (Stock → Customer) that was Ready on confirmation, so one click shipped the whole
        order before anything was picked.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        customer = await Location.filter(location_type="Customer").first()
        delivery_tt = await TransferType.filter(code="CHN-OUT", warehouse=self.warehouse.id).first()
        shipment = await Transfer.create(
            transfer_type=delivery_tt, warehouse=self.warehouse,
            source_location=self.warehouse.location_stock, dest_location=customer,
        )
        await TransferPlan.create(transfer=shipment, product_variant=self.variant, quantity=2)
        await shipment.action_confirm()

        shipment = await Transfer.filter(id=shipment.id).first()
        await shipment.fetch_related("source_location", "dest_location", "origin_transfer")

        # The shipment leaves from the END of the chain, not from stock, and waits.
        self.assertEqual(shipment.chain_state, "Pending")
        self.assertEqual(shipment.state, "Waiting")
        self.assertEqual(shipment.source_location.id, self.warehouse.location_output_id)
        self.assertEqual(shipment.dest_location.id, customer.id)
        self.assertIsNotNone(shipment.origin_transfer, "the shipment must follow the picks")

        # Exactly one leg is workable now: the pick out of stock.
        legs = await Transfer.filter(warehouse=self.warehouse.id).all()
        startable = [leg for leg in legs if leg.chain_state is None and leg.id != shipment.id]
        self.assertEqual(len(startable), 1, "only the first pick should be startable")
        pick = startable[0]
        await pick.fetch_related("source_location", "dest_location")
        self.assertEqual(pick.source_location.id, self.warehouse.location_stock_id)
        self.assertEqual(pick.dest_location.id, self.warehouse.location_packing_id)
        self.assertEqual(pick.state, "Ready", "the pick has the stock and should be workable")

    async def test_shipping_cannot_be_completed_before_the_picks(self):
        """The shipment holds no stock until the goods reach the end of the chain."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        TransferLine = get_model("TransferLine")
        Location = get_model("Location")

        customer = await Location.filter(location_type="Customer").first()
        delivery_tt = await TransferType.filter(code="CHN-OUT", warehouse=self.warehouse.id).first()
        shipment = await Transfer.create(
            transfer_type=delivery_tt, warehouse=self.warehouse,
            source_location=self.warehouse.location_stock, dest_location=customer,
        )
        await TransferPlan.create(transfer=shipment, product_variant=self.variant, quantity=2)
        await shipment.action_confirm()

        # Nothing is HELD against the shipment while the goods are still in stock. Its
        # lines exist — every unit that has to move is on the grid — but none of them
        # carries a reservation, which is what "holds stock" means.
        shipment_lines = await TransferLine.filter(transfer=shipment.id).all()
        self.assertEqual(
            sum(line.planned_qty or 0 for line in shipment_lines if line.reservation_id), 0,
            "the shipment must not hold stock that has not been picked yet",
        )

        shipment = await Transfer.filter(id=shipment.id).first()
        with self.assertRaises(Exception):
            await shipment.with_ctx(skip_validate_wizard=True).action_validate()

    async def _mark_done(self, transfer):
        """Pick everything the transfer holds and complete it."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await Transfer.filter(id=transfer.id).first()
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty)
        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def _on_hand(self, location_id):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(
            product_variant=self.variant.id, location=location_id
        ).sum("quantity") or 0.0

    async def test_three_step_delivery_walks_stock_hop_by_hop(self):
        """End to end: pick, pack, ship — with the stock landing in each location in turn.

        The whole flow, not just its shape: this is what nothing exercised, which is how a
        delivery chain built in the wrong order stayed green.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        customer = await Location.filter(location_type="Customer").first()
        delivery_tt = await TransferType.filter(code="CHN-OUT", warehouse=self.warehouse.id).first()
        shipment = await Transfer.create(
            transfer_type=delivery_tt, warehouse=self.warehouse,
            source_location=self.warehouse.location_stock, dest_location=customer,
        )
        await TransferPlan.create(transfer=shipment, product_variant=self.variant, quantity=2)
        await shipment.action_confirm()

        stock_id = self.warehouse.location_stock_id
        packing_id = self.warehouse.location_packing_id
        output_id = self.warehouse.location_output_id

        self.assertAlmostEqual(await self._on_hand(stock_id), 10.0, places=2)

        # 1. Pick: stock -> packing.
        legs = await Transfer.filter(warehouse=self.warehouse.id).all()
        pick = next(leg for leg in legs if leg.source_location_id == stock_id and leg.id != shipment.id)
        await self._mark_done(pick)
        self.assertAlmostEqual(await self._on_hand(stock_id), 8.0, places=2)
        self.assertAlmostEqual(await self._on_hand(packing_id), 2.0, places=2)

        # 2. Pack: packing -> output. Promoted by the pick completing.
        pack = await Transfer.filter(origin_transfer=pick.id).first()
        self.assertIsNotNone(pack, "completing the pick should release the pack leg")
        self.assertEqual(pack.chain_state, "Ready")
        await self._mark_done(pack)
        self.assertAlmostEqual(await self._on_hand(packing_id), 0.0, places=2)
        self.assertAlmostEqual(await self._on_hand(output_id), 2.0, places=2)

        # 3. Ship: output -> customer, only now workable.
        shipment = await Transfer.filter(id=shipment.id).first()
        self.assertEqual(shipment.chain_state, "Ready")
        shipment = await self._mark_done(shipment)
        self.assertEqual(shipment.state, "Done")
        self.assertAlmostEqual(await self._on_hand(output_id), 0.0, places=2)
        self.assertAlmostEqual(await self._on_hand(stock_id), 8.0, places=2)


class TestLocationParentPath(TestCase):
    """`Location` must keep its materialised id-path.

    `PickingBatch._is_location_in_zone` reads `location.parent_path` directly, so dropping
    `_parent_field` from Location does not fail a view gate or a schema gate — it fails at
    runtime, and only for a batch that actually sets a Zone. That is a narrow enough path
    to ship broken, which is exactly what happened once.
    """

    async def setUp(self):
        self.Location = get_model("Location")
        self.warehouse = await get_model("Warehouse").filter().first()

    async def test_location_declares_parent_path(self):
        self.assertIn(
            "parent_path", self.Location._fields,
            "Location must set _parent_field — zone filtering reads parent_path",
        )

    async def test_zone_membership_answers_from_the_id_path(self):
        if not self.warehouse:
            self.skipTest("no warehouse available")

        zone = await self.Location.create(
            name="PathZone", location_type="Group", warehouse=self.warehouse
        )
        inside = await self.Location.create(
            name="PathBin", location_type="Storage", parent=zone, warehouse=self.warehouse
        )
        # A sibling whose NAME shares the zone's prefix — a name-based check would call
        # this one "inside".
        outside = await self.Location.create(
            name="PathZone2", location_type="Storage", warehouse=self.warehouse
        )

        batch = get_model("PickingBatch")()
        self.assertTrue(batch._is_location_in_zone(inside, zone))
        self.assertTrue(batch._is_location_in_zone(zone, zone), "the zone is inside itself")
        self.assertFalse(batch._is_location_in_zone(outside, zone))


class TestLocationSubtreeByIdPath(TestCase):
    """Descendant queries key on the materialised ID path, not the name path.

    `complete_name` is the label a user reads; it is a poor subtree key because it is only
    as unambiguous as the names in it. These pin the two ways a name path lies — and are
    the reason the reservation search keys on `parent_path` instead.
    """

    async def setUp(self):
        self.Location = get_model("Location")
        self.warehouse = await get_model("Warehouse").filter().first()

    async def test_a_slash_in_a_name_does_not_forge_a_level(self):
        """A location named "A/B" reads as two levels in the name path but is one node."""
        if not self.warehouse:
            self.skipTest("no warehouse available")

        root = await self.Location.create(
            name="SlashRoot", location_type="Group", warehouse=self.warehouse
        )
        real_a = await self.Location.create(
            name="A", location_type="Group", parent=root, warehouse=self.warehouse
        )
        real_b = await self.Location.create(
            name="B", location_type="Storage", parent=real_a, warehouse=self.warehouse
        )
        # A SIBLING of `real_a`, whose own name contains the separator.
        forged = await self.Location.create(
            name="A/B", location_type="Storage", parent=root, warehouse=self.warehouse
        )

        # By name path the two are indistinguishable...
        self.assertEqual(real_b.complete_name, forged.complete_name)

        # ...by id path they are not: `forged` is not inside `real_a`.
        inside = {loc.id for loc in
                  await self.Location.filter(await child_of(self.Location, real_a)).all()}
        self.assertIn(real_b.id, inside)
        self.assertNotIn(forged.id, inside, "a name containing '/' must not forge a level")

    async def test_sibling_with_a_shared_name_prefix_is_not_inside(self):
        """"Stock2" is not inside "Stock" — a raw name prefix match would say it is."""
        if not self.warehouse:
            self.skipTest("no warehouse available")

        root = await self.Location.create(
            name="PrefixRoot", location_type="Group", warehouse=self.warehouse
        )
        stock = await self.Location.create(
            name="Stock", location_type="Group", parent=root, warehouse=self.warehouse
        )
        stock2 = await self.Location.create(
            name="Stock2", location_type="Storage", parent=root, warehouse=self.warehouse
        )
        inner = await self.Location.create(
            name="Shelf", location_type="Storage", parent=stock, warehouse=self.warehouse
        )

        inside = {loc.id for loc in
                  await self.Location.filter(await child_of(self.Location, stock)).all()}
        self.assertIn(inner.id, inside)
        self.assertNotIn(stock2.id, inside)

