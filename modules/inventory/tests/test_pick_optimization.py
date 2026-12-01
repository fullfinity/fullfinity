# SPDX-License-Identifier: Apache-2.0
"""
Tests for pick-time optimisation.

Three things reduce how far a picker walks, and they have to agree with each other:

1. `Location.pick_sequence` — the authored order bins are actually walked in, which
   overrides the coordinates when the real route doesn't follow the aisle numbering.
2. The `Closest` removal strategy — reservation picks the bin nearest the start of the
   route, so the pick-path optimiser has near bins to sequence in the first place.
3. Cluster picking — one tote per order on the cart, so items are sorted while walking
   instead of at a bench afterwards.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k pick
"""

from datetime import datetime

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.utils import utc_now


class PickOptimizationBase(TestCase):
    async def setUp(self):
        self.PickingBatch = get_model("PickingBatch")
        self.BatchPickLine = get_model("BatchPickLine")
        self.Location = get_model("Location")
        self.Transfer = get_model("Transfer")
        self.TransferPlan = get_model("TransferPlan")
        self.StockLevel = get_model("StockLevel")
        self.Package = get_model("Package")
        self.Fk = get_model("FkPickingBatchTransfer")

        self.warehouse = await get_model("Warehouse").filter().first()
        self.delivery_tt = await get_model("TransferType").filter(move_type="Delivery").first()
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        await self.warehouse.fetch_related("location_stock")
        self.stock = self.warehouse.location_stock
        self.customer = await self.Location.filter(location_type="Customer").first()
        if not self.stock or not self.customer:
            self.skipTest("missing stock or customer location")

    async def _variant(self, name):
        product = await get_model("Product").create(name=name, track_inventory=True, tracking="None")
        return await get_model("ProductVariant").filter(product=product, active=True).first()

    async def _bin(self, name, *, posx=0, posy=0, posz=0, pick_sequence=0, removal_strategy=None):
        vals = dict(
            name=name,
            location_type="Storage",
            parent=self.stock,
            warehouse=self.warehouse,
            posx=posx,
            posy=posy,
            posz=posz,
            pick_sequence=pick_sequence,
        )
        if removal_strategy:
            vals["removal_strategy"] = removal_strategy
        return await self.Location.create(**vals)

    async def _delivery(self, variant, source, qty=2):
        transfer = await self.Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=source,
            dest_location=self.customer,
        )
        await self.TransferPlan.create(transfer=transfer, product_variant=variant, quantity=qty)
        return transfer

    async def _batch(self, transfers, **vals):
        batch = await self.PickingBatch.create(
            batch_type="Manual",
            warehouse=self.warehouse,
            transfer_type=self.delivery_tt,
            scheduled_date=utc_now(),
            **vals,
        )
        for transfer in transfers:
            await self.Fk.create(picking_batch=batch, transfer=transfer)
        return batch


class TestBatchOwnership(PickOptimizationBase):
    """Starting a batch records who took it.

    `action_start` documented this and never did it, so `picker` stayed empty for every
    batch a wave schedule hadn't pre-assigned — the batch list and the scanner's cards
    showed no owner, and two pickers could walk the same list with nothing recording it."""

    async def test_start_assigns_the_starting_picker(self):
        # Tests run with no current user by default (the harness's no-user baseline), and
        # "who started it" is exactly the thing under test — so act as somebody.
        picker = await self.ensure_admin_user()
        self.act_as(picker)

        variant = await self._variant("Owned Pick Product")
        loc = await self._bin("Owned Bin", posx=1)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)

        batch = await self._batch([await self._delivery(variant, loc)])
        await batch.action_confirm()
        self.assertIsNone(batch.picker_id, "a fresh batch has no owner")

        await batch.action_start()

        fresh = await self.PickingBatch.filter(id=batch.id).first()
        self.assertEqual(fresh.state, "In Progress")
        self.assertEqual(fresh.picker_id, picker.id, "whoever starts the batch owns it")

    async def test_start_does_not_steal_an_assigned_batch(self):
        """A planner (or wave schedule) naming the picker is a decision, not a placeholder."""
        planned = await self.ensure_admin_user()

        variant = await self._variant("Assigned Pick Product")
        loc = await self._bin("Assigned Bin", posx=1)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)

        batch = await self._batch([await self._delivery(variant, loc)], picker=planned.id)
        await batch.action_confirm()
        await batch.action_start()

        fresh = await self.PickingBatch.filter(id=batch.id).first()
        self.assertEqual(fresh.picker_id, planned.id)


