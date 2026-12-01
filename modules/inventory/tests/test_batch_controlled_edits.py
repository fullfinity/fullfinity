# SPDX-License-Identifier: Apache-2.0
"""The batch-picking freezes (`PickingBatch._controlled_edits`, `BatchPickLine._controlled_edits`).

Run as a real warehouse role — the harness's ambient elevate() lifts every freeze — so the
check fires exactly as it does for a picker: a closed batch and a resolved line refuse a
genuine edit, while the writes the picking flow itself still makes on them (cancelling a
skipped line, sorting a picked line into a tote, re-sequencing a picked line when work is
added mid-walk) keep working.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_batch_controlled_edits
"""
from datetime import timedelta

from fullfinity.engine.base import UserError, get_model, utc_now

# ABSOLUTE: the runner loads a test file with no parent package.
from fullfinity.modules.inventory.tests.test_pick_optimization import PickOptimizationBase


class TestBatchControlledEdits(PickOptimizationBase):
    async def _started_batch(self, name, *, posx=5, **vals):
        variant = await self._variant(f"{name} Product")
        loc = await self._bin(f"{name} Bin", posx=posx)
        await self.StockLevel.create(product_variant=variant, location=loc, quantity=50)
        batch = await self._batch([await self._delivery(variant, loc)], **vals)
        await batch.action_confirm()
        await batch.action_start()
        return batch, variant

    async def _lines(self, batch):
        return await self.BatchPickLine.filter(batch=batch.id).all()

    async def test_a_done_batch_refuses_an_edit(self):
        batch, _ = await self._started_batch("Frozen Batch")
        await batch.action_pick_all()
        await batch.action_done()
        batch = await self.PickingBatch.filter(id=batch.id).first()
        self.assertEqual(batch.state, "Done")

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("inventory_user_group"):
                await batch.update(scheduled_date=utc_now() + timedelta(days=3))
        self.assertIn("This batch is closed", str(caught.exception))

    async def test_a_picked_line_refuses_a_quantity_change(self):
        batch, _ = await self._started_batch("Frozen Line")
        line = (await self._lines(batch))[0]
        await line.action_pick(line.planned_qty)
        line = await self.BatchPickLine.filter(id=line.id).first()

        with self.assertRaises(UserError) as caught:
            async with self.act_as_role("inventory_user_group"):
                await line.update(done_qty=0)
        self.assertIn("already resolved", str(caught.exception))

    async def test_cancelling_a_batch_cancels_its_skipped_lines(self):
        """A skipped line is resolved (Done, nothing collected); cancelling the batch still
        moves it to Cancelled."""
        batch, _ = await self._started_batch("Cancel Skipped")
        line = (await self._lines(batch))[0]
        await line.action_skip(reason="Not Found")

        async with self.act_as_role("inventory_user_group"):
            await batch.action_cancel()

        line = await self.BatchPickLine.filter(id=line.id).first()
        self.assertEqual(line.state, "Cancelled")
        batch = await self.PickingBatch.filter(id=batch.id).first()
        self.assertEqual(batch.state, "Cancelled")

    async def test_a_picked_line_is_still_sorted_into_a_tote(self):
        batch, _ = await self._started_batch("Tote After Pick", use_totes=True)
        line = (await self._lines(batch))[0]
        await line.action_pick(line.planned_qty)

        async with self.act_as_role("inventory_user_group"):
            await batch.action_assign_totes()

        line = await self.BatchPickLine.filter(id=line.id).first()
        self.assertIsNotNone(line.tote_id, "a line picked before totes were assigned still gets one")

    async def test_a_picked_line_is_resequenced_when_work_is_added(self):
        """Adding transfers to a live batch re-runs the route over every line, the picked
        ones included — their pick order is board arrangement, not the pick itself."""
        batch, _ = await self._started_batch("Resequence", posx=9)
        line = (await self._lines(batch))[0]
        await line.action_pick(line.planned_qty)
        self.assertEqual(line.pick_sequence, 1)

        # A Ready delivery in an EARLIER aisle, so the route puts it first.
        variant = await self._variant("Resequence Early Product")
        early = await self._bin("Resequence Early Bin", posx=1)
        await self.StockLevel.create(product_variant=variant, location=early, quantity=50)
        extra = await self._delivery(variant, early)
        await extra.action_confirm()
        extra = await self.Transfer.filter(id=extra.id).first()
        if extra.state != "Ready":
            self.skipTest("the added delivery did not reserve")

        async with self.act_as_role("inventory_user_group"):
            added = await batch.action_add_ready_transfers()
        self.assertGreaterEqual(added, 1)

        line = await self.BatchPickLine.filter(id=line.id).first()
        self.assertEqual(line.state, "Done")
        self.assertGreater(line.pick_sequence, 1, "the picked line moved behind the earlier aisle")
