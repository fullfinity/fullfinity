# SPDX-License-Identifier: Apache-2.0
"""A work centre can only run as much at once as it has units for.

The scheduler, the load board and the Schedule board's drag all ask the same question —
"when is this work centre free?" — and before these tests each of them answered it
differently: the planner read the calendar and ignored every booking, the load board
divided by one machine's hours however many units the centre had, and the drag stacked
bars wherever they were dropped. `capacity` was a declared, validated, required field
that no code read.
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now

from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


def _dt(day, hour):
    return datetime(2026, 3, day, hour, 0)


class TestSaturatedBands(MRPTestBase):
    """The concurrency sweep behind every capacity answer."""

    def _bands(self, pairs, capacity):
        WorkSchedule = get_model("WorkSchedule")
        return WorkSchedule.saturated_bands([list(p) for p in pairs], capacity)

    async def test_one_unit_is_busy_for_every_booking(self):
        bands = self._bands([(_dt(2, 9), _dt(2, 11))], capacity=1)
        self.assertEqual(bands, [[_dt(2, 9), _dt(2, 11)]])

    async def test_two_units_are_free_while_only_one_is_taken(self):
        """One booking on a two-unit centre blocks nothing — this is the whole point of
        the field, and the reason a load board that ignored it read 200%."""
        self.assertEqual(self._bands([(_dt(2, 9), _dt(2, 11))], capacity=2), [])

    async def test_two_units_saturate_only_where_both_overlap(self):
        bands = self._bands(
            [(_dt(2, 9), _dt(2, 12)), (_dt(2, 10), _dt(2, 11))], capacity=2
        )
        self.assertEqual(bands, [[_dt(2, 10), _dt(2, 11)]])

    async def test_back_to_back_bookings_do_not_stack(self):
        """An operation ending exactly when the next starts must not read as two at
        once — otherwise a full routing reports its own work centre as overloaded."""
        self.assertEqual(
            self._bands([(_dt(2, 9), _dt(2, 10)), (_dt(2, 10), _dt(2, 11))], capacity=2),
            [],
        )

    async def test_overlapping_bands_are_merged(self):
        bands = self._bands(
            [(_dt(2, 9), _dt(2, 11)), (_dt(2, 10), _dt(2, 13))], capacity=1
        )
        self.assertEqual(bands, [[_dt(2, 9), _dt(2, 13)]])


class TestSchedulerRespectsCapacity(MRPTestBase):
    """Two orders through one machine cannot happen at the same time."""

    async def _scheduled_bands(self, mo):
        WorkOrder = get_model("WorkOrder")
        wos = await WorkOrder.filter(
            manufacturing_order=mo.id, work_center=self.wc_assembly.id
        ).all()
        return [(wo.scheduled_start, wo.scheduled_end) for wo in wos]

    async def test_two_orders_do_not_share_a_single_unit_work_centre(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        start = utc_now()
        first = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        second = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)

        await ManufacturingOrder.run_scheduled_planning()

        (a_start, a_end), = await self._scheduled_bands(
            await ManufacturingOrder.filter(id=first.id).first()
        )
        (b_start, b_end), = await self._scheduled_bands(
            await ManufacturingOrder.filter(id=second.id).first()
        )
        self.assertTrue(
            a_end <= b_start or b_end <= a_start,
            f"Assembly ran two orders at once: {a_start}–{a_end} and {b_start}–{b_end}",
        )

    async def test_a_two_unit_work_centre_runs_two_orders_at_once(self):
        """Capacity is not a ban on concurrency — it is the count of it."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        await self.wc_assembly.update(capacity=2.0)
        start = utc_now()
        first = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        second = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)

        await ManufacturingOrder.run_scheduled_planning()

        (a_start, a_end), = await self._scheduled_bands(
            await ManufacturingOrder.filter(id=first.id).first()
        )
        (b_start, _b_end), = await self._scheduled_bands(
            await ManufacturingOrder.filter(id=second.id).first()
        )
        self.assertLess(b_start, a_end)

    async def test_replanning_does_not_push_an_order_past_itself(self):
        """An operation must ignore its OWN booking while being placed, or every run of
        the planner walks it another slot down the calendar."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        start = utc_now()
        mo = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)

        await ManufacturingOrder.run_scheduled_planning()
        first_pass = await self._scheduled_bands(mo)
        await ManufacturingOrder.run_scheduled_planning()
        second_pass = await self._scheduled_bands(mo)

        self.assertEqual(first_pass, second_pass)

    async def test_an_operation_under_way_is_an_obstacle_not_a_candidate(self):
        """In-progress work holds its slot: the planner works around it, never moves it."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        start = utc_now()
        running = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        wo = await WorkOrder.filter(
            manufacturing_order=running.id, work_center=self.wc_assembly.id
        ).first()
        await wo.update(
            state="In Progress",
            scheduled_start=start,
            scheduled_end=start + timedelta(hours=4),
        )

        queued = await self._create_and_confirm_mo(quantity=5.0, scheduled_start=start)
        await ManufacturingOrder.run_scheduled_planning()

        held = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(held.scheduled_end, start + timedelta(hours=4))
        (q_start, _q_end), = await self._scheduled_bands(queued)
        self.assertGreaterEqual(q_start, held.scheduled_end)