class TestLocationTraversalOrder(PickOptimizationBase):
    """An authored pick order beats coordinates."""

    async def test_coordinates_are_the_fallback(self):
        loc = await self._bin("Traversal Coords", posx=3, posy=4, posz=5)
        self.assertEqual(loc.traversal_key(), (1, 3, 4, 5))

    async def test_explicit_sequence_wins_and_sorts_first(self):
        routed = await self._bin("Traversal Routed", posx=99, pick_sequence=7)
        plain = await self._bin("Traversal Plain", posx=1)

        self.assertEqual(routed.traversal_key(), (0, 7, 0, 0))
        # A routed bin leads, however high its coordinates are — somebody stated the route.
        self.assertLess(routed.traversal_key(), plain.traversal_key())

    async def test_optimizer_follows_the_authored_route(self):
        """Aisle numbering says 1 then 2; the authored route says the far aisle first."""
        variant = await self._variant("Routed Pick Product")

        far = await self._bin("Routed Far", posx=9, pick_sequence=1)
        near = await self._bin("Routed Near", posx=1, pick_sequence=2)
        for loc in (far, near):
            await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)

        transfers = [await self._delivery(variant, far), await self._delivery(variant, near)]
        batch = await self._batch(transfers)
        await batch.action_confirm()
        await batch.action_start()

        pick_list = await batch.get_pick_list(include_done=True)
        walked = [item["location"] for item in sorted(pick_list, key=lambda i: i["sequence"])]
        self.assertEqual(
            walked,
            ["Routed Far", "Routed Near"],
            "The authored pick order must beat the aisle numbering",
        )

    async def test_sequence_is_contiguous(self):
        variant = await self._variant("Contiguous Product")
        for aisle in (1, 2, 3):
            loc = await self._bin(f"Contig A{aisle}", posx=aisle, posy=aisle)
            await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)

        transfers = []
        for aisle in (1, 2, 3):
            loc = await self.Location.filter(name=f"Contig A{aisle}").first()
            transfers.append(await self._delivery(variant, loc))

        batch = await self._batch(transfers)
        await batch.action_confirm()
        await batch.action_start()

        pick_list = await batch.get_pick_list(include_done=True)
        sequences = sorted(item["sequence"] for item in pick_list)
        self.assertEqual(sequences, list(range(1, len(pick_list) + 1)))


class TestClosestRemovalStrategy(PickOptimizationBase):
    """Reservation should stop sending pickers across the warehouse."""

    async def test_closest_reserves_from_the_nearest_bin(self):
        """The far bin is stocked FIRST, so id order (the default) would choose it."""
        variant = await self._variant("Closest Strategy Product")

        parent = await self._bin("Closest Parent", removal_strategy="Closest")
        far = await self.Location.create(
            name="Closest Far Bin",
            location_type="Storage",
            parent=parent,
            warehouse=self.warehouse,
            posx=20,
        )
        near = await self.Location.create(
            name="Closest Near Bin",
            location_type="Storage",
            parent=parent,
            warehouse=self.warehouse,
            posx=1,
        )
        # Stock the far bin first so insertion order favours the wrong answer.
        await self.StockLevel.create(product_variant=variant, location=far, quantity=5)
        await self.StockLevel.create(product_variant=variant, location=near, quantity=5)

        transfer = await self._delivery(variant, parent, qty=3)
        await transfer.action_confirm()

        transfer = await self.Transfer.filter(id=transfer.id).prefetch_related("lines").first()
        sources = set()
        for line in transfer.lines or []:
            await line.fetch_related("source_location")
            if line.source_location:
                sources.add(line.source_location.name)

        self.assertEqual(
            sources,
            {"Closest Near Bin"},
            "Closest must reserve from the bin earliest on the pick path",
        )

    async def test_fifo_is_still_the_default(self):
        """Closest is opt-in — it must not quietly change existing warehouses."""
        loc = await self._bin("Default Strategy Bin")
        self.assertEqual(loc.removal_strategy, "FIFO")


