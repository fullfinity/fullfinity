# SPDX-License-Identifier: Apache-2.0
"""
The Manufacturing Overview lists open the order behind a row.

A CompactList row is clickable only when the view names a `method`, and that method is
handed the row's `id` as `item_id`. Both halves are pinned here: the late / to-produce
rows carry an id, and `action_open_order` turns that id into the order's own form.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_overview_row_click"
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestOverviewRowClick(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Product = get_model("Product")
        cls.warehouse = await get_model("Warehouse").filter().first()
        cls.finished = await Product.create(name="Overview Row Finished", track_inventory=True)
        cls.finished_variant = await get_model("ProductVariant").filter(product=cls.finished.id).first()
        cls.bom = await get_model("Bom").create(product=cls.finished.id, quantity=1)

    async def _create_mo(self, **kwargs):
        if not self.warehouse or not self.finished_variant:
            self.skipTest("no warehouse / variant fixture")
        return await get_model("ManufacturingOrder").create(
            product_variant=self.finished_variant.id,
            bom=self.bom.id,
            quantity=3,
            warehouse=self.warehouse.id,
            **kwargs,
        )

    async def test_row_click_opens_that_order(self):
        mo = await self._create_mo()
        overview = await get_model("MrpOverview").new({})
        action = await overview.action_open_order(item_id=mo.id)
        self.assertEqual(action["record_id"], mo.id)
        self.assertEqual(action["model"], "ManufacturingOrder")

    async def test_row_click_without_id_is_refused(self):
        overview = await get_model("MrpOverview").new({})
        with self.assertRaises(UserError):
            await overview.action_open_order()

    async def test_list_rows_carry_the_order_id(self):
        """The widget can only hand back what the row carries — every row names its order."""
        mo = await self._create_mo(scheduled_start=date.today() - timedelta(days=2))
        await mo.action_confirm()
        overview = await get_model("MrpOverview").new({})
        late_ids = {row["id"] for row in overview.late_list}
        to_produce_ids = {row["id"] for row in overview.to_produce_list}
        self.assertIn(mo.id, late_ids)
        self.assertIn(mo.id, to_produce_ids)
