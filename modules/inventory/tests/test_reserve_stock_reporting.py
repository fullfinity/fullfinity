# SPDX-License-Identifier: Apache-2.0
"""Reserve Stock reports what it did — including the partial case that used to be silent.

The bug this pins: the button had only two things it could say — nothing (worked) or an
exception (total failure). "Some of it worked" had nowhere to go, so it fell into the
silent bucket. That inverted with scale: three components with no stock produced a wall
of text, thirty components of which twelve reserved produced NOTHING, and the button
looked broken on exactly the orders where the situation was hardest to read.

So: reserving is reported, never raised, for every stock outcome; the counts are the
message (fixed length at any number of lines); and only genuine misuse — reserving a
transfer that is not Waiting/Ready — still raises.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k reserve_stock_reporting
"""

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase


class TestReserveStockReporting(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()
        if not cls.warehouse:
            return
        await cls.warehouse.fetch_related("location_stock", "location_output")
        cls.stock_location = cls.warehouse.location_stock
        cls.dest_location = cls.warehouse.location_output or cls.stock_location
        cls.delivery_type = await get_model("TransferType").filter(move_type__eq="Delivery").first()

    async def _variant(self, name):
        product = await get_model("Product").create(name=name, track_inventory=True)
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _transfer_for(self, demands):
        """A confirmed delivery demanding `[(variant, qty), …]`."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id,
            warehouse=self.warehouse.id,
            source_location=self.stock_location.id,
            dest_location=self.dest_location.id,
        )
        for variant, qty in demands:
            await TransferPlan.create(transfer=transfer.id, product_variant=variant.id, quantity=qty)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    def _skip_without_fixtures(self):
        if not (self.warehouse and self.delivery_type and self.stock_location):
            self.skipTest("missing warehouse/delivery type/stock location fixture")

    async def test_partial_reservation_is_reported_not_silent(self):
        """THE bug, in the flow it actually happens in: the order is confirmed while
        short, some stock then arrives, and the user clicks Reserve. Part of it works —
        which used to complete in total silence."""
        self._skip_without_fixtures()
        StockLevel = get_model("StockLevel")

        arriving = await self._variant("Reserve Report Arriving")
        bare = await self._variant("Reserve Report Bare")

        # Confirmed with nothing on hand, so confirm itself reserves nothing.
        transfer = await self._transfer_for([(arriving, 5), (bare, 5)])
        # Stock for ONE of the two lines turns up.
        await StockLevel.create(product_variant=arriving, location=self.stock_location, quantity=10)

        result = await transfer.action_reserve_stock()

        self.assertIsNotNone(result, "a partial reservation must report, not return silently")
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "orange")
        self.assertEqual(result["title"], "Partly reserved")
        # The counts ARE the message — one just reserved, one still short, out of two.
        self.assertIn("Reserved 1 of 2 lines.", result["message"])
        self.assertIn("1 still awaiting stock", result["message"])

    async def test_clicking_again_with_no_new_stock_says_so(self):
        """The other partial branch: already partly covered, nothing new to take."""
        self._skip_without_fixtures()
        StockLevel = get_model("StockLevel")

        stocked = await self._variant("Reserve Report Stocked")
        bare = await self._variant("Reserve Report Still Bare")
        await StockLevel.create(product_variant=stocked, location=self.stock_location, quantity=10)

        # Confirm reserves the stocked line, so the click finds nothing new.
        transfer = await self._transfer_for([(stocked, 5), (bare, 5)])
        result = await transfer.action_reserve_stock()

        self.assertEqual(result["color"], "orange")
        self.assertEqual(result["title"], "Partly reserved")
        self.assertIn("No more stock could be reserved.", result["message"])
        self.assertIn("1 of 2 lines are still awaiting stock", result["message"])

    async def test_message_length_does_not_grow_with_line_count(self):
        """Ten short lines must not produce a longer message than two."""
        self._skip_without_fixtures()

        small = await self._transfer_for(
            [(await self._variant(f"Reserve Report Small {i}"), 5) for i in range(2)]
        )
        big = await self._transfer_for(
            [(await self._variant(f"Reserve Report Big {i}"), 5) for i in range(10)]
        )
        small_msg = (await small.action_reserve_stock())["message"]
        big_msg = (await big.action_reserve_stock())["message"]

        # Only the digits of the counts may differ.
        self.assertLess(len(big_msg), len(small_msg) + 5)

    async def test_nothing_reserved_reports_instead_of_raising(self):
        """No stock at all is a normal state for a Waiting transfer, not an error."""
        self._skip_without_fixtures()

        bare = await self._variant("Reserve Report Nothing")
        transfer = await self._transfer_for([(bare, 5)])

        result = await transfer.action_reserve_stock()  # must NOT raise
        self.assertEqual(result["color"], "orange")
        self.assertEqual(result["title"], "Nothing reserved")
        self.assertIn("1 of 1", result["message"])

    async def test_full_reservation_reports_success(self):
        self._skip_without_fixtures()
        StockLevel = get_model("StockLevel")

        variant = await self._variant("Reserve Report Full")
        await StockLevel.create(product_variant=variant, location=self.stock_location, quantity=50)

        transfer = await self._transfer_for([(variant, 5)])
        result = await transfer.action_reserve_stock()

        # Confirm may already have reserved it; either way the button reports success.
        self.assertEqual(result["color"], "green")
        # One line takes the singular. The count picks the wording — a message that says
        # "All 1 lines are reserved." is the "(s)" hedge with extra steps.
        self.assertIn("All 1 line is reserved.", result["message"])

    async def test_full_reservation_of_several_lines_takes_the_plural(self):
        """The other form of the same sentence, so neither can drift on its own."""
        self._skip_without_fixtures()
        StockLevel = get_model("StockLevel")

        variants = [await self._variant(f"Reserve Report Full Many {i}") for i in range(2)]
        for variant in variants:
            await StockLevel.create(
                product_variant=variant, location=self.stock_location, quantity=50
            )

        transfer = await self._transfer_for([(variant, 5) for variant in variants])
        result = await transfer.action_reserve_stock()

        self.assertEqual(result["color"], "green")
        self.assertIn("All 2 lines are reserved.", result["message"])

    async def test_unreserve_confirms_the_release(self):
        """Releasing stock is invisible from this screen — say it happened."""
        self._skip_without_fixtures()
        StockLevel = get_model("StockLevel")

        variant = await self._variant("Reserve Report Release")
        await StockLevel.create(product_variant=variant, location=self.stock_location, quantity=50)
        transfer = await self._transfer_for([(variant, 5)])

        result = await transfer.action_unreserve_stock()
        self.assertEqual(result["type"], "notify")
        self.assertIn("available again", result["message"])

    async def test_wrong_state_still_raises(self):
        """Genuine misuse stays an error — only 'no stock yet' stopped being one."""
        self._skip_without_fixtures()

        variant = await self._variant("Reserve Report Cancelled")
        transfer = await self._transfer_for([(variant, 5)])
        await transfer.action_cancel()

        with self.assertRaises(UserError):
            await transfer.action_reserve_stock()

    async def test_background_sweep_gets_counts_and_never_notifies(self):
        """The sweep path returns data, so nothing formats a toast nobody would see."""
        self._skip_without_fixtures()

        bare = await self._variant("Reserve Report Sweep")
        transfer = await self._transfer_for([(bare, 5)])

        outcome = await transfer.reserve_available_stock()
        self.assertTrue(outcome["applicable"])
        self.assertEqual(outcome["total"], 1)
        self.assertEqual(outcome["covered"], 0)
        self.assertEqual(outcome["short"], 1)
        self.assertEqual(outcome["newly_reserved"], 0)
        self.assertNotIn("type", outcome, "the worker returns data, not a notification")