class TestClusterPicking(PickOptimizationBase):
    """One tote per order, so the cart comes back already sorted."""

    async def _cluster_batch(self):
        variant = await self._variant("Cluster Product")
        loc = await self._bin("Cluster Bin", posx=1)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=50)

        transfers = [await self._delivery(variant, loc), await self._delivery(variant, loc)]
        batch = await self._batch(transfers, use_totes=True)
        await batch.action_confirm()
        return batch, transfers

    async def test_each_order_gets_its_own_tote(self):
        batch, transfers = await self._cluster_batch()
        await batch.action_assign_totes()

        lines = await self.BatchPickLine.filter(batch=batch.id).prefetch_related("tote").all()
        totes_by_transfer = {}
        for line in lines:
            self.assertIsNotNone(line.tote_id, "Every pick needs a tote to sort into")
            totes_by_transfer.setdefault(line.transfer_id, set()).add(line.tote_id)

        self.assertEqual(len(totes_by_transfer), 2, "Two orders on the cart")
        for transfer_id, tote_ids in totes_by_transfer.items():
            self.assertEqual(len(tote_ids), 1, "One order goes in exactly one tote")

        # ...and the two orders are in DIFFERENT totes, which is the whole point.
        all_totes = {next(iter(v)) for v in totes_by_transfer.values()}
        self.assertEqual(len(all_totes), 2)

    async def test_tote_is_written_through_to_the_transfer_line(self):
        """The batch ends when the walk ends; the destination package travels with
        the goods into packing."""
        batch, _ = await self._cluster_batch()
        await batch.action_assign_totes()

        lines = await self.BatchPickLine.filter(batch=batch.id).all()
        for line in lines:
            await line.fetch_related("transfer_line", "tote")
            await line.transfer_line.fetch_related("result_package")
            self.assertIsNotNone(line.transfer_line.result_package)
            self.assertEqual(line.transfer_line.result_package.id, line.tote_id)

    async def test_reassigning_tops_up_rather_than_reshuffling(self):
        batch, _ = await self._cluster_batch()
        await batch.action_assign_totes()

        before = {
            line.id: line.tote_id for line in await self.BatchPickLine.filter(batch=batch.id).all()
        }
        await batch.action_assign_totes()
        after = {
            line.id: line.tote_id for line in await self.BatchPickLine.filter(batch=batch.id).all()
        }

        self.assertEqual(before, after, "An order already on the cart keeps the tote it has")

    async def test_totes_require_cluster_picking_to_be_on(self):
        variant = await self._variant("No Cluster Product")
        loc = await self._bin("No Cluster Bin")
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=10)
        batch = await self._batch([await self._delivery(variant, loc)])
        await batch.action_confirm()

        with self.assertRaises(UserError):
            await batch.action_assign_totes()

    async def test_scanning_an_unknown_label_presses_a_new_tote_into_service(self):
        batch, _ = await self._cluster_batch()
        result = await batch.action_scan_tote("TOTE-NEW-001")

        self.assertTrue(result["ok"])
        batch = await self.PickingBatch.filter(id=batch.id).first()
        await batch.fetch_related("current_tote")
        self.assertEqual(batch.current_tote.name, "TOTE-NEW-001")

    async def test_scanning_a_known_tote_selects_it(self):
        batch, _ = await self._cluster_batch()
        existing = await self.Package.create(name="TOTE-KNOWN-9")

        await batch.action_scan_tote("TOTE-KNOWN-9")

        batch = await self.PickingBatch.filter(id=batch.id).first()
        self.assertEqual(batch.current_tote_id, existing.id)
        # Scanning must not have created a second package with that name.
        self.assertEqual(await self.Package.filter(name="TOTE-KNOWN-9").count(), 1)


class TestBatchResequencing(PickOptimizationBase):
    """Adding work to a live batch must not leave it out of order."""

    async def test_added_transfers_are_exploded_and_resequenced(self):
        variant = await self._variant("Resequence Product")
        near = await self._bin("Reseq Near", posx=1)
        far = await self._bin("Reseq Far", posx=5)
        for loc in (near, far):
            await self.StockLevel.create(product_variant=variant, location=loc, quantity=20)

        first = await self._delivery(variant, far)
        batch = await self._batch([first])
        await batch.action_confirm()
        await batch.action_start()

        # A second order arrives for a NEARER aisle after the batch is already walking.
        second = await self._delivery(variant, near)
        await second.action_confirm()
        await self.Fk.create(picking_batch=batch, transfer=second)
        await batch._generate_pick_lines()
        await batch._optimize_pick_sequence()

        pick_list = await batch.get_pick_list(include_done=True)
        self.assertEqual(len(pick_list), 2, "The added order must be exploded onto the batch")
        sequences = sorted(item["sequence"] for item in pick_list)
        self.assertEqual(sequences, [1, 2], "No pick may be left at sequence 0")

        walked = [item["location"] for item in sorted(pick_list, key=lambda i: i["sequence"])]
        self.assertEqual(walked, ["Reseq Near", "Reseq Far"], "Aisles are walked in order")

    async def test_regenerating_does_not_duplicate_existing_picks(self):
        variant = await self._variant("Idempotent Product")
        loc = await self._bin("Idempotent Bin", posx=2)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=20)

        batch = await self._batch([await self._delivery(variant, loc)])
        await batch.action_confirm()
        before = await self.BatchPickLine.filter(batch=batch.id).count()

        await batch._generate_pick_lines()
        after = await self.BatchPickLine.filter(batch=batch.id).count()

        self.assertEqual(before, after, "Re-exploding must top up, not duplicate the cart")
