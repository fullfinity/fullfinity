# SPDX-License-Identifier: Apache-2.0
"""Cycle counting: whole-bin counts, the daily plan, blind counts with a recount, requests
raised on the floor, the count classes and accuracy."""
import uuid
from datetime import timedelta

from fullfinity.engine.base import as_company, get_model, queued_job_keys, utc_now
from fullfinity.engine.testing import TestCase
from fullfinity.modules.inventory.migrations import place_count_lines_in_their_location


class CycleCountingBase(TestCase):
    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        self.sfx = sfx
        usd = await get_model("Currency").filter(name="USD").first()
        self.company = (await get_model("Company").create(name=f"Cycle {sfx}", currency=usd.id))[0]
        Warehouse = get_model("Warehouse")
        self.warehouse = await Warehouse.main_for_company(self.company.id)
        if self.warehouse is None:
            self.warehouse = (await Warehouse.create(
                name=f"CY {sfx}", code=f"C{sfx[:4]}", company=self.company.id,
            ))[0]
        await self.warehouse.fetch_related("location_stock")
        self.stock = self.warehouse.location_stock
        Location = get_model("Location")
        self.bin_a = (await Location.create(name=f"A-{sfx}", parent=self.stock.id, location_type="Storage"))[0]
        self.bin_b = (await Location.create(name=f"B-{sfx}", parent=self.stock.id, location_type="Storage"))[0]
        self.customer = await Location.filter(location_type="Customer").first()
        self.supplier = await Location.filter(location_type="Supplier").first()
        with as_company(self.company.id):
            self.widget = await self._product("Widget")
            self.gadget = await self._product("Gadget")
        await self._config(inventory_cycle_counting=True)

    async def _config(self, **vals):
        config = await get_model("Configuration").new(vals)
        await config.action_save()

    async def _product(self, name):
        product = (await get_model("Product").create(
            name=f"{name} {self.sfx}", track_inventory=True, cost_price=10.0,
        ))[0]
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _receive(self, variant, location, quantity):
        with as_company(self.company.id):
            await get_model("TransferMove").record(
                product_variant=variant, quantity=quantity, source_location=self.supplier,
                dest_location=location, move_type="Receipt", unit_cost=10.0, origin="TEST",
            )

    async def _ship(self, variant, location, quantity):
        with as_company(self.company.id):
            await get_model("TransferMove").record(
                product_variant=variant, quantity=quantity, source_location=location,
                dest_location=self.customer, move_type="Delivery", origin="TEST",
            )

    async def _on_hand(self, variant, location):
        return await get_model("StockLevel").filter(
            product_variant=variant.id, location=location.id,
        ).sum("quantity") or 0

    async def _count(self, **vals):
        with as_company(self.company.id):
            count = (await get_model("InventoryCount").create(
                name="Cycle Test", location=self.stock, assigned_to=await self.ensure_admin_user(),
                include_zero_stock=False, **vals,
            ))[0]
            await count.action_start()
        return count

    async def _lines(self, count):
        return await get_model("InventoryCountLine").filter(inventory_count=count.id).order_by("id ASC").all()

    async def _validate(self, count):
        with as_company(self.company.id):
            count = await get_model("InventoryCount").filter(id=count.id).first()
            return await count.action_validate()


