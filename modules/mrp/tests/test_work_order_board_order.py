# SPDX-License-Identifier: Apache-2.0
"""The Work Orders board reads in the order the work is planned to run.

The model's own order (manufacturing order, then operation) is the ROUTING order — right for
an order's operations tab, where a person drags operations into sequence — but on the shop's
board it scattered cards by order number, so a card that changed status landed wherever its
order happened to sort. The board declares its own `order_by` (scheduled start first), and
the server sorts each column by it.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k test_work_order_board_order
"""
from datetime import timedelta

from fullfinity.engine.api.api import QueryPayload, run_model_query
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestWorkOrderBoardOrder(MRPTestBase):
    async def _board_order(self):
        view = await get_model("UiView").filter(identifier="work_order_kanban_view").first()
        root = next(node for node in view.arch if isinstance(node, dict) and "order_by" in node)
        return root["order_by"]

    async def test_a_column_reads_by_scheduled_start_not_by_order(self):
        WorkOrder = get_model("WorkOrder")
        first = await self._create_and_confirm_mo()
        second = await self._create_and_confirm_mo()
        early, late = utc_now() + timedelta(days=1), utc_now() + timedelta(days=3)
        # The later order's operations run first; the earlier order's run later.
        await WorkOrder.filter(manufacturing_order=second.id).update(scheduled_start=early)
        await WorkOrder.filter(manufacturing_order=first.id).update(scheduled_start=late)
        await WorkOrder.flush("WorkOrder")

        answer = await run_model_query("WorkOrder", QueryPayload(
            filter_str=f"Q(manufacturing_order__in=[{first.id}, {second.id}])",
            group_fields=[{"field": "state"}],
            group_limit=20,
            limit=0,
            fields=["manufacturing_order", "scheduled_start"],
            order_by=await self._board_order(),
        ))
        groups = answer if isinstance(answer, list) else answer["data"]
        pending = next(g for g in groups if "Pending" in (g.get("title"), g.get("id")))
        orders = [
            (row["manufacturing_order"] or {}).get("id") if isinstance(row["manufacturing_order"], dict)
            else row["manufacturing_order"]
            for row in pending["items"]
        ]
        self.assertTrue(orders, "both orders' operations should be Pending")
        self.assertEqual(
            orders[0], second.id,
            "the board must lead with the operation scheduled first, whatever its order number",
        )
        self.assertEqual(orders[-1], first.id)

    async def test_the_model_keeps_its_routing_order(self):
        """The board's order is the BOARD's: an order's operations still read in sequence."""
        WorkOrder = get_model("WorkOrder")
        mo = await self._create_and_confirm_mo()
        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).all()
        # Schedule them against their sequence — the default read must ignore that.
        for offset, wo in enumerate(reversed(work_orders)):
            await wo.update(scheduled_start=utc_now() + timedelta(days=offset))
        again = await WorkOrder.filter(manufacturing_order=mo.id).all()
        self.assertEqual(
            [wo.sequence for wo in again],
            sorted(wo.sequence for wo in again),
        )

    async def test_the_board_opens_on_current_work(self):
        """The action opens with `current_wo` on: open work, and only a week of finished
        work — so Done is not a year of history with the job just finished at its end."""
        WorkOrder = get_model("WorkOrder")
        search = await get_model("UiView").filter(identifier="work_order_search_view").first()
        current = next(n for n in search.arch if n.get("identifier") == "current_wo")
        action = await get_model("WindowAction").filter(identifier="work_order_action").first()
        self.assertIn("current_wo", action.action_ctx["view"]["filters"])

        mo = await self._create_and_confirm_mo()
        work_orders = await WorkOrder.filter(manufacturing_order=mo.id).order_by("sequence ASC").all()
        self.assertGreaterEqual(len(work_orders), 2)
        open_wo, finished = work_orders[0], work_orders[1]
        await finished.update(state="Done")
        await WorkOrder.flush("WorkOrder")

        async def shown():
            answer = await run_model_query("WorkOrder", QueryPayload(
                filter_str=f"Q(manufacturing_order={mo.id}) & {current['filter']}",
                limit=0,
                fields=["id"],
            ))
            data = answer if isinstance(answer, list) else answer["data"]
            return {row["id"] for row in data}

        visible = await shown()
        self.assertIn(open_wo.id, visible)
        self.assertIn(finished.id, visible, "work finished today stays on the board")

        await self.env.conn.execute(
            "UPDATE workorder SET updated_date = now() - interval '30 days' WHERE id = $1",
            finished.id,
        )
        visible = await shown()
        self.assertIn(open_wo.id, visible)
        self.assertNotIn(finished.id, visible, "work finished a month ago leaves the board")
