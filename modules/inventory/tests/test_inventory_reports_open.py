# SPDX-License-Identifier: Apache-2.0
"""Inventory Aging, Turnover and Dead Stock fill when their screen is opened.

They are snapshots of the stock, rebuilt once a day by a scheduled job — so a new install, or a
day's moves, showed nothing until the next run. Each is now also refreshed by its action's
`on_open`. Opened
here the way the app opens them (the action), and read back:

- only stock on a shelf — not the units sitting on the Customers location after a delivery;
- turnover counts what was delivered out of the shelf;
- stock unmoved past the threshold is dead.

Run: ./fullfinity-server -c config.yaml test --module inventory -k test_inventory_reports_open
"""
from unittest import mock

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestInventoryReportsOpen(TestCase):
    async def setUp(self):
        await super().setUp()
        Warehouse = get_model("Warehouse")
        warehouse = await Warehouse.filter().order_by("id ASC").first()
        await warehouse.fetch_related("location_stock")
        self.shelf = warehouse.location_stock
        self.customers = await get_model("Location").filter(identifier="location_customers").first()
        product = (await get_model("Product").create(
            name="Report Widget", track_inventory=True, tracking="None"))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        TransferMove = get_model("TransferMove")
        await TransferMove.record(product_variant=self.variant, quantity=10,
                                  dest_location=self.shelf, move_type="Adjustment")
        await TransferMove.record(product_variant=self.variant, quantity=3,
                                  source_location=self.shelf, dest_location=self.customers,
                                  move_type="Delivery")

    async def _open(self, identifier, model):
        await get_action(identifier=identifier)
        return await get_model(model).filter(product_variant=self.variant.id).all()

    async def test_aging_lists_what_is_on_the_shelf_only(self):
        rows = await self._open("inventory_aging_action", "InventoryAgingReport")
        self.assertEqual([(r.location_id, r.quantity) for r in rows], [(self.shelf.id, 7.0)],
                         "the delivered units on Customers are not stock this company holds")
        self.assertIsNotNone(rows[0].last_move_date)
        self.assertEqual(rows[0].age_days, 0)

    async def test_turnover_counts_what_was_delivered(self):
        [row] = await self._open("inventory_turnover_action", "InventoryTurnoverReport")
        self.assertEqual((row.quantity_on_hand, row.outgoing_30, row.outgoing_90), (7.0, 3.0, 3.0))
        self.assertAlmostEqual(row.turnover_rate_90, 3 / 7, places=4)

    async def test_dead_stock_is_stock_unmoved_past_the_threshold(self):
        self.assertEqual(await self._open("inventory_dead_stock_action", "InventoryDeadStockReport"), [],
                         "stock that moved today is not dead")
        with mock.patch("fullfinity.modules.inventory.models.inventory_reports.DEAD_STOCK_DAYS", 0):
            [row] = await self._open("inventory_dead_stock_action", "InventoryDeadStockReport")
        self.assertEqual((row.location_id, row.quantity), (self.shelf.id, 7.0))

    async def test_opening_again_does_not_add_a_second_snapshot(self):
        await self._open("inventory_aging_action", "InventoryAgingReport")
        rows = await self._open("inventory_aging_action", "InventoryAgingReport")
        self.assertEqual(len(rows), 1)
