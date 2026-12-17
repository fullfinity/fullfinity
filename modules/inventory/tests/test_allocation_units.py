# SPDX-License-Identifier: Apache-2.0
"""Allocation speaks the product's own unit, whatever unit the order was taken in.

It hands out shelf stock, and the shelf counts in the product's unit. Each row used to show
its order line's unit — an order in Dozens read "0.17 Dozens" for 2 units — and grouping by
product added rows in different units together as one number.
"""
from fullfinity.engine.base import get_model
from fullfinity.modules.inventory.migrations import restate_allocation_in_stock_units
from fullfinity.modules.inventory.tests.test_supply_assignment import _Arrivals


class TestAllocationInStockUnits(_Arrivals):
    async def setUp(self):
        await super().setUp()
        await self.variant.fetch_related("product", "product__uom", "product__uom__category")
        unit = self.variant.product.uom
        self.dozen = (await get_model("UoM").create(
            name="Test Dozen", category=unit.category_id, factor=12, rounding=0.001))[0]

    async def _order_in_dozens(self, dozens):
        Transfer = get_model("Transfer")
        transfer = (await Transfer.create(
            transfer_type=self.delivery_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer,
        ))[0]
        await get_model("TransferPlan").create(
            transfer=transfer, product_variant=self.variant, quantity=dozens, uom=self.dozen)
        await transfer.action_confirm()
        return await get_model("TransferPlan").filter(transfer=transfer.id).first()

    async def test_an_order_in_dozens_reads_in_units(self):
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=self.stock, quantity_change=5)
        row = await self._order_in_dozens(1)
        self.assertAlmostEqual(row.allocation_wanted, 12, places=6)
        self.assertAlmostEqual(row.allocation_held, 5, places=6)
        self.assertAlmostEqual(row.allocation_short, 7, places=6)
        self.assertEqual(row.allocation_status, "Partial")

    async def test_a_product_s_rows_add_like_with_like(self):
        in_units = await self._plan(await self._transfer("out", 3))
        in_dozens = await self._order_in_dozens(1)
        total = in_units.allocation_wanted + in_dozens.allocation_wanted
        self.assertAlmostEqual(total, 15, places=6, msg="a group total added dozens to units")

    async def test_the_wizard_offers_the_shortfall_once(self):
        row = await self._order_in_dozens(1)
        Wizard = get_model("AllocationAssignWizard")
        defaults = await Wizard._default_get({"default_demand": row.id})
        self.assertAlmostEqual(defaults["quantity"], 12, places=6,
                               msg="the shortfall was converted to stock units twice")

    async def test_the_migration_restates_rows_stored_in_the_order_s_unit(self):
        row = await self._order_in_dozens(1)
        await get_model("TransferPlan").flush("TransferPlan")
        await self.env.conn.execute(
            "UPDATE transferplan SET allocation_wanted = 0, allocation_short = 1 WHERE id = $1", row.id)

        await restate_allocation_in_stock_units(self.env)
        await restate_allocation_in_stock_units(self.env)  # idempotent

        stored = await self.env.conn.fetchrow(
            "SELECT allocation_wanted, allocation_short FROM transferplan WHERE id = $1", row.id)
        self.assertAlmostEqual(stored["allocation_wanted"], 12, places=6)
        self.assertAlmostEqual(stored["allocation_short"], 12, places=6)


class TestGroupTotalsNameTheirUnit(TestAllocationInStockUnits):
    """A summed quantity's group total carries its unit — or refuses to add unlike units."""

    async def _totals(self, field):
        from fullfinity.engine.api.api import _money_aware_aggregates
        cells = await _money_aware_aggregates(
            "TransferPlan", f"Q(product_variant={self.variant.id})",
            [{"field": field, "type": "sum"}], group_field="product_variant")
        return cells[self.variant.id][f"{field}_sum"]

    async def test_one_unit_is_named_and_mixed_units_are_not_added(self):
        await self._plan(await self._transfer("out", 3))
        await self._order_in_dozens(1)

        wanted = await self._totals("allocation_wanted")
        self.assertAlmostEqual(wanted["value"], 15, places=6)
        self.assertEqual(wanted["unit"]["name"], self.variant.product.uom.name)
        self.assertFalse(wanted["units_mixed"])

        ordered = await self._totals("quantity")  # each order in its own unit
        self.assertTrue(ordered["units_mixed"], "3 Units and 1 Dozen were added together")
        self.assertIsNone(ordered["value"])
