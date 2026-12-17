# SPDX-License-Identifier: Apache-2.0
"""A routing can branch: two operations that feed a third and run at the same time.

Before this the routing was a list. Two subassemblies prepared in parallel had to be
numbered one after the other, so the schedule showed them running back to back on
machines that were both free, and the assembly step that consumed them was released the
moment the FIRST of them finished — with the other half of its parts still unmade.
"""

from datetime import timedelta
from pathlib import Path

from fullfinity.engine.base import ConfigurationError, get_model, UserError, ValidationError
from fullfinity.engine.utils import utc_now
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class BranchingRoutingBase(MRPTestBase):
    """A bill whose two prep operations both feed a final assembly."""

    async def setUp(self):
        await super().setUp()
        BomOperation = get_model("BomOperation")
        WorkCenter = get_model("WorkCenter")

        self.wc_prep = await WorkCenter.create(
            name="Prep Bench",
            capacity=1.0,
            cost_per_hour=20.0,
            company=self.company,
            currency=self.currency,
        )

        # op_assembly (seq 10, Assembly Station) and op_quality (seq 20, Quality Check)
        # come from the base fixture; add a second prep step alongside the first.
        self.op_prep = await BomOperation.create(
            bom=self.bom,
            name="Prepare Housing",
            sequence=15,
            work_center=self.wc_prep,
            setup_time=0.0,
            duration_per_unit=6.0,
            cleanup_time=0.0,
        )
        # Quality waits for BOTH prep steps; the two prep steps wait for nothing.
        await self.op_quality.update(
            blocked_by=[["link", [self.op_assembly.id, self.op_prep.id]]]
        )

    async def _work_orders(self, mo):
        WorkOrder = get_model("WorkOrder")
        return await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()

    async def _by_name(self, mo):
        return {wo.name: wo for wo in await self._work_orders(mo)}


class TestTheRoutingDeclaresItsShape(BranchingRoutingBase):

    async def test_dependencies_reach_the_work_orders(self):
        mo = await self._create_and_confirm_mo(quantity=2.0)
        orders = await self._by_name(mo)
        quality = orders["Quality Check"]
        await quality.fetch_related("blocked_by")
        self.assertEqual(
            {p.name for p in quality.blocked_by},
            {"Assembly", "Prepare Housing"},
        )

    async def test_an_operation_cannot_wait_for_itself(self):
        BomOperation = get_model("BomOperation")
        loop = await BomOperation.create(
            bom=self.bom, name="Loop", sequence=30, work_center=self.wc_prep,
            duration_per_unit=1.0,
        )
        with self.assertRaises(ValidationError):
            await loop.update(blocked_by=[["link", [loop.id]]])

    async def test_a_cycle_through_another_operation_is_refused(self):
        with self.assertRaises(ValidationError):
            await self.op_assembly.update(blocked_by=[["link", [self.op_quality.id]]])

    async def test_an_operation_of_another_bill_cannot_be_named(self):
        Bom = get_model("Bom")
        BomOperation = get_model("BomOperation")
        other_bom = await Bom.create(product=self.comp_a_product, quantity=1.0)
        stranger = await BomOperation.create(
            bom=other_bom, name="Elsewhere", sequence=10,
            work_center=self.wc_prep, duration_per_unit=1.0,
        )
        with self.assertRaises(ValidationError):
            await self.op_quality.update(blocked_by=[["link", [stranger.id]]])


    async def test_a_duplicated_bill_waits_on_its_own_operations(self):
        """Duplicating a bill copies its routing's shape onto the COPY's operations. The copy
        used to be linked to the original's operations, which the same-bill rule refused —
        so a bill with any dependency could not be duplicated at all."""
        BomOperation = get_model("BomOperation")
        copy = await self.bom.clone()
        ops = {o.name: o for o in await BomOperation.filter(bom=copy.id).prefetch_related(
            "blocked_by").all()}
        self.assertEqual(
            {p.id for p in ops["Quality Check"].blocked_by},
            {ops["Assembly"].id, ops["Prepare Housing"].id},
        )
        original = await BomOperation.filter(id=self.op_quality.id).prefetch_related("blocked_by").first()
        self.assertEqual(
            {p.id for p in original.blocked_by}, {self.op_assembly.id, self.op_prep.id})

