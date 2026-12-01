# SPDX-License-Identifier: Apache-2.0
"""Fixtures for the repair ledger entries."""

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase

from fullfinity.modules.repair.migrations import repair_settings_per_company, repair_tag_color_to_hex


class RepairTagColorToHexTest(TestCase):
    """A tag colour stored as a palette INDEX becomes the swatch's hex."""

    async def test_index_becomes_hex(self):
        async def make():
            return (await get_model("RepairTag").create(name="Replay"))[0]

        await self.assert_palette_index_hook(repair_tag_color_to_hex, "RepairTag", make)


class RepairSettingsPerCompanyTest(TestCase):
    """`data` id=2: the Repairs settings move from database-wide to per-company storage,
    and a value saved the old way survives as every company's fallback."""

    async def test_saved_values_carry_over_and_the_old_rows_go(self):
        Params = get_model("Params")
        CompanyConfig = get_model("CompanyConfig")
        Configuration = get_model("Configuration")
        warehouse = await get_model("Warehouse").filter().first()
        await Params.create(name="repair_default_warehouse", value=str(warehouse.id))
        await Params.create(name="repair_invoice_labor", value="False")

        await repair_settings_per_company(env_ctx.get())
        await repair_settings_per_company(env_ctx.get())  # a replay changes nothing

        self.assertEqual(await Params.filter(name__in=["repair_default_warehouse", "repair_invoice_labor"]).count(), 0)
        company = await get_model("Company").filter().first()
        self.assertEqual(await Configuration.get_config("repair_default_warehouse", company.id), warehouse.id)
        self.assertIs(await Configuration.get_config("repair_invoice_labor", company.id), False)
        self.assertIs(await CompanyConfig.get_value("repair_invoice_labor", None), False)