class TestPlanningOrder(MRPTestBase):
    """Sub-assemblies are planned before whatever consumes them, at any depth."""

    async def test_a_three_level_chain_is_planned_deepest_first(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        top = await self._create_mo(quantity=1.0)
        middle = await self._create_mo(quantity=1.0, parent_manufacturing_order=top)
        bottom = await self._create_mo(quantity=1.0, parent_manufacturing_order=middle)

        ordered = ManufacturingOrder._planning_order([top, middle, bottom])
        positions = {mo.id: i for i, mo in enumerate(ordered)}

        self.assertLess(positions[bottom.id], positions[middle.id])
        self.assertLess(positions[middle.id], positions[top.id])

    async def test_orders_outside_the_batch_do_not_reorder_it(self):
        """A parent that is not being planned leaves its child a root here."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        absent_parent = await self._create_mo(quantity=1.0)
        child = await self._create_mo(quantity=1.0, parent_manufacturing_order=absent_parent)
        other = await self._create_mo(quantity=1.0)

        ordered = ManufacturingOrder._planning_order([child, other])
        self.assertEqual([mo.id for mo in ordered], [child.id, other.id])


class TestCapacityReadings(MRPTestBase):
    """What the load board and the rough-cut check read."""

    async def test_gross_minutes_scale_with_the_number_of_units(self):
        today = utc_now().date()
        one_unit = await self.wc_assembly.available_minutes_range(
            today, today + timedelta(days=1)
        )
        await self.wc_assembly.update(capacity=3.0)
        three_units = await self.wc_assembly.available_minutes_range(
            today, today + timedelta(days=1)
        )
        self.assertEqual(three_units["gross"], one_unit["gross"] * 3)

    async def test_free_minutes_are_answerable_at_all(self):
        """This read used to filter on a lookup the ORM does not have, so the only code
        that subtracted booked work from capacity could not run."""
        today = utc_now().date()
        free = await self.wc_assembly.get_available_minutes_on_date(today)
        self.assertGreaterEqual(free, 0)

    async def test_booked_minutes_are_clipped_to_the_window(self):
        """An operation straddling a bucket edge counts against each bucket for the part
        that falls in it — so a load board's columns still add up to the operation."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        wo = await WorkOrder.filter(
            manufacturing_order=mo.id, work_center=self.wc_assembly.id
        ).first()
        day = datetime(2026, 3, 2)
        await wo.update(
            state="Ready",
            scheduled_start=day + timedelta(hours=23),
            scheduled_end=day + timedelta(hours=25),
        )

        first_day = await self.wc_assembly.available_minutes_range(
            day.date(), day.date() + timedelta(days=1)
        )
        second_day = await self.wc_assembly.available_minutes_range(
            day.date() + timedelta(days=1), day.date() + timedelta(days=2)
        )
        self.assertEqual(first_day["booked"], 60)
        self.assertEqual(second_day["booked"], 60)


class TestBoardDragRespectsCapacity(MRPTestBase):
    """Dragging a bar onto a full machine draws a schedule the shop cannot run."""

    async def test_a_drop_onto_a_full_work_centre_lands_at_the_next_free_slot(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")
        day = datetime(2026, 3, 2)

        occupied = await self._create_and_confirm_mo(quantity=1.0)
        held = await WorkOrder.filter(
            manufacturing_order=occupied.id, work_center=self.wc_assembly.id
        ).first()
        await held.update(
            state="Ready",
            scheduled_start=day + timedelta(hours=9),
            scheduled_end=day + timedelta(hours=12),
        )

        mover = await self._create_and_confirm_mo(quantity=1.0)
        dragged = await WorkOrder.filter(
            manufacturing_order=mover.id, work_center=self.wc_assembly.id
        ).first()
        await dragged.update(
            state="Ready",
            scheduled_start=day + timedelta(hours=15),
            scheduled_end=day + timedelta(hours=16),
        )

        result = await dragged.gantt_reschedule(
            scheduled_start=day + timedelta(hours=10),
            scheduled_end=day + timedelta(hours=11),
        )

        moved = await WorkOrder.filter(id=dragged.id).first()
        self.assertEqual(moved.scheduled_start, day + timedelta(hours=12))
        self.assertEqual(moved.scheduled_end, day + timedelta(hours=13))
        self.assertIn("full", result["message"].lower())

    async def test_a_drop_onto_free_time_is_honoured_exactly(self):
        WorkOrder = get_model("WorkOrder")
        day = datetime(2026, 3, 2)
        mo = await self._create_and_confirm_mo(quantity=1.0)
        wo = await WorkOrder.filter(
            manufacturing_order=mo.id, work_center=self.wc_assembly.id
        ).first()
        await wo.update(
            state="Ready",
            scheduled_start=day + timedelta(hours=9),
            scheduled_end=day + timedelta(hours=10),
        )

        await wo.gantt_reschedule(
            scheduled_start=day + timedelta(hours=14),
            scheduled_end=day + timedelta(hours=15),
        )

        moved = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(moved.scheduled_start, day + timedelta(hours=14))
