# SPDX-License-Identifier: Apache-2.0
"""
Comprehensive inventory tests using existing data.

Tests:
1. Hierarchical location reservation
2. Multi-location stock picking
3. Batch picking workflow
4. Wave picking schedule
5. Transfer workflows
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import Q
from datetime import datetime, timedelta
from fullfinity.engine.utils import utc_now


class TestHierarchicalReservation(TestCase):
    """Test hierarchical location stock reservation using existing data."""

    async def setUp(self):
        """Get existing test data."""
        # Get existing models
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")
        self.Warehouse = get_model("Warehouse")
        self.Location = get_model("Location")
        self.StockLevel = get_model("StockLevel")
        self.StockReservation = get_model("StockReservation")
        self.Transfer = get_model("Transfer")
        self.TransferPlan = get_model("TransferPlan")
        self.TransferLine = get_model("TransferLine")
        self.TransferType = get_model("TransferType")

        # Get first available warehouse
        self.warehouse = await self.Warehouse.filter().first()
        if self.warehouse:
            await self.warehouse.fetch_related("location_stock")
            self.stock_location = self.warehouse.location_stock
        else:
            self.stock_location = None

        # Get first available product with stock
        self.variant = await self.ProductVariant.filter(active=True).first()
        if self.variant:
            await self.variant.fetch_related("product")
            self.product = self.variant.product
        else:
            self.product = None

        # Get delivery transfer type
        self.delivery_tt = await self.TransferType.filter(move_type="Delivery").first()

        # Get customer location
        self.customer_location = await self.Location.filter(location_type="Customer").first()

    async def test_reserve_stock_from_parent_finds_children(self):
        """
        Test that reserving from parent location searches child locations.

        Verifies the hierarchical search using complete_name path matching.
        """
        if not self.warehouse or not self.stock_location:
            print("SKIP: No warehouse/stock location available")
            self.skipTest("no warehouse/stock location available")

        if not self.variant:
            print("SKIP: No product variant available")
            self.skipTest("no product variant available")

        # Find all storage locations under stock location
        stock_path = self.stock_location.complete_name or self.stock_location.name
        child_locations = await self.Location.filter(
            complete_name__startswith=stock_path,
            location_type="Storage",
        ).all()

        # Log what we found
        print(f"\nStock location: {stock_path}")
        print(f"Found {len(child_locations)} storage locations under it:")
        for loc in child_locations:
            print(f"  - {loc.complete_name}")

        # Check if there's any stock_level in child locations
        for loc in child_locations:
            stock_levels = await self.StockLevel.filter(
                location=loc,
                product_variant=self.variant,
            ).all()
            for sl in stock_levels:
                print(f"  StockLevel in {loc.complete_name}: {sl.quantity} units")

        # This test documents the hierarchical search behavior
        self.assertGreaterEqual(len(child_locations), 1)

    async def test_reserve_respects_storage_type_only(self):
        """
        Test that reservation only considers Storage type locations.
        """
        if not self.stock_location:
            print("SKIP: No stock location available")
            self.skipTest("no stock location available")

        stock_path = self.stock_location.complete_name or self.stock_location.name

        # Count all locations under stock
        all_locations = await self.Location.filter(
            complete_name__startswith=stock_path,
        ).all()

        # Count only storage locations
        storage_locations = await self.Location.filter(
            complete_name__startswith=stock_path,
            location_type="Storage",
        ).all()

        print(f"\nAll locations under {stock_path}: {len(all_locations)}")
        print(f"Storage locations only: {len(storage_locations)}")

        # Should have at least the parent storage location
        self.assertGreaterEqual(len(storage_locations), 1)


class TestBatchPicking(TestCase):
    """Test batch picking workflow."""

    async def setUp(self):
        """Get existing models."""
        self.PickingBatch = get_model("PickingBatch")
        self.BatchPickLine = get_model("BatchPickLine")
        self.Transfer = get_model("Transfer")
        self.TransferType = get_model("TransferType")
        self.Warehouse = get_model("Warehouse")
        self.Location = get_model("Location")

        # Get existing warehouse
        self.warehouse = await self.Warehouse.filter().first()

        # Get delivery transfer type
        self.delivery_tt = await self.TransferType.filter(move_type="Delivery").first()

    async def test_create_manual_batch(self):
        """Test creating a manual picking batch."""
        if not self.warehouse:
            print("SKIP: No warehouse available")
            self.skipTest("no warehouse available")

        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
            scheduled_date=utc_now(),
        )

        self.assertIsNotNone(batch.id)
        self.assertEqual(batch.state, "Draft")
        self.assertEqual(batch.batch_type, "Manual")

        # Cleanup
        await batch.delete()

    async def test_batch_cannot_confirm_empty(self):
        """Test that confirming an empty batch raises error."""
        if not self.warehouse:
            print("SKIP: No warehouse available")
            self.skipTest("no warehouse available")

        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
        )

        # Should fail - no transfers added
        with self.assertRaises(Exception) as context:
            await batch.action_confirm()

        self.assertIn("empty", str(context.exception).lower())

        # Cleanup
        await batch.delete()

    async def test_batch_add_ready_transfers(self):
        """Test adding ready transfers to batch."""
        if not self.warehouse:
            print("SKIP: No warehouse available")
            self.skipTest("no warehouse available")

        # Create batch
        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
        )

        # Check for ready transfers
        ready_count = await self.Transfer.filter(
            state="Ready",
            warehouse=self.warehouse,
        ).count()

        print(f"\nReady transfers in warehouse: {ready_count}")

        # Try to add ready transfers
        added = await batch.action_add_ready_transfers(max_transfers=5)
        print(f"Transfers added to batch: {added}")

        # Cleanup
        await batch.delete()

    async def test_batch_pick_sequence_optimization(self):
        """
        Test that starting a batch optimizes the pick sequence (serpentine pattern).

        Builds a batch spanning two aisles, confirms it (explodes transfer plans
        into pick lines) and starts it (runs the coordinate-based optimizer), then
        verifies get_pick_list returns a contiguous 1..N pick order.
        """
        Location = self.Location
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        customer_loc = await Location.filter(location_type="Customer").first()
        if not stock or not customer_loc:
            self.skipTest("missing stock or customer location")

        product = await Product.create(
            name="Batch Pick Seq Product",
            track_inventory=True,
            tracking="None",
        )
        variant = await ProductVariant.filter(product=product, active=True).first()

        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
        )

        # Two bins in different aisles (posx) so the serpentine optimizer has a
        # non-trivial ordering to produce. Each gets its own delivery transfer.
        for aisle in (1, 2):
            bin_loc = await Location.create(
                name=f"Batch Seq Bin A{aisle}",
                location_type="Storage",
                parent=stock,
                warehouse=self.warehouse,
                posx=aisle,
                posy=aisle,
            )
            await StockLevel.create(product_variant=variant, location=bin_loc, quantity=10)
            transfer = await Transfer.create(
                transfer_type=self.delivery_tt,
                warehouse=self.warehouse,
                source_location=bin_loc,
                dest_location=customer_loc,
            )
            await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=2)
            await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        await batch.action_confirm()  # explode plans -> lines, generate pick lines
        await batch.action_start()  # assign optimized pick_sequence

        batch = await self.PickingBatch.filter(state__in=["In Progress", "Waiting"]).first()
        self.assertIsNotNone(batch)

        await batch.fetch_related("pick_lines")
        self.assertTrue(batch.pick_lines, "batch should have generated pick lines")

        pick_list = await batch.get_pick_list(include_done=True)
        sequences = sorted(item["sequence"] for item in pick_list)
        # The optimizer assigns a contiguous 1..N order across the pick lines.
        self.assertEqual(sequences, list(range(1, len(pick_list) + 1)))

    async def _started_batch(self, quantity=2):
        """A batch in In Progress with one pick line, ready to be picked."""
        Location = self.Location
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        customer_loc = await Location.filter(location_type="Customer").first()
        if not stock or not customer_loc:
            self.skipTest("missing stock or customer location")

        product = await Product.create(
            name=f"Batch Pick Flow {quantity}", track_inventory=True, tracking="None"
        )
        variant = await ProductVariant.filter(product=product, active=True).first()

        bin_loc = await Location.create(
            name=f"Batch Flow Bin {quantity}",
            location_type="Storage",
            parent=stock,
            warehouse=self.warehouse,
        )
        await StockLevel.create(product_variant=variant, location=bin_loc, quantity=100)

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=bin_loc,
            dest_location=customer_loc,
        )
        await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=quantity)
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        await batch.action_confirm()
        await batch.action_start()
        return batch

    async def test_pick_all_completes_a_batch(self):
        """The happy path: Pick All resolves every line, so Complete Batch goes through.

        Before the line-level pick verbs existed, nothing in the base module could move a
        pick line out of Pending, so action_done always refused and a started batch was a
        dead end.
        """
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        batch = await self._started_batch(quantity=2)

        # The wall this replaces: nothing has been picked yet.
        with self.assertRaises(Exception) as context:
            await batch.action_done()
        self.assertIn("incomplete", str(context.exception).lower())

        await batch.action_pick_all()

        await batch.fetch_related("pick_lines")
        for line in batch.pick_lines:
            self.assertEqual(line.state, "Done")
            self.assertEqual(line.done_qty, line.planned_qty)

        await batch.action_done()
        self.assertEqual(batch.state, "Done")

    async def test_short_pick_needs_a_reason(self):
        """A line picked short of its reservation must say why — an unexplained gap
        between reserved stock and collected stock is not something to absorb."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        batch = await self._started_batch(quantity=5)
        await batch.fetch_related("pick_lines")
        line = batch.pick_lines[0]

        # Picker recorded less than reserved but explained nothing.
        await line.update(done_qty=3)
        with self.assertRaises(Exception) as context:
            await line.action_pick_line()
        self.assertIn("Shortage Reason", str(context.exception))

        # With a reason it goes through, and the line records the shortage.
        await line.update(shortage_reason="Damaged")
        await line.action_pick_line()
        self.assertEqual(line.state, "Done")
        self.assertEqual(line.done_qty, 3)
        self.assertEqual(line.shortage_reason, "Damaged")

    async def test_done_starts_at_the_reserved_quantity(self):
        """A generated pick line is pre-filled like a printed pick list, so pressing Pick
        without touching it confirms exactly what was reserved."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        batch = await self._started_batch(quantity=4)
        await batch.fetch_related("pick_lines")
        line = batch.pick_lines[0]

        self.assertEqual(line.done_qty, line.planned_qty)
        await line.action_pick_line()

        self.assertEqual(line.state, "Done")
        self.assertEqual(line.done_qty, line.planned_qty)
        self.assertEqual(line.shortage_reason, "None")

    async def test_pick_lines_carry_the_line_bin_not_the_transfer_source(self):
        """A pick line points the picker at the bin its stock is reserved in.

        Lines explode one per reservation, each carrying the location the stock was found
        in, so a transfer's lines routinely sit in different aisles. Reading the transfer's
        blanket source instead gave every line identical coordinates — which flattened the
        pick-path optimiser and sent the picker (and the scanner) to the wrong bin.
        """
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Location = self.Location
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        customer_loc = await Location.filter(location_type="Customer").first()
        if not stock or not customer_loc:
            self.skipTest("missing stock or customer location")

        product = await Product.create(
            name="Split Bin Product", track_inventory=True, tracking="None"
        )
        variant = await ProductVariant.filter(product=product, active=True).first()

        # One demand, satisfied out of two different bins → two lines, two locations.
        bins = []
        for aisle in (1, 2):
            bin_loc = await Location.create(
                name=f"Split Bin A{aisle}",
                location_type="Storage",
                parent=stock,
                warehouse=self.warehouse,
                posx=aisle,
                posy=aisle,
            )
            await StockLevel.create(product_variant=variant, location=bin_loc, quantity=3)
            bins.append(bin_loc)

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=stock,
            dest_location=customer_loc,
        )
        await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=6)
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        await batch.action_confirm()
        await batch.fetch_related("pick_lines")
        self.assertTrue(batch.pick_lines, "batch should have generated pick lines")

        for line in batch.pick_lines:
            await line.fetch_related("source_location")

        located = [l for l in batch.pick_lines if l.source_location_id in {b.id for b in bins}]
        self.assertTrue(
            located,
            "pick lines must carry the bin their stock is reserved in, not the transfer's "
            f"blanket source ({stock.name})",
        )

    async def test_cancelling_keeps_the_record_but_frees_the_work(self):
        """A cancelled batch stays readable — it keeps its transfers and its (cancelled)
        pick lines — while the work becomes re-batchable, because availability asks for a
        LIVE batch rather than any batch."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Transfer = get_model("Transfer")
        Location = self.Location
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        await self.warehouse.fetch_related("location_stock")
        customer_loc = await Location.filter(location_type="Customer").first()
        if not customer_loc:
            self.skipTest("missing customer location")

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.warehouse.location_stock,
            dest_location=customer_loc,
        )
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        await batch.action_cancel()
        self.assertEqual(batch.state, "Cancelled")

        # The record survives: you can still open the batch and see what it held.
        self.assertEqual(
            await FkPickingBatchTransfer.filter(picking_batch=batch).count(), 1,
            "a cancelled batch keeps its transfers as the record of what it held",
        )

        # And the work is free again — the picker excludes only LIVE batches.
        offerable = await Transfer.filter(
            ~Q(picking_batches__state__in=["Draft", "Waiting", "In Progress", "Done"])
        ).all()
        self.assertIn(transfer.id, {t.id for t in offerable})

        # Add Ready Transfers must agree, or the work stays unfindable by the very button
        # meant to find it. It skips a transfer held by a LIVE batch — the cancelled one
        # must not count, even though its link row is still there.
        held_by_live = await FkPickingBatchTransfer.filter(
            transfer=transfer,
            picking_batch__state__in=["Draft", "Waiting", "In Progress", "Done"],
        ).count()
        self.assertEqual(held_by_live, 0, "a cancelled batch must not hold work hostage")

    async def test_cancel_refuses_to_discard_collected_goods(self):
        """A half-picked batch cannot be cancelled: the goods are in a tote, and cancelling
        would neither un-pick them nor account for them. It wants completing."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        batch = await self._started_batch(quantity=3)
        await batch.fetch_related("pick_lines")
        self.assertTrue(batch.pick_lines)

        await batch.pick_lines[0].action_pick_line()

        with self.assertRaises(Exception) as context:
            await batch.action_cancel()
        self.assertIn("already been picked", str(context.exception))
        self.assertEqual(batch.state, "In Progress", "the batch must stay open")

        # The route out is completing it — short-pick the rest, transfers back-order.
        await batch.fetch_related("pick_lines")
        for line in batch.pick_lines:
            if line.state not in ["Done", "Cancelled"]:
                await line.action_partial_pick(0, reason="Not Found")
        await batch.action_done()
        self.assertEqual(batch.state, "Done")

    async def test_a_transfer_in_a_live_batch_is_not_offered_again(self):
        """The other half: a live batch's transfers stay excluded, so two batches can never
        pick the same lines and overwrite each other's done quantities."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Transfer = get_model("Transfer")
        Location = self.Location
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        await self.warehouse.fetch_related("location_stock")
        customer_loc = await Location.filter(location_type="Customer").first()
        if not customer_loc:
            self.skipTest("missing customer location")

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.warehouse.location_stock,
            dest_location=customer_loc,
        )
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        offerable = await Transfer.filter(
            ~Q(picking_batches__state__in=["Draft", "Waiting", "In Progress", "Done"])
        ).all()
        self.assertNotIn(transfer.id, {t.id for t in offerable})

    async def test_rescoping_a_batch_drops_its_transfers(self):
        """Changing what the batch IS clears what it collected — otherwise the grid keeps
        rows that Confirm is guaranteed to reject."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Warehouse = get_model("Warehouse")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        Transfer = get_model("Transfer")
        Location = self.Location
        await self.warehouse.fetch_related("location_stock")
        customer_loc = await Location.filter(location_type="Customer").first()
        if not customer_loc:
            self.skipTest("missing customer location")

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.warehouse.location_stock,
            dest_location=customer_loc,
        )
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)
        self.assertEqual(await FkPickingBatchTransfer.filter(picking_batch=batch).count(), 1)

        other_wh = await Warehouse.create(name="Rescope WH", code="RSC")
        await batch.update(warehouse=other_wh)

        remaining = await FkPickingBatchTransfer.filter(picking_batch=batch).count()
        self.assertEqual(remaining, 0, "re-scoping must not keep transfers from the old scope")

    async def test_batch_scope_is_binding_not_decoration(self):
        """Warehouse/Transfer Type say what the batch IS — a transfer outside that scope is
        refused at confirm, however it was added."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Warehouse = get_model("Warehouse")
        Transfer = get_model("Transfer")
        Location = self.Location
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        other_wh = await Warehouse.create(name="Scope Other WH", code="SCO")
        await other_wh.fetch_related("location_stock")
        customer_loc = await Location.filter(location_type="Customer").first()
        if not customer_loc:
            self.skipTest("missing customer location")

        # A transfer that belongs to a DIFFERENT warehouse than the batch declares.
        foreign = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=other_wh,
            source_location=other_wh.location_stock,
            dest_location=customer_loc,
        )

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=foreign)

        with self.assertRaises(Exception) as context:
            await batch.action_confirm()
        self.assertIn("one trip", str(context.exception))
        self.assertEqual(batch.state, "Draft")

    async def test_zone_that_excludes_everything_is_reported(self):
        """A zone holding none of the reserved lines must say so, not confirm into an
        empty pick list."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Location = self.Location
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        customer_loc = await Location.filter(location_type="Customer").first()
        if not stock or not customer_loc:
            self.skipTest("missing stock or customer location")

        product = await Product.create(
            name="Zone Excluded Product", track_inventory=True, tracking="None"
        )
        variant = await ProductVariant.filter(product=product, active=True).first()

        picked_from = await Location.create(
            name="Zone Bin A", location_type="Storage", parent=stock, warehouse=self.warehouse
        )
        # A zone somewhere else entirely — nothing this batch picks lives under it.
        elsewhere = await Location.create(
            name="Zone Elsewhere", location_type="Group", parent=stock, warehouse=self.warehouse
        )
        await StockLevel.create(product_variant=variant, location=picked_from, quantity=10)

        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
            zone=elsewhere,
        )
        transfer = await Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=picked_from,
            dest_location=customer_loc,
        )
        await TransferPlan.create(transfer=transfer, product_variant=variant, quantity=2)
        await FkPickingBatchTransfer.create(picking_batch=batch, transfer=transfer)

        with self.assertRaises(Exception) as context:
            await batch.action_confirm()
        self.assertIn("Zone Elsewhere", str(context.exception))
        self.assertEqual(batch.state, "Draft")

    async def test_finished_transfers_cannot_be_batched(self):
        """A Done transfer has already moved its stock — batching it would move it twice."""
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        batch = await self._started_batch(quantity=2)
        await batch.action_pick_all()
        await batch.action_done()
        await batch.fetch_related("transfers")
        settled = batch.transfers[0]
        self.assertEqual(settled.state, "Done")

        # Slip the finished transfer into a fresh draft batch past the picker's filter.
        second = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        await FkPickingBatchTransfer.create(picking_batch=second, transfer=settled)

        with self.assertRaises(Exception) as context:
            await second.action_confirm()
        self.assertIn("already finished", str(context.exception))


class TestWavePicking(TestCase):
    """Test wave picking schedule."""

    async def setUp(self):
        """Get existing models."""
        self.WaveSchedule = get_model("WaveSchedule")
        self.PickingBatch = get_model("PickingBatch")
        self.Warehouse = get_model("Warehouse")
        self.TransferType = get_model("TransferType")

        self.warehouse = await self.Warehouse.filter().first()
        self.delivery_tt = await self.TransferType.filter(move_type="Delivery").first()

    async def test_create_wave_schedule(self):
        """Test creating a wave schedule."""
        if not self.warehouse:
            print("SKIP: No warehouse available")
            self.skipTest("no warehouse available")

        schedule = await self.WaveSchedule.create(
            name="Test Wave Schedule",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
            release_time="14:30",
            active=False,  # Don't run automatically
        )

        self.assertIsNotNone(schedule.id)
        self.assertEqual(schedule.release_time, "14:30")
        # Mon-Fri is the shipped default.
        self.assertEqual(schedule.active_weekdays(), [0, 1, 2, 3, 4])

        # Check next run was computed
        await schedule.compute_next_run()
        self.assertIsNotNone(schedule.next_run)
        self.assertEqual((schedule.next_run.hour, schedule.next_run.minute), (14, 30))
        self.assertIn(schedule.next_run.weekday(), [0, 1, 2, 3, 4])

        # Cleanup
        await schedule.delete()

    async def test_release_time_must_be_a_clock_time(self):
        """A malformed release time is refused at save, not at the next cron tick."""
        if not self.warehouse:
            self.skipTest("no warehouse available")

        with self.assertRaises(Exception) as context:
            await self.WaveSchedule.create(
                name="Bad Clock",
                warehouse=self.warehouse,
                release_time="25:99",
                active=False,
            )

        self.assertIn("24-hour clock", str(context.exception))

    async def test_a_wave_must_run_on_some_day(self):
        """Turning every day off is refused — a schedule that never runs is a mistake."""
        if not self.warehouse:
            self.skipTest("no warehouse available")

        with self.assertRaises(Exception) as context:
            await self.WaveSchedule.create(
                name="No Days",
                warehouse=self.warehouse,
                runs_monday=False,
                runs_tuesday=False,
                runs_wednesday=False,
                runs_thursday=False,
                runs_friday=False,
                runs_saturday=False,
                runs_sunday=False,
                active=False,
            )

        self.assertIn("at least one day", str(context.exception))

    async def test_late_release_time_does_not_crash(self):
        """A release near the end of the hour computes cleanly.

        The retired cutoff+delay arithmetic summed two minute values straight into
        `time(minute=…)`, so a 45-minute cutoff with the default 30-minute delay raised
        `minute must be in 0..59` and made the record unsaveable. One clock cannot.
        """
        if not self.warehouse:
            self.skipTest("no warehouse available")

        schedule = await self.WaveSchedule.create(
            name="Late Release",
            warehouse=self.warehouse,
            release_time="23:59",
            runs_saturday=True,
            runs_sunday=True,
            active=False,
        )

        await schedule.compute_next_run()
        self.assertIsNotNone(schedule.next_run)
        self.assertEqual((schedule.next_run.hour, schedule.next_run.minute), (23, 59))

        await schedule.delete()

    async def test_wave_schedule_computes_next_run(self):
        """Test that wave schedule correctly computes next run time."""
        if not self.warehouse:
            print("SKIP: No warehouse available")
            self.skipTest("no warehouse available")

        schedule = await self.WaveSchedule.create(
            name="Next Run Test",
            warehouse=self.warehouse,
            release_time="23:59",  # Late hour to ensure it's in the future
            runs_saturday=True,
            runs_sunday=True,  # Every day, so "today or tomorrow" always qualifies
            active=False,
        )

        await schedule.compute_next_run()

        # Should have a next_run in the future
        self.assertIsNotNone(schedule.next_run)
        self.assertGreater(schedule.next_run, utc_now())

        # Cleanup
        await schedule.delete()

    async def test_next_run_skips_days_the_wave_is_off(self):
        """A weekend-only wave never lands its next run on a weekday."""
        if not self.warehouse:
            self.skipTest("no warehouse available")

        schedule = await self.WaveSchedule.create(
            name="Weekend Only",
            warehouse=self.warehouse,
            release_time="08:00",
            runs_monday=False,
            runs_tuesday=False,
            runs_wednesday=False,
            runs_thursday=False,
            runs_friday=False,
            runs_saturday=True,
            runs_sunday=True,
            active=False,
        )

        await schedule.compute_next_run()

        self.assertEqual(schedule.active_weekdays(), [5, 6])
        self.assertIsNotNone(schedule.next_run)
        self.assertIn(schedule.next_run.weekday(), [5, 6])
        self.assertGreater(schedule.next_run, utc_now())

        await schedule.delete()

    async def test_a_wave_skips_work_a_live_batch_already_holds(self):
        """A wave never sweeps a transfer another batch is already picking.

        The picker and Add Ready Transfers have always refused already-batched work — two
        batches picking the same lines each write their own done quantity over the other's.
        The wave asked for nothing at all, and it is the path that runs unattended, so a
        silent double-batch there would go unnoticed longest.

        "Live" and not "any" is the other half: a cancelled batch keeps its links as the
        record of what it held, so the second sweep proves that history does not hold the
        work hostage.
        """
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Location = get_model("Location")
        Transfer = get_model("Transfer")
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")

        await self.warehouse.fetch_related("location_stock")
        stock = self.warehouse.location_stock
        customer_loc = await Location.filter(location_type="Customer").first()
        if not stock or not customer_loc:
            self.skipTest("missing stock or customer location")

        async def ready_transfer():
            transfer = await Transfer.create(
                transfer_type=self.delivery_tt,
                warehouse=self.warehouse,
                source_location=stock,
                dest_location=customer_loc,
            )
            await transfer.update(state="Ready")
            return transfer

        held = await ready_transfer()
        free = await ready_transfer()

        holder = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        await FkPickingBatchTransfer.create(picking_batch=holder, transfer=held)

        # auto_confirm off: confirming explodes the batch into pick lines, and these
        # fixtures carry no reservations. What is under test is which transfers the sweep
        # selects, not what happens to them afterwards.
        schedule = await self.WaveSchedule.create(
            name="Live Batch Exclusion",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
            auto_confirm=False,
            active=False,
        )

        wave = await schedule._create_wave_batch()
        self.assertIsNotNone(wave, "the free transfer should have produced a wave batch")
        await wave.fetch_related("transfers")
        swept = {t.id for t in wave.transfers or []}
        self.assertIn(free.id, swept, "unbatched ready work is what a wave is for")
        self.assertNotIn(
            held.id, swept, "a transfer a live batch is already picking must not be swept"
        )

        # Cancelling the holder releases its transfer without erasing the link.
        await holder.action_cancel()
        self.assertEqual(
            await FkPickingBatchTransfer.filter(picking_batch=holder).count(), 1,
            "a cancelled batch keeps its transfers — the record of what it held",
        )

        second = await schedule._create_wave_batch()
        self.assertIsNotNone(second, "the released transfer should now be sweepable")
        await second.fetch_related("transfers")
        self.assertIn(
            held.id, {t.id for t in second.transfers or []},
            "a cancelled batch's links are history, not a claim on the work",
        )


class TestTransferPlanExplosion(TestCase):
    """Test TransferPlan explosion into TransferLines."""

    async def setUp(self):
        """Get existing models."""
        self.Transfer = get_model("Transfer")
        self.TransferPlan = get_model("TransferPlan")
        self.TransferLine = get_model("TransferLine")
        self.TransferType = get_model("TransferType")
        self.ProductVariant = get_model("ProductVariant")
        self.Warehouse = get_model("Warehouse")
        self.Location = get_model("Location")
        self.StockLevel = get_model("StockLevel")
        self.UoM = get_model("UoM")

        self.warehouse = await self.Warehouse.filter().first()
        if self.warehouse:
            await self.warehouse.fetch_related("location_stock")
            self.stock_location = self.warehouse.location_stock
        else:
            self.stock_location = None

        self.delivery_tt = await self.TransferType.filter(move_type="Delivery").first()

        self.customer_location = await self.Location.filter(location_type="Customer").first()

    async def test_plan_explodes_to_lines_on_confirm(self):
        """
        Test that TransferPlan explodes into TransferLines on confirm.

        This is the core behavior: Draft has Plans, Waiting has Lines.
        """
        if not self.warehouse or not self.delivery_tt:
            print("SKIP: Missing warehouse or delivery type")
            self.skipTest("missing warehouse or delivery type")

        if not self.customer_location:
            print("SKIP: No customer location")
            self.skipTest("no customer location")

        if not self.stock_location:
            print("SKIP: No stock location")
            self.skipTest("no stock location")

        # Create test-specific product and stock to avoid demo data conflicts
        # (demo stock may be fully reserved, leaving 0 available)
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        product = await Product.create(
            name="Plan Explosion Test Product",
            track_inventory=True,
            tracking="None",
        )
        variant = await ProductVariant.filter(product=product, active=True).first()

        await self.StockLevel.create(
            product_variant=variant,
            location=self.stock_location,
            quantity=10,
        )

        # Create transfer
        transfer = await self.Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.stock_location,
            dest_location=self.customer_location,
        )

        # Add plan (not line)
        plan = await self.TransferPlan.create(
            transfer=transfer,
            product_variant=variant,
            quantity=5,
        )

        # Before confirm: should have plan, no lines
        plans_before = await self.TransferPlan.filter(transfer=transfer).count()
        lines_before = await self.TransferLine.filter(transfer=transfer).count()

        print(f"\nBefore confirm:")
        print(f"  Plans: {plans_before}")
        print(f"  Lines: {lines_before}")

        self.assertEqual(plans_before, 1)
        self.assertEqual(lines_before, 0)

        # Confirm transfer
        try:
            await transfer.action_confirm()

            # After confirm: should have lines
            lines_after = await self.TransferLine.filter(transfer=transfer).count()

            print(f"\nAfter confirm:")
            print(f"  Lines: {lines_after}")

            self.assertGreaterEqual(lines_after, 1)

            # Check that lines have correct source location
            lines = await self.TransferLine.filter(transfer=transfer).all()
            for line in lines:
                await line.fetch_related("source_location")
                print(f"  Line source: {line.source_location.complete_name if line.source_location else 'N/A'}")

        finally:
            # Cleanup - cancel the transfer
            transfer = await self.Transfer.filter(id=transfer.id).first()
            if transfer and transfer.state not in ["Done", "Cancelled"]:
                await transfer.action_cancel()

    async def test_lines_have_reservations_for_delivery(self):
        """
        Test that TransferLines have StockReservations for outbound transfers.
        """
        # Find a confirmed/ready delivery transfer
        transfer = (
            await self.Transfer.filter(
                state__in=["Waiting", "Ready", "In Progress"],
            )
            .prefetch_related("transfer_type")
            .first()
        )

        if not transfer:
            print("SKIP: No confirmed transfer available")
            self.skipTest("no confirmed transfer available")

        await transfer.fetch_related("transfer_type")
        if transfer.transfer_type.move_type != "Delivery":
            print("SKIP: Transfer is not a delivery")
            self.skipTest("transfer is not a delivery")

        lines = await self.TransferLine.filter(transfer=transfer).all()

        print(f"\nTransfer {transfer.name} ({transfer.state}):")
        for line in lines:
            await line.fetch_related("reservation", "product_variant")
            res_state = line.reservation.state if line.reservation else "No reservation"
            print(f"  Line: {line.product_variant.name if line.product_variant else 'N/A'}")
            print(f"    Planned: {line.planned_qty}, Done: {line.done_qty}")
            print(f"    Reservation: {res_state}")


class TestStockMoves(TestCase):
    """Test stock movement and stock_level updates."""

    async def setUp(self):
        """Get existing models."""
        self.StockLevel = get_model("StockLevel")
        self.TransferMove = get_model("TransferMove")
        self.Location = get_model("Location")
        self.ProductVariant = get_model("ProductVariant")

    async def test_stock_level_reserved_quantity_computed(self):
        """
        Test that stock_level.reserved_quantity is correctly computed from reservations.
        """
        # Find a stock_level with reservations
        stock_levels = await self.StockLevel.filter(quantity__gt=0).limit(10).all()

        print("\nStock level reserved quantities:")
        found_reserved = False
        for stock_level in stock_levels:
            await stock_level.fetch_related("location", "product_variant")
            await stock_level.compute_reserved_quantity()

            if stock_level.reserved_quantity > 0:
                found_reserved = True
                print(f"  {stock_level.product_variant.name if stock_level.product_variant else 'N/A'}")
                print(f"    Location: {stock_level.location.complete_name if stock_level.location else 'N/A'}")
                print(f"    On hand: {stock_level.quantity}")
                print(f"    Reserved: {stock_level.reserved_quantity}")
                print(f"    Available: {stock_level.quantity - stock_level.reserved_quantity}")

        if not found_reserved:
            print("  No stock_levels with reservations found")

    async def test_transfer_move_history(self):
        """
        Test viewing transfer move history for a product.
        """
        # Get first variant with moves
        variant = await self.ProductVariant.filter(active=True).first()
        if not variant:
            print("SKIP: No product variant")
            self.skipTest("no product variant")

        moves = await self.TransferMove.filter(product_variant=variant).order_by("created_date DESC").limit(10).all()

        print(f"\nRecent moves for {variant.name}:")
        if not moves:
            print("  No moves found")
            self.skipTest("no transfer moves found for variant")

        for move in moves:
            await move.fetch_related("location_from", "location_to")
            src = move.location_from.complete_name if move.location_from else "N/A"
            dst = move.location_to.complete_name if move.location_to else "N/A"
            print(f"  {move.created_date}: {move.quantity} from {src} to {dst}")
            print(f"    Origin: {move.origin or 'N/A'}")


class TestInventoryReports(TestCase):
    """Test inventory report data."""

    async def setUp(self):
        """Get existing models."""
        self.StockLevel = get_model("StockLevel")
        self.Location = get_model("Location")
        self.Warehouse = get_model("Warehouse")
        self.StockReservation = get_model("StockReservation")

    async def test_warehouse_stock_summary(self):
        """Get stock summary for a warehouse."""
        warehouse = await self.Warehouse.filter().first()
        if not warehouse:
            print("SKIP: No warehouse")
            self.skipTest("no warehouse")

        await warehouse.fetch_related("location_stock")
        stock_loc = warehouse.location_stock

        if not stock_loc:
            print("SKIP: No stock location")
            self.skipTest("no stock location")

        # Get all storage locations in warehouse
        stock_path = stock_loc.complete_name or stock_loc.name
        storage_locs = await self.Location.filter(
            complete_name__startswith=stock_path,
            location_type="Storage",
        ).all()

        loc_ids = [loc.id for loc in storage_locs]

        # Sum stock_levels
        stock_levels = await self.StockLevel.filter(
            location__id__in=loc_ids,
        ).all()

        total_on_hand = sum(q.quantity or 0 for q in stock_levels)
        total_reserved = 0
        for sl in stock_levels:
            await sl.compute_reserved_quantity()
            total_reserved += sl.reserved_quantity or 0

        print(f"\nWarehouse {warehouse.name} stock summary:")
        print(f"  Locations searched: {len(storage_locs)}")
        print(f"  Total on hand: {total_on_hand}")
        print(f"  Total reserved: {total_reserved}")
        print(f"  Total available: {total_on_hand - total_reserved}")

    async def test_pending_reservations_summary(self):
        """Get summary of pending reservations."""
        reservations = (
            await self.StockReservation.filter(
                state__in=["Reserved", "Partially Consumed"],
            )
            .limit(20)
            .all()
        )

        print(f"\nPending reservations: {len(reservations)}")
        for r in reservations:
            await r.fetch_related("product_variant", "location")
            remaining = (r.quantity or 0) - (r.quantity_consumed or 0)
            print(f"  {r.product_variant.name if r.product_variant else 'N/A'}")
            print(f"    Location: {r.location.complete_name if r.location else 'N/A'}")
            print(f"    Reserved: {r.quantity}, Consumed: {r.quantity_consumed}, Remaining: {remaining}")
            print(f"    Origin: {r.origin_reference}")