class TestReleasingWork(BranchingRoutingBase):

    async def test_finishing_one_feed_does_not_release_the_step_it_feeds(self):
        """The assembly step needs both halves; releasing it early is what put an
        operator in front of a bench with nothing to fit."""
        mo = await self._create_and_confirm_mo(quantity=2.0)
        orders = await self._by_name(mo)

        await orders["Assembly"].action_start()
        await orders["Assembly"].action_done()

        quality = (await self._by_name(mo))["Quality Check"]
        self.assertEqual(quality.state, "Pending")

    async def test_finishing_the_last_feed_releases_it(self):
        mo = await self._create_and_confirm_mo(quantity=2.0)
        orders = await self._by_name(mo)

        await orders["Assembly"].action_start()
        await orders["Assembly"].action_done()
        await orders["Prepare Housing"].action_start()
        await orders["Prepare Housing"].action_done()

        quality = (await self._by_name(mo))["Quality Check"]
        self.assertEqual(quality.state, "Ready")

    async def test_a_blocked_operation_refuses_to_start(self):
        mo = await self._create_and_confirm_mo(quantity=2.0)
        quality = (await self._by_name(mo))["Quality Check"]
        with self.assertRaises(UserError):
            await quality.action_start()



class TestSchedulingABranch(BranchingRoutingBase):

    async def test_parallel_operations_are_planned_at_the_same_time(self):
        """Two free machines should both be working — the old running cursor made every
        operation wait for whichever happened to be placed before it."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        orders = await self._by_name(mo)
        assembly, prep = orders["Assembly"], orders["Prepare Housing"]
        self.assertLess(
            prep.scheduled_start, assembly.scheduled_end,
            "two operations on different machines, waiting for nothing, were queued",
        )

    async def test_the_step_they_feed_starts_after_both(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        orders = await self._by_name(mo)
        quality = orders["Quality Check"]
        for feed in ("Assembly", "Prepare Housing"):
            self.assertGreaterEqual(
                quality.scheduled_start, orders[feed].scheduled_end,
                f"Quality Check was planned to start before {feed} finishes",
            )

    async def test_the_order_finishes_when_its_last_operation_does(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        mo = await ManufacturingOrder.filter(id=mo.id).first()
        latest = max(wo.scheduled_end for wo in await self._work_orders(mo))
        self.assertEqual(mo.scheduled_end, latest)

    async def test_the_finish_holds_on_a_database_not_running_in_utc(self):
        """Datetimes are stored as naive UTC in `timestamp` columns. The batched write cast them
        as `timestamptz`, which Postgres converts back through the SESSION's zone — so on a
        self-hosted database left on local time the planned finish moved by the offset (eleven
        hours, here) without a word. CI's database is on UTC; this sets the session itself."""
        conn = self.env.conn
        previous = await conn.fetchval("SHOW timezone")
        await conn.execute("SET TIME ZONE 'Asia/Kolkata'")
        try:
            await self.test_the_order_finishes_when_its_last_operation_does()
        finally:
            await conn.execute(f"SET TIME ZONE '{previous}'")


