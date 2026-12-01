# SPDX-License-Identifier: Apache-2.0
"""The Production Scheduling cron must actually run.

It is the entry point nothing called in a test — `_schedule_forward` was covered, the
cron method that loads the orders and drives it was not. Loading a page of orders and
hydrating it is where it broke, so the test has to start from the cron.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_scheduled_planning_cron"
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestScheduledPlanningCron(MRPTestBase):
    async def test_cron_schedules_confirmed_orders(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        mo = await self._create_and_confirm_mo(quantity=5.0)

        await ManufacturingOrder.run_scheduled_planning()

        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()
        self.assertTrue(work_orders, "the confirmed order has work orders to schedule")
        for wo in work_orders:
            self.assertIsNotNone(wo.scheduled_start, "the cron assigns a start to every work order")
            self.assertIsNotNone(wo.scheduled_end)
