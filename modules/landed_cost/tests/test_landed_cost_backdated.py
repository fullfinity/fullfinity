# SPDX-License-Identifier: Apache-2.0
"""Landed costs and back-dated receipts.

A receipt dated behind issues already recorded changes which units those issues took — so
it changes which units a landed cost finds still on hand, and a landed cost already folded
into goods must stay with those goods when the moves around them are re-costed.

Run with:
    ./fullfinity-server -c config.yaml test --module landed_cost -k backdated
"""

from datetime import timedelta

from fullfinity.engine.base import get_model, utc_now

from fullfinity.modules.landed_cost.tests.test_landed_cost_valuation import LandedCostValuationBase


class TestLandedCostBackdated(LandedCostValuationBase):
    async def setUp(self):
        await super().setUp()
        self.now = utc_now()

    async def _receive_on(self, qty, unit_cost, days_ago):
        transfer = await get_model("Transfer").create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier_loc, dest_location=self.stock_loc,
        )
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=unit_cost,
            transfer=transfer, move_date=self.now - timedelta(days=days_ago),
        )
        return transfer

    async def _ship_on(self, qty, days_ago):
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery",
            move_date=self.now - timedelta(days=days_ago), allow_negative=True,
        )

    async def test_landed_cost_on_a_backdated_receipt_finds_what_is_really_left(self):
        """2 @ 10 in (day −10); 7 out (day −2), 5 of them short. The paperwork for 10 @ 8
        received on day −12 arrives late: the 7 shipped were those (56), so 3 of them and
        the 2 @ 10 are what is left. Of 100 freight on that receipt, the share for the 5
        units on hand is stock and the rest is cost of goods already sold."""
        variant = await self._variant("FIFO")
        await variant.fetch_related("product")
        await variant.product.update(allow_negative_stock=True)
        await self._receive_on(2, 10.0, days_ago=10)
        await self._ship_on(7, days_ago=2)
        late = await self._receive_on(10, 8.0, days_ago=12)
        self.assertEqual(await self._gl(self.cogs), 56.0)
        self.assertEqual(await self._sub(), (44.0, 5.0))

        await self._landed_cost(late, 100.0)

        self.assertEqual(await self._sub(), (94.0, 5.0))
        self.assertEqual(await self._open_value(), 94.0)
        self.assertEqual(await self._gl(self.valuation), 94.0)
        self.assertEqual(await self._gl(self.cogs), 106.0)

    async def test_a_landed_cost_stays_with_its_goods_when_they_are_recosted(self):
        """10 @ 10 in (day −5) with 20 of freight on it: 120. 10 out (day −2) took all of
        it. A receipt of 10 @ 5 dated day −8 is what really left — so the freight is back
        on hand with the goods it was charged to, and cost of sales is 50."""
        await self._variant("FIFO")
        receipt = await self._receive_on(10, 10.0, days_ago=5)
        await self._landed_cost(receipt, 20.0)
        await self._ship_on(10, days_ago=2)
        self.assertEqual(await self._gl(self.cogs), 120.0)

        await self._receive_on(10, 5.0, days_ago=8)

        self.assertEqual(await self._sub(), (120.0, 10.0))
        self.assertEqual(await self._open_value(), 120.0)
        self.assertEqual(await self._gl(self.valuation), 120.0)
        self.assertEqual(await self._gl(self.cogs), 50.0)
