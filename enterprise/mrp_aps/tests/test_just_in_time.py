# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Placing a routing back from the date it is owed.

The solver decides the ORDER work runs in; placement decides WHEN. Placement has always
been as-early-as-possible, and the objective — minimise lateness — has no opinion about
finishing early, so a shop with any slack in its lead times builds everything at the
front of the window and lets it sit finished on the floor. Just In Time places the same
sequence back from each order's deadline instead.

The proposal is still only a proposal: nothing is written to the work orders until
somebody applies it.
"""

from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now
from fullfinity.enterprise.mrp_aps.tests.test_mrp_aps import TestMrpAps


class TestJustInTimePlacement(TestMrpAps):

    async def _lines(self, scenario):
        Line = get_model("SchedulingScenarioLine")
        return await Line.filter(scenario=scenario.id).order_by("proposed_start ASC").all()

    async def _solved(self, direction):
        scenario = (await self.Scenario.create(
            name="S", reference="Test", direction=direction
        ))[0]
        await scenario.action_solve()
        return await self.Scenario.filter(id=scenario.id).first()

    async def test_work_is_placed_against_the_deadline_not_against_today(self):
        """The whole point: a week of slack should leave the work at the END of it."""
        due = utc_now() + timedelta(days=7)
        mo = await self._confirm_mo()
        await mo.update(date_deadline=due)

        scenario = await self._solved("Just In Time")
        line = (await self._lines(scenario))[0]

        self.assertLessEqual(line.proposed_end, due)
        self.assertGreater(
            line.proposed_start,
            utc_now() + timedelta(days=3),
            "an order due in a week was still planned at the front of the window",
        )

    async def test_as_soon_as_possible_still_fills_the_front(self):
        """The default is unchanged — this is a mode, not a new behaviour for everyone."""
        due = utc_now() + timedelta(days=7)
        mo = await self._confirm_mo()
        await mo.update(date_deadline=due)

        scenario = await self._solved("As Soon As Possible")
        line = (await self._lines(scenario))[0]

        self.assertLess(line.proposed_start, utc_now() + timedelta(days=2))

    async def test_an_order_with_no_deadline_is_placed_as_soon_as_possible(self):
        """It owes nobody a date, so there is nothing to work back from."""
        await self._confirm_mo()

        scenario = await self._solved("Just In Time")
        line = (await self._lines(scenario))[0]

        self.assertLess(line.proposed_start, utc_now() + timedelta(days=2))

    async def test_an_order_that_cannot_make_its_date_starts_now(self):
        """Working back from a deadline already gone lands in the past, which is not a
        schedule anybody can run. That order is late; the honest answer is start now."""
        mo = await self._confirm_mo()
        await mo.update(date_deadline=utc_now() - timedelta(days=2))

        scenario = await self._solved("Just In Time")
        line = (await self._lines(scenario))[0]

        self.assertGreaterEqual(
            line.proposed_start,
            utc_now() - timedelta(minutes=5),
            "backward placement proposed a start date in the past",
        )

    async def test_two_orders_on_one_machine_still_do_not_overlap(self):
        """Placing late must not place two things in the same slot — the machine holds
        one job whichever direction the planner fills it from."""
        due = utc_now() + timedelta(days=7)
        first = await self._confirm_mo()
        second = await self._confirm_mo()
        await first.update(date_deadline=due)
        await second.update(date_deadline=due)

        scenario = await self._solved("Just In Time")
        lines = await self._lines(scenario)

        self.assertEqual(len(lines), 2)
        self.assertLessEqual(lines[0].proposed_end, lines[1].proposed_start)

    async def test_applying_a_just_in_time_proposal_writes_the_dates(self):
        due = utc_now() + timedelta(days=7)
        mo = await self._confirm_mo()
        await mo.update(date_deadline=due)

        scenario = await self._solved("Just In Time")
        await scenario.action_apply_schedule()

        line = (await self._lines(scenario))[0]
        wo = await self.WorkOrder.filter(id=line.work_order_id).first()
        self.assertEqual(wo.scheduled_start, line.proposed_start)
        self.assertEqual(wo.scheduled_end, line.proposed_end)


class TestLatenessIsMeasuredAgainstTheDeadline(TestMrpAps):

    async def test_an_order_finishing_after_its_deadline_reports_lateness(self):
        """Lateness used to be measured against `scheduled_end`, which the order derives
        from its own start — so it was close to asking whether the plan matches itself."""
        mo = await self._confirm_mo()
        await mo.update(date_deadline=utc_now() - timedelta(days=1))

        scenario = (await self.Scenario.create(name="S", reference="Test"))[0]
        await scenario.action_solve()
        scenario = await self.Scenario.filter(id=scenario.id).first()

        self.assertGreater(
            scenario.total_lateness, 0,
            "an order already past its deadline should report lateness",
        )