class TestWholeBinCounts(CycleCountingBase):
    async def test_a_location_count_covers_every_bin_under_it(self):
        await self._receive(self.widget, self.bin_a, 4)
        await self._receive(self.gadget, self.bin_b, 6)
        count = await self._count(count_type="Full")
        placed = {(l.location_id, l.product_variant_id): l for l in await self._lines(count)}
        self.assertIn((self.bin_a.id, self.widget.id), placed)
        self.assertIn((self.bin_b.id, self.gadget.id), placed)

        # The adjustment lands in the bin it was counted in, not the parent location.
        await placed[(self.bin_b.id, self.gadget.id)].update(counted_qty=5)
        await placed[(self.bin_a.id, self.widget.id)].update(counted_qty=4)
        await self._validate(count)
        self.assertEqual(await self._on_hand(self.gadget, self.bin_b), 5)
        self.assertEqual(await self._on_hand(self.gadget, self.stock), 0)

    async def test_chosen_bins_are_counted_whole_and_alone(self):
        await self._receive(self.widget, self.bin_a, 4)
        await self._receive(self.gadget, self.bin_a, 2)  # in the bin, not "expected" by product
        await self._receive(self.gadget, self.bin_b, 6)
        count = await self._count(count_type="Partial", bins=[["link", [self.bin_a.id]]])
        placed = {(l.location_id, l.product_variant_id) for l in await self._lines(count)}
        self.assertEqual(placed, {(self.bin_a.id, self.widget.id), (self.bin_a.id, self.gadget.id)})

    async def test_freezing_a_location_freezes_its_bins(self):
        InventoryCount = get_model("InventoryCount")
        await self._count(count_type="Full", freeze_stock=True)
        frozen = await InventoryCount.frozen_location_ids([self.bin_a.id, self.customer.id])
        self.assertEqual(frozen, {self.bin_a.id})

    async def test_a_line_added_by_hand_is_placed_in_the_count_location(self):
        count = await self._count(count_type="Full")
        line = (await get_model("InventoryCountLine").create(
            inventory_count=count.id, product_variant=self.widget.id, counted_qty=1,
        ))[0]
        self.assertEqual(line.location_id, self.stock.id)

    async def test_lines_written_before_bins_take_their_count_location(self):
        count = await self._count(count_type="Full")
        line = (await get_model("InventoryCountLine").create(
            inventory_count=count.id, product_variant=self.widget.id, counted_qty=1,
        ))[0]
        await get_model("InventoryCountLine").flush("InventoryCountLine")
        await self.env.conn.execute("UPDATE inventorycountline SET location_id = NULL WHERE id = $1", line.id)
        await place_count_lines_in_their_location(self.env)
        await place_count_lines_in_their_location(self.env)  # idempotent
        self.assertEqual(
            await self.env.conn.fetchval("SELECT location_id FROM inventorycountline WHERE id = $1", line.id),
            self.stock.id,
        )


class TestBlindCountAndRecount(CycleCountingBase):
    async def test_a_cycle_count_is_never_prefilled(self):
        await self._receive(self.widget, self.bin_a, 4)
        count = await self._count(count_type="Cycle", default_current_stock=True)
        self.assertEqual([l.counted_qty for l in await self._lines(count)], [0])

    async def test_a_mismatch_is_counted_again_and_the_second_count_stands(self):
        await self._receive(self.widget, self.bin_a, 10)
        count = await self._count(count_type="Cycle", bins=[["link", [self.bin_a.id]]])
        line = (await self._lines(count))[0]
        await line.update(counted_qty=7)

        outcome = await self._validate(count)
        self.assertEqual(outcome["type"], "notify")
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        self.assertTrue(line.needs_recount)
        self.assertEqual(line.first_count, 7)
        self.assertEqual(await self._on_hand(self.widget, self.bin_a), 10)  # nothing posted

        # Validating again without a recount still waits.
        self.assertEqual((await self._validate(count))["type"], "notify")

        await line.update(counted_qty=8)  # the second count — still not 10, and it stands
        self.assertFalse(line.needs_recount)
        await self._validate(count)
        count = await get_model("InventoryCount").filter(id=count.id).first()
        self.assertEqual(count.state, "Done")
        self.assertEqual(await self._on_hand(self.widget, self.bin_a), 8)
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        self.assertFalse(line.matched)
        self.assertEqual(line.first_count, 7)

    async def test_a_match_validates_at_once_and_is_recorded(self):
        await self._receive(self.widget, self.bin_a, 10)
        count = await self._count(count_type="Cycle", bins=[["link", [self.bin_a.id]]])
        line = (await self._lines(count))[0]
        await line.update(counted_qty=10)
        await self._validate(count)
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        self.assertTrue(line.matched)
        self.assertEqual(line.count_group, "Slow")

    async def test_a_blind_sheet_never_marks_which_lines_are_wrong(self):
        await self._receive(self.widget, self.bin_a, 10)
        count = await self._count(count_type="Cycle", bins=[["link", [self.bin_a.id]]])
        line = (await self._lines(count))[0]
        await line.update(counted_qty=7)
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        self.assertFalse(line.row_color)  # a red row would give the answer away
        await self._validate(count)
        line = await get_model("InventoryCountLine").filter(id=line.id).first()
        self.assertEqual(line.row_color, "orange")  # only the recount is marked

    async def test_a_full_count_is_not_blind(self):
        await self._receive(self.widget, self.bin_a, 10)
        count = await self._count(count_type="Full")
        line = (await self._lines(count))[0]
        await line.update(counted_qty=7)
        await self._validate(count)
        self.assertEqual(await self._on_hand(self.widget, self.bin_a), 7)


