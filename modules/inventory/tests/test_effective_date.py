# SPDX-License-Identifier: Apache-2.0
"""A transfer's effective date is when its goods moved — and everything follows it.

The moves, the cost layers, the stock ledger and the reports keyed on stock dates all read
the one date a transfer was validated AT, not the moment someone clicked Validate.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k effective_date
"""

from datetime import timedelta

from fullfinity.engine.base import UserError, get_model, utc_now

from fullfinity.modules.inventory.tests.test_multi_step_flows import MultiStepFlowBase


class TestEffectiveDate(MultiStepFlowBase):
    async def setUp(self):
        await super().setUp()
        self.now = utc_now()

    def _ago(self, days):
        return self.now - timedelta(days=days)

    async def _validate_at(self, transfer, when):
        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).first()
        await transfer.update(effective_date=when)
        return await self._mark_done(transfer)

    async def test_a_receipt_records_everything_at_its_effective_date(self):
        warehouse = await self._warehouse("ED1")
        receipt = await self._transfer(warehouse, "ED1-IN", 4)
        receipt = await self._validate_at(receipt, self._ago(6))

        self.assertEqual(receipt.state, "Done")
        self.assertEqual(receipt.effective_date, self._ago(6))
        moves = await get_model("TransferMove").filter(transfer=receipt.id).all()
        self.assertTrue(moves)
        self.assertEqual({move.move_date for move in moves}, {self._ago(6)})
        ledger = await get_model("StockLedger").filter(transfer=receipt.id).all()
        self.assertEqual({entry.transaction_date for entry in ledger}, {self._ago(6)})
        layers = await get_model("CostLayer").filter(transfer=receipt.id).all()
        self.assertEqual({layer.valuation_date for layer in layers}, {self._ago(6)})

    async def test_left_blank_it_is_the_moment_of_validation(self):
        warehouse = await self._warehouse("ED2")
        receipt = await self._mark_done(await self._transfer(warehouse, "ED2-IN", 2))
        self.assertIsNotNone(receipt.effective_date)
        self.assertGreaterEqual(receipt.effective_date, self.now)
        move = await get_model("TransferMove").filter(transfer=receipt.id).first()
        self.assertEqual(move.move_date, receipt.effective_date)

    async def test_a_future_date_is_refused_and_nothing_moves(self):
        warehouse = await self._warehouse("ED3")
        receipt = await self._transfer(warehouse, "ED3-IN", 3)
        with self.assertRaises(UserError):
            await self._validate_at(receipt, self.now + timedelta(days=2))
        self.assertEqual(await get_model("TransferMove").filter(transfer=receipt.id).count(), 0)
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 0.0, "Stock")

    async def test_each_leg_has_its_own_date_and_cannot_precede_the_last(self):
        warehouse = await self._warehouse("ED4", reception_steps="Two-Step")
        receipt = await self._validate_at(await self._transfer(warehouse, "ED4-IN", 6), self._ago(5))
        store = await self._next_leg(receipt)

        # The put-away cannot have happened before the goods arrived.
        with self.assertRaises(UserError):
            await self._validate_at(store, self._ago(7))
        store = await self._validate_at(store, self._ago(3))

        self.assertEqual(store.effective_date, self._ago(3))
        in_moves = await get_model("TransferMove").filter(transfer=receipt.id).all()
        store_moves = await get_model("TransferMove").filter(transfer=store.id).all()
        self.assertEqual({move.move_date for move in in_moves}, {self._ago(5)})
        self.assertEqual({move.move_date for move in store_moves}, {self._ago(3)})
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 6.0, "Stock")

    async def test_a_return_cannot_precede_what_it_returns(self):
        warehouse = await self._warehouse("ED5")
        receipt = await self._validate_at(await self._transfer(warehouse, "ED5-IN", 5), self._ago(4))
        returned = await receipt.create_return_transfer()
        await returned.action_confirm()
        with self.assertRaises(UserError):
            await self._validate_at(returned, self._ago(6))
        returned = await self._validate_at(returned, self._ago(2))
        self.assertEqual(returned.state, "Done")
        self._assert_on_hand(await self._on_hand(warehouse.location_stock_id), 0.0, "Stock")

    async def test_a_backdated_entry_rethreads_the_running_balance(self):
        """The ledger's running balance is a balance in DATE order: a receipt dated behind
        a later one takes the balance as it stood then, and the later entry moves up."""
        warehouse = await self._warehouse("ED6")
        stock_id = warehouse.location_stock_id
        first = await self._validate_at(await self._transfer(warehouse, "ED6-IN", 5), self._ago(2))
        late = await self._validate_at(await self._transfer(warehouse, "ED6-IN", 3), self._ago(4))

        StockLedger = get_model("StockLedger")
        late_entry = await StockLedger.filter(transfer=late.id, location=stock_id).first()
        first_entry = await StockLedger.filter(transfer=first.id, location=stock_id).first()
        self.assertAlmostEqual(late_entry.running_balance, 3.0, places=3)
        self.assertAlmostEqual(first_entry.running_balance, 8.0, places=3)
        await self.variant.fetch_related("product")
        self.assertAlmostEqual(
            await get_model("StockLevel")._ledger_balance(self.variant.product, warehouse.location_stock),
            8.0, places=3,
        )

    async def test_aging_reads_the_effective_date(self):
        warehouse = await self._warehouse("ED7")
        await self._validate_at(await self._transfer(warehouse, "ED7-IN", 2), self._ago(40))
        InventoryAgingReport = get_model("InventoryAgingReport")
        await InventoryAgingReport.refresh()
        row = await InventoryAgingReport.filter(
            product_variant=self.variant.id, location=warehouse.location_stock_id
        ).first()
        self.assertIsNotNone(row)
        self.assertEqual(row.age_days, 40)
        self.assertEqual(row.last_move_date, self._ago(40))

    async def test_a_validated_transfer_keeps_its_date(self):
        """Once the goods have moved, the date they moved is a fact — the form shows it
        read-only, and the record refuses an edit."""
        warehouse = await self._warehouse("ED8")
        receipt = await self._validate_at(await self._transfer(warehouse, "ED8-IN", 1), self._ago(3))
        async with self.act_as_role("inventory_manager_group"):
            with self.assertRaises(Exception):
                await receipt.update(effective_date=self._ago(1))
