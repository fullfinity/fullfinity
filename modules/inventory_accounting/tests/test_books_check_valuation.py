# SPDX-License-Identifier: Apache-2.0
"""Books check: the stock valuation account agrees with the cost ledger.

The check sums the same two figures `ValuationAuditBase._sub` and `_gl` assert in
`test_valuation_integrity`, per company: Σ cost-layer value vs the posted balance of the
stock valuation account(s).

Run:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_books_check_valuation
"""

from fullfinity.engine.base import get_model

from fullfinity.modules.inventory_accounting.tests.test_valuation_integrity import ValuationAuditBase


class TestBooksCheckStockValuation(ValuationAuditBase):
    async def _stock_findings(self):
        found = await get_model("BooksCheck").run(self.company.id)
        return found, [item for item in found if item["check"] == "Stock valuation agrees with the ledger"]

    async def test_stock_and_ledger_agree_after_real_moves(self):
        TransferMove = get_model("TransferMove")
        await self._variant("FIFO", cost=10.0)
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0 / 3,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=4, source_location=self.stock_loc,
            dest_location=self.customer_loc, move_type="Delivery",
        )
        found, _stock = await self._stock_findings()
        self.assertEqual(found, [])

    async def test_a_layer_with_no_ledger_entry_is_reported(self):
        TransferMove = get_model("TransferMove")
        await self._variant("Average", cost=10.0)
        await TransferMove.record(
            product_variant=self.variant, quantity=10, source_location=self.supplier_loc,
            dest_location=self.stock_loc, move_type="Receipt", unit_cost=10.0,
        )
        # A value-only layer written straight into the cost ledger, posting nothing.
        await get_model("CostLayer").create(
            product_variant=self.variant.id, location=self.stock_loc.id, company=self.company.id,
            currency=self.currency.id, quantity=0.0, unit_cost=5.0, move_type="Adjustment",
        )
        _found, stock = await self._stock_findings()
        self.assertEqual(len(stock), 1, _found)
        self.assertAlmostEqual(stock[0]["first"], 105.0, places=2)   # cost layers
        self.assertAlmostEqual(stock[0]["second"], 100.0, places=2)  # valuation account
        self.assertIn(self.valuation.id, stock[0]["record_ids"])
