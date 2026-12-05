# SPDX-License-Identifier: Apache-2.0
"""Fixture for the purchase_mrp ledger: `data` id=1 — components bought for an order become
its assigned supply."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.purchase_mrp.migrations import assign_purchases_to_the_production_they_serve
from fullfinity.modules.purchase_mrp.tests.test_purchase_mrp import PurchaseMrpTestBase


class AssignPurchasesToTheProductionTheyServeTest(PurchaseMrpTestBase):
    async def test_an_open_purchase_is_assigned_to_its_order_and_a_replay_changes_nothing(self):
        mo = await self._confirmed_mo(quantity=2.0)
        po = await self._procured_po(mo)
        self.assertIsNotNone(po, "the fixture's component is bought for the order")

        SupplyAssignment = get_model("SupplyAssignment")
        written = await SupplyAssignment.filter(supply_purchase_line__order=po.id).all()
        self.assertTrue(written, "procurement itself must assign what it buys")
        await SupplyAssignment.delete(written)  # the database as it was before the change

        env = env_ctx.get()
        await assign_purchases_to_the_production_they_serve(env)
        await assign_purchases_to_the_production_they_serve(env)  # a replay changes nothing

        rows = await SupplyAssignment.filter(supply_purchase_line__order=po.id).all()
        self.assertEqual([round(row.quantity, 3) for row in rows], [2.0])