class TestRequests(CycleCountingBase):
    async def test_a_pick_that_empties_a_bin_asks_for_it_to_be_confirmed(self):
        CountRequest = get_model("CountRequest")
        await self._receive(self.widget, self.bin_a, 3)
        await self._ship(self.widget, self.bin_a, 1)
        self.assertFalse(await CountRequest.filter(location=self.bin_a.id).exists())
        await self._ship(self.widget, self.bin_a, 2)
        request = await CountRequest.filter(location=self.bin_a.id, product_variant=self.widget.id).first()
        self.assertEqual(request.reason, "Bin Emptied")

        # The next count lists the empty row and answers the request.
        count = await self._count(count_type="Cycle", bins=[["link", [self.bin_a.id]]])
        lines = await self._lines(count)
        self.assertEqual([(l.product_variant_id, l.request_reason, l.expected_qty) for l in lines],
                         [(self.widget.id, "Bin Emptied", 0)])
        await lines[0].update(counted_qty=0)
        await self._validate(count)
        self.assertFalse(await CountRequest.filter(location=self.bin_a.id).exists())

    async def test_nothing_is_asked_while_cycle_counting_is_off(self):
        await self._config(inventory_cycle_counting=False)
        await self._receive(self.widget, self.bin_a, 1)
        await self._ship(self.widget, self.bin_a, 1)
        self.assertFalse(await get_model("CountRequest").filter(location=self.bin_a.id).exists())

    async def test_a_short_pick_asks_for_a_count(self):
        CountRequest = get_model("CountRequest")
        line = await get_model("BatchPickLine").new({
            "product_variant": self.widget, "source_location": self.bin_a, "planned_qty": 5,
        })
        line.shortage_reason = "Not Found"
        await line._request_count_after_shortage()
        request = await CountRequest.filter(location=self.bin_a.id, product_variant=self.widget.id).first()
        self.assertEqual(request.reason, "Short Pick")

        # Damaged goods are not a stock error.
        line.product_variant = self.gadget
        line.shortage_reason = "Damaged"
        await line._request_count_after_shortage()
        self.assertFalse(await CountRequest.filter(product_variant=self.gadget.id).exists())


