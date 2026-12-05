# SPDX-License-Identifier: Apache-2.0
"""Fixture for the mrp ledger: `data` id=11 — sub-assemblies become assigned supply."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.mrp.migrations import assign_sub_assemblies_to_their_parents
from fullfinity.modules.mrp.tests.test_mrp import _MultiLevel


class AssignSubAssembliesToTheirParentsTest(_MultiLevel):
    async def test_an_open_sub_assembly_is_assigned_to_its_parent_and_a_replay_changes_nothing(self):
        await self._make_comp_a_on_order()
        await self._set_comp_a_stock(0)
        await self._create_and_confirm_mo(quantity=5.0)
        child = (await self._comp_a_mos())[0]

        SupplyAssignment = get_model("SupplyAssignment")
        written = await SupplyAssignment.filter(supply_manufacturing_order=child.id).all()
        self.assertTrue(written, "procurement itself must assign the sub-assembly it raises")
        await SupplyAssignment.delete(written)  # the database as it was before the change

        env = env_ctx.get()
        await assign_sub_assemblies_to_their_parents(env)
        await assign_sub_assemblies_to_their_parents(env)  # a replay changes nothing

        rows = await SupplyAssignment.filter(supply_manufacturing_order=child.id).all()
        self.assertEqual([round(row.quantity, 3) for row in rows], [10.0])
