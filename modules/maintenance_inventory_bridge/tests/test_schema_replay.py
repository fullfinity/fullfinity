# SPDX-License-Identifier: Apache-2.0
"""Fixture for the maintenance_inventory_bridge ledger: `data` id=1."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.maintenance_inventory_bridge.migrations import parts_warehouse_per_company


class PartsWarehousePerCompanyTest(TestCase):
    """The Parts Warehouse setting moves from database-wide to per-company storage, and a
    value saved the old way survives as every company's fallback."""

    async def test_saved_value_carries_over_and_the_old_row_goes(self):
        Params = get_model("Params")
        warehouse = await get_model("Warehouse").filter().first()
        await Params.create(name="maintenance_default_warehouse", value=str(warehouse.id))

        await parts_warehouse_per_company(env_ctx.get())
        await parts_warehouse_per_company(env_ctx.get())  # a replay changes nothing

        self.assertEqual(await Params.filter(name="maintenance_default_warehouse").count(), 0)
        company = await get_model("Company").filter().first()
        self.assertEqual(
            await get_model("Configuration").get_config("maintenance_default_warehouse", company.id),
            warehouse.id,
        )

    async def test_each_company_keeps_its_own(self):
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")
        company = await get_model("Company").filter().first()
        other = (await get_model("Company").create(name="Second Parts Co"))[0]
        warehouse = await get_model("Warehouse").filter().first()
        await CompanyConfig.set_value("maintenance_default_warehouse", warehouse.id, company.id)
        self.assertEqual(await Configuration.get_config("maintenance_default_warehouse", company.id), warehouse.id)
        # Blank resolves to the other company's OWN main warehouse, never this one's.
        resolved = await Configuration.get_config("maintenance_default_warehouse", other.id)
        own = await get_model("Warehouse").main_for_company(other.id)
        self.assertEqual(resolved, own.id if own else None)
        self.assertNotEqual(resolved, warehouse.id)