class TestDailyPlan(CycleCountingBase):
    async def _plan(self, today=None):
        return await get_model("InventoryCount").cycle_count_plan(self.warehouse, today)

    async def test_new_stock_is_due_after_the_top_interval_and_counted_bins_are_not(self):
        await self._config(inventory_count_days_top=30, inventory_count_days_regular=90, inventory_count_days_slow=365)
        await self._receive(self.widget, self.bin_a, 4)
        await self._receive(self.gadget, self.bin_b, 4)
        today = utc_now().date()
        self.assertEqual((await self._plan(today))["rows_due"], 0)
        later = today + timedelta(days=31)
        plan = await self._plan(later)
        self.assertEqual(plan["rows_due"], 2)
        self.assertTrue({self.bin_a.id, self.bin_b.id} >= set(plan["bins"]))
        self.assertTrue(plan["bins"])

        # Counting bin A resets its clock: a Slow product is next due in a year.
        count = await self._count(count_type="Cycle", bins=[["link", [self.bin_a.id]]])
        line = (await self._lines(count))[0]
        await line.update(counted_qty=4)
        await self._validate(count)
        self.assertEqual((await self._plan(later))["rows_due"], 1)

    async def test_the_quota_spreads_the_work(self):
        await self._config(inventory_count_days_top=30, inventory_count_days_regular=90, inventory_count_days_slow=365)
        await self._receive(self.widget, self.bin_a, 4)
        plan = await self._plan()
        # One Slow row: 1/365 of a row a day rounds up to one.
        self.assertEqual(plan["quota"], 1)
        self.assertEqual(len(plan["bins"]), 1)

    async def test_requested_bins_come_first_and_open_counts_are_left_out(self):
        await self._receive(self.widget, self.bin_a, 4)
        await self._receive(self.gadget, self.bin_b, 4)
        await get_model("CountRequest").raise_for(self.bin_b, self.gadget, "Short Pick")
        plan = await self._plan()
        self.assertEqual(plan["bins"][0], self.bin_b.id)

        await self._count(count_type="Cycle", bins=[["link", [self.bin_b.id]]])
        self.assertNotIn(self.bin_b.id, (await self._plan())["bins"])

    async def test_negative_stock_is_counted_first(self):
        await self._receive(self.widget, self.bin_a, 4)
        with as_company(self.company.id):
            await get_model("TransferMove").record(
                product_variant=self.gadget, quantity=2, source_location=self.bin_b,
                dest_location=self.customer, move_type="Delivery", origin="TEST", allow_negative=True,
            )
        self.assertEqual((await self._plan())["bins"][0], self.bin_b.id)

    async def test_start_todays_count_creates_a_started_blind_count(self):
        await self._receive(self.widget, self.bin_a, 4)
        await get_model("CountRequest").raise_for(self.bin_a, self.widget, "Short Pick")
        async with self.act_as_role("inventory_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            with as_company(self.company.id):
                await get_model("InventoryCount").action_start_todays_count()
        count = await get_model("InventoryCount").filter(
            count_type="Cycle", location=self.stock.id,
        ).prefetch_related("bins").first()
        self.assertEqual(count.state, "In Progress")
        self.assertIn(self.bin_a.id, [b.id for b in count.bins])
        lines = await self._lines(count)
        self.assertEqual([(l.product_variant_id, l.request_reason) for l in lines], [(self.widget.id, "Short Pick")])

        # Pressing it again does not count the same bin twice.
        async with self.act_as_role("inventory_manager_group"):
            type(self).env.active_company_ids = [self.company.id]
            with as_company(self.company.id):
                outcome = await get_model("InventoryCount").action_start_todays_count()
        self.assertEqual(
            await get_model("InventoryCount").filter(count_type="Cycle", location=self.stock.id).count(), 1,
        )
        self.assertEqual(outcome["type"], "notify")


class TestClassesAndAccuracy(CycleCountingBase):
    async def _classify(self):
        # The weekly job runs with every company in view; a test acts for its own.
        with as_company(self.company.id):
            await get_model("Product").classify_for_cycle_counting()

    async def _groups(self, *variants):
        rows = await get_model("Product").filter(id__in=[v.product_id for v in variants]).all()
        by_id = {p.id: p.count_group for p in rows}
        return [by_id[v.product_id] for v in variants]

    async def test_a_product_takes_the_better_group_of_value_and_picks(self):
        with as_company(self.company.id):
            slow = await self._product("Slow")
            idle = await self._product("Idle")
        await self._receive(self.widget, self.bin_a, 90)
        await self._ship(self.widget, self.bin_a, 90)       # most value, one pick
        await self._receive(self.gadget, self.bin_a, 10)
        for _ in range(10):
            await self._ship(self.gadget, self.bin_a, 1)    # little value, picked most
        await self._receive(slow, self.bin_a, 1)
        await self._ship(slow, self.bin_a, 1)
        await self._classify()
        self.assertEqual(await self._groups(self.widget, self.gadget, slow, idle), ["Top", "Top", "Regular", "Slow"])

    async def test_without_costs_the_picks_still_rank(self):
        with as_company(self.company.id):
            fast = (await get_model("Product").create(name=f"Fast {self.sfx}", track_inventory=True))[0]
            rare = (await get_model("Product").create(name=f"Rare {self.sfx}", track_inventory=True))[0]
        fast = await get_model("ProductVariant").filter(product=fast.id).first()
        rare = await get_model("ProductVariant").filter(product=rare.id).first()
        for variant, picks in ((fast, 5), (rare, 1)):
            with as_company(self.company.id):
                await get_model("TransferMove").record(
                    product_variant=variant, quantity=picks, source_location=self.supplier,
                    dest_location=self.bin_a, move_type="Receipt", unit_cost=0.0, origin="TEST",
                )
            for _ in range(picks):
                await self._ship(variant, self.bin_a, 1)
        await self._classify()
        self.assertEqual(await self._groups(fast, rare), ["Top", "Regular"])

    async def test_switching_it_on_queues_the_ranking(self):
        # The ranking spans every company (the job runs as the system), so which group this
        # test's product lands in depends on the rest of the database; that the switch
        # queues the ranking, once, is what is pinned here — the ranking itself above.
        await self.run_jobs()  # setUp switched it on, which queued one already
        await self._config(inventory_cycle_counting=False)
        self.assertFalse(await queued_job_keys(["inventory_cycle_count_groups"]))
        await self._config(inventory_cycle_counting=True)
        self.assertTrue(await queued_job_keys(["inventory_cycle_count_groups"]))
        await self._config(inventory_cycle_counting=True)  # already on: nothing more
        await self.run_jobs()
        self.assertFalse(await queued_job_keys(["inventory_cycle_count_groups"]))

    async def test_accuracy_reads_the_first_count(self):
        Overview = get_model("InventoryOverview")
        await self._receive(self.widget, self.bin_a, 10)
        await self._receive(self.gadget, self.bin_b, 10)
        count = await self._count(count_type="Cycle")
        for line in await self._lines(count):
            await line.update(counted_qty=10 if line.product_variant_id == self.widget.id else 9)
        await self._validate(count)  # gadget sent back for a recount
        for line in await self._lines(count):
            if line.needs_recount:
                await line.update(counted_qty=10)  # agrees the second time
        await self._validate(count)
        figures = await Overview._compute_cycle_counting(self.warehouse.id, None)
        self.assertEqual(figures["count_accuracy"], 50)
        self.assertEqual(figures["count_accuracy_by_group"], [{"group": "Slow", "Accuracy": 50}])