class TestMovingABarOnTheBoard(BranchingRoutingBase):

    async def test_a_drag_carries_what_depends_on_it(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        orders = await self._by_name(mo)
        assembly, quality = orders["Assembly"], orders["Quality Check"]
        quality_start_before = quality.scheduled_start

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start + timedelta(days=1),
            scheduled_end=assembly.scheduled_end + timedelta(days=1),
        )

        moved_quality = await WorkOrder.filter(id=quality.id).first()
        self.assertGreater(moved_quality.scheduled_start, quality_start_before)

    async def test_a_drag_leaves_a_parallel_operation_alone(self):
        """Prep does not depend on Assembly, so it has no reason to move because
        Assembly did — "everything with a higher sequence" moved it anyway."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        orders = await self._by_name(mo)
        assembly, prep = orders["Assembly"], orders["Prepare Housing"]
        prep_start_before = prep.scheduled_start

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start + timedelta(days=1),
            scheduled_end=assembly.scheduled_end + timedelta(days=1),
        )

        unmoved_prep = await WorkOrder.filter(id=prep.id).first()
        self.assertEqual(unmoved_prep.scheduled_start, prep_start_before)

    async def test_a_drop_before_a_feed_is_clamped_behind_the_LATEST_of_them(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=2.0, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()

        orders = await self._by_name(mo)
        quality = orders["Quality Check"]
        latest_feed_end = max(
            orders["Assembly"].scheduled_end, orders["Prepare Housing"].scheduled_end
        )

        await quality.gantt_reschedule(
            scheduled_start=orders["Assembly"].scheduled_start,
            scheduled_end=orders["Assembly"].scheduled_start + timedelta(minutes=30),
        )

        clamped = await WorkOrder.filter(id=quality.id).first()
        self.assertGreaterEqual(clamped.scheduled_start, latest_feed_end)


class TestASequentialRoutingIsUnchanged(MRPTestBase):
    """The base fixture's bill declares no dependencies at all."""

    async def test_the_floor_may_still_work_out_of_order(self):
        """A routing that only numbers its operations has always allowed this: the
        numbering is a running order, not a rule. Quietly forbidding it now would break
        shops that rely on it, which is why only a DECLARED dependency is enforced.
        """
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by(
            "sequence DESC"
        ).all()

        await orders[0].action_start()  # the LAST operation, started first

        self.assertEqual(
            (await WorkOrder.filter(id=orders[0].id).first()).state, "In Progress"
        )

    async def test_finishing_one_releases_the_next(self):
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by(
            "sequence ASC"
        ).all()

        await orders[0].action_start()
        await orders[0].action_done()

        self.assertEqual((await WorkOrder.filter(id=orders[1].id).first()).state, "Ready")

    async def test_its_length_is_still_the_sum_of_its_operations(self):
        """Nothing about an undeclared routing changed: 5+(10*5)+5 then 2+(5*5)+2."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_mo(quantity=5.0)
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        await mo.compute_scheduled_end()

        minutes = (mo.scheduled_end - mo.scheduled_start).total_seconds() / 60.0
        self.assertAlmostEqual(minutes, 89.0, places=0)


class TestTheRescheduleModes(BranchingRoutingBase):
    """What a planner may choose to happen downstream of the bar they dragged.

    The three modes exist because there is no single right answer: pushing a job out
    whole, absorbing a delay into slack, and moving one operation to fix the rest by
    hand are all real intentions, and a board that silently assumes one of them is
    wrong two-thirds of the time.
    """

    async def _planned(self, quantity=2.0):
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_and_confirm_mo(quantity=quantity, scheduled_start=utc_now())
        await ManufacturingOrder.run_scheduled_planning()
        return mo

    async def test_the_declared_modes_are_the_ones_the_method_accepts(self):
        """The picker's list lives in the view YAML and the dispatch lives in Python.
        Nothing at runtime compares them: a mode declared but not implemented offers
        the planner a choice that raises, and one implemented but not declared can
        never be picked. So the two are pinned to each other here.
        """
        import yaml

        path = (
            Path(__file__).resolve().parents[3]
            / "enterprise/mrp_capacity/views/mrp_capacity_views.yaml"
        )
        records = yaml.safe_load(path.read_text())
        gantt = next(r for r in records if r.get("identifier") == "wo_gantt_view")
        declared = gantt["arch"][0]["reschedule_modes"]

        WorkOrder = get_model("WorkOrder")
        self.assertEqual(list(declared), list(WorkOrder.RESCHEDULE_MODES))

    async def test_an_unknown_mode_is_refused_rather_than_guessed_at(self):
        mo = await self._planned()
        assembly = (await self._by_name(mo))["Assembly"]

        with self.assertRaises(ConfigurationError):
            await assembly.gantt_reschedule(
                scheduled_start=assembly.scheduled_start,
                scheduled_end=assembly.scheduled_end,
                mode="Auto-Reschedule (Keep Buffer)",
            )

    async def test_move_only_this_leaves_the_tail_where_it_was(self):
        WorkOrder = get_model("WorkOrder")
        mo = await self._planned()
        orders = await self._by_name(mo)
        assembly, quality = orders["Assembly"], orders["Quality Check"]
        quality_before = quality.scheduled_start

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start + timedelta(days=1),
            scheduled_end=assembly.scheduled_end + timedelta(days=1),
            mode="Move Only This",
        )

        unmoved = await WorkOrder.filter(id=quality.id).first()
        self.assertEqual(unmoved.scheduled_start, quality_before)

    async def test_move_only_this_reports_the_links_it_broke(self):
        """The mode is only defensible because the damage is visible — the board draws
        the broken arrow, and it draws it from what this reports."""
        mo = await self._planned()
        orders = await self._by_name(mo)
        assembly, quality = orders["Assembly"], orders["Quality Check"]

        result = await assembly.gantt_reschedule(
            scheduled_start=quality.scheduled_start + timedelta(hours=1),
            scheduled_end=quality.scheduled_end + timedelta(hours=1),
            mode="Move Only This",
        )

        self.assertEqual(result["color"], "orange")
        self.assertIn({"from": assembly.id, "to": quality.id}, result["violations"])

    async def test_move_only_this_is_not_clamped_behind_its_predecessor(self):
        """Every other mode clamps a drop that would start before the work feeding it.
        This one takes the drop literally: the planner said where, and is told what it
        cost."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._planned()
        orders = await self._by_name(mo)
        quality, assembly = orders["Quality Check"], orders["Assembly"]
        dropped_at = assembly.scheduled_start

        await quality.gantt_reschedule(
            scheduled_start=dropped_at,
            scheduled_end=dropped_at + timedelta(minutes=30),
            mode="Move Only This",
        )

        moved = await WorkOrder.filter(id=quality.id).first()
        self.assertEqual(moved.scheduled_start, dropped_at)

    async def test_shifting_a_chain_earlier_can_break_a_link_it_did_not_move(self):
        """The reason Re-plan exists, stated as the failure it fixes.

        Assembly and Prepare Housing both feed Quality. Pulling Assembly a day earlier
        and carrying its tail by the same delta drags Quality back with it — but Prep
        did not move, so Quality now starts before half its parts are made.
        """
        WorkOrder = get_model("WorkOrder")
        mo = await self._planned()
        orders = await self._by_name(mo)
        assembly, prep = orders["Assembly"], orders["Prepare Housing"]

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start - timedelta(days=1),
            scheduled_end=assembly.scheduled_end - timedelta(days=1),
            mode="Shift the Chain",
        )

        quality = await WorkOrder.filter(id=orders["Quality Check"].id).first()
        self.assertLess(quality.scheduled_start, prep.scheduled_end)

    async def test_replanning_the_tail_keeps_every_feed_satisfied(self):
        """The same drag under Re-plan: Quality is re-derived from what actually feeds
        it, so it stays behind the LATER of its two predecessors instead of following
        the one that moved."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._planned()
        orders = await self._by_name(mo)
        assembly, prep = orders["Assembly"], orders["Prepare Housing"]

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start - timedelta(days=1),
            scheduled_end=assembly.scheduled_end - timedelta(days=1),
            mode="Re-plan What Follows",
        )

        moved_assembly = await WorkOrder.filter(id=assembly.id).first()
        quality = await WorkOrder.filter(id=orders["Quality Check"].id).first()
        latest_feed_end = max(moved_assembly.scheduled_end, prep.scheduled_end)
        self.assertGreaterEqual(quality.scheduled_start, latest_feed_end)

    async def test_replanning_leaves_a_parallel_operation_alone(self):
        WorkOrder = get_model("WorkOrder")
        mo = await self._planned()
        orders = await self._by_name(mo)
        assembly, prep = orders["Assembly"], orders["Prepare Housing"]
        prep_before = (prep.scheduled_start, prep.scheduled_end)

        await assembly.gantt_reschedule(
            scheduled_start=assembly.scheduled_start + timedelta(days=1),
            scheduled_end=assembly.scheduled_end + timedelta(days=1),
            mode="Re-plan What Follows",
        )

        unmoved = await WorkOrder.filter(id=prep.id).first()
        self.assertEqual((unmoved.scheduled_start, unmoved.scheduled_end), prep_before)
