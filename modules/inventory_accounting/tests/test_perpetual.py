# SPDX-License-Identifier: Apache-2.0
"""Tests for perpetual (automated) inventory valuation.

When a company enables automated inventory valuation, every stock value movement
posts a balanced journal entry off the single cost-layer choke point:
receipts Dr Stock Valuation / Cr GRNI (GR/IR); deliveries Dr COGS / Cr Stock
Valuation. When it's off (the default), nothing is posted.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module inventory_accounting
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ConfigurationError


class PerpetualTestBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")

        self.company = await Company.create(name="Perp Co")
        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        await self.company.update(currency=self.currency.id)

        self.valuation = await Account.create(name="Stock Valuation", code="VAL-P", type="Current Assets")
        self.grir = await Account.create(name="GRNI", code="GRIR-P", type="Current Liability")
        self.cogs = await Account.create(name="COGS", code="COGS-P", type="Expense")
        self.adjustment = await Account.create(name="Stock Adjustment", code="ADJ-P", type="Expense")
        for acct in (self.valuation, self.grir, self.cogs, self.adjustment):
            await acct.update(companies=[["link", self.company.id]])

        self.seq = await Sequence.create(name="Inv Seq", prefix="INV-", next_number=1, size=5)
        self.journal = await Journal.create(
            name="Inventory Journal",
            type="Miscellaneous",
            company=self.company.id,
            currency=self.currency.id,
            numbering_sequence=self.seq.id,
        )

        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("inventory_journal", self.journal.id, self.company.id)

        self.category = await ProductCategory.create(name="Perp Cat", costing_method="Standard")
        await self.category.update(
            stock_valuation_account=self.valuation.id,
            grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id,
            expense_account=self.cogs.id,
        )
        self.product = await Product.create(
            name="Perp Product", track_inventory=True, tracking="None", category=self.category.id, cost_price=10.0
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.supplier = await Location.create(name="Perp Supplier", location_type="Supplier")
        self.customer = await Location.create(name="Perp Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="Perp WH", code="PWH", company=self.company)
        # Internal stock location belongs to the warehouse, so its (and the cost layer's)
        # company resolves to Perp Co — a warehouse-less Storage location would leave the
        # layer company null and perpetual valuation would never fire.
        self.stock = await Location.create(
            name="Perp Stock", location_type="Storage", warehouse=self.warehouse.id
        )
        self.receipt_type = await TransferType.create(
            name="Perp Receipts", code="P-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.supplier, default_dest_location=self.stock,
        )

    async def _enable_perpetual(self):
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)

    async def _receipt_move(self, qty, unit_cost):
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier, dest_location=self.stock,
        )
        return await TransferMove.record(
            product_variant=self.variant, quantity=qty,
            source_location=self.supplier, dest_location=self.stock,
            move_type="Receipt", transfer=transfer, unit_cost=unit_cost,
        )

    async def _delivery_move(self, qty, unit_cost):
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer,
        )
        return await TransferMove.record(
            product_variant=self.variant, quantity=qty,
            source_location=self.stock, dest_location=self.customer,
            move_type="Delivery", transfer=transfer, unit_cost=unit_cost,
        )

    async def _entries(self):
        JournalEntry = get_model("JournalEntry")
        return await JournalEntry.filter(journal=self.journal).prefetch_related("lines", "lines__account").all()

    def _leg(self, entry, account):
        for line in entry.lines or []:
            if line.account and line.account.id == account.id:
                return line
        return None


class TestPerpetual(PerpetualTestBase):
    async def test_off_posts_nothing(self):
        # perpetual not enabled → no journal entries
        await self._receipt_move(5, 10.0)
        self.assertEqual(len(await self._entries()), 0)

    async def test_receipt_posts_valuation_entry(self):
        await self._enable_perpetual()
        await self._receipt_move(5, 10.0)  # value 50
        entries = await self._entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.state, "Posted")
        self.assertAlmostEqual(self._leg(entry, self.valuation).debit, 50.0, places=2)
        self.assertAlmostEqual(self._leg(entry, self.grir).credit, 50.0, places=2)

    async def test_delivery_posts_cogs_entry(self):
        await self._enable_perpetual()
        await self._receipt_move(10, 10.0)   # stock on hand
        await self._delivery_move(3, 10.0)   # ship 3 @ 10 → COGS 30
        entries = await self._entries()
        # one for the receipt, one for the delivery
        delivery_entries = [e for e in entries if self._leg(e, self.cogs)]
        self.assertEqual(len(delivery_entries), 1)
        entry = delivery_entries[0]
        self.assertAlmostEqual(self._leg(entry, self.cogs).debit, 30.0, places=2)
        self.assertAlmostEqual(self._leg(entry, self.valuation).credit, 30.0, places=2)

    async def test_missing_category_account_resolves_role(self):
        """A category with NO valuation accounts configured no longer errors — the stock
        valuation / stock input roles resolve against the chart (the account-role system),
        so perpetual posting "just works". Only a chart with no account of the right kind
        at all would raise."""
        await self._enable_perpetual()
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        bare_cat = await ProductCategory.create(name="Bare Cat", costing_method="Standard")
        bare_product = await Product.create(
            name="Bare Product", track_inventory=True, tracking="None", category=bare_cat.id, cost_price=5.0
        )
        bare_variant = await ProductVariant.filter(product=bare_product).first()

        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier, dest_location=self.stock,
        )
        # Records without raising, and posts a balanced valuation entry via resolved roles.
        await TransferMove.record(
            product_variant=bare_variant, quantity=2,
            source_location=self.supplier, dest_location=self.stock,
            move_type="Receipt", transfer=transfer, unit_cost=5.0,
        )
        entries = await self._entries()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.state, "Posted")
        total_debit = sum(l.debit or 0 for l in entry.lines)
        total_credit = sum(l.credit or 0 for l in entry.lines)
        self.assertAlmostEqual(total_debit, 10.0, places=2)
        self.assertAlmostEqual(total_credit, 10.0, places=2)


class TestPerpetualCosting(PerpetualTestBase):
    """Perpetual valuation must post the COGS the *costing method* dictates.

    The base TestPerpetual only exercises Standard costing, where the delivery's
    unit cost is supplied directly. FIFO instead drains the received layers at
    their original cost, and Average uses the moving-average cost — the posting
    reads each consumed layer's `total_cost`, so the journal entry reflects
    whichever method the category declares. On identical receipts and an identical
    delivery the two methods produce *different* COGS (70 vs 75), which is exactly
    what these assert.
    """

    async def _make_product(self, method, name):
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        category = await ProductCategory.create(name=f"{name} Cat", costing_method=method)
        await category.update(
            stock_valuation_account=self.valuation.id,
            grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id,
            expense_account=self.cogs.id,
        )
        product = await Product.create(
            name=name, track_inventory=True, tracking="None", category=category.id,
        )
        return await ProductVariant.filter(product=product).first()

    async def _receipt(self, variant, qty, unit_cost):
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.supplier, dest_location=self.stock,
        )
        return await TransferMove.record(
            product_variant=variant, quantity=qty,
            source_location=self.supplier, dest_location=self.stock,
            move_type="Receipt", transfer=transfer, unit_cost=unit_cost,
        )

    async def _deliver(self, variant, qty):
        # Deliberately no unit_cost: COGS must be derived from the cost layers
        # (FIFO drain / moving average), not a caller-supplied price. Passing a
        # unit_cost here would override the Average outgoing layer and defeat the test.
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.receipt_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer,
        )
        return await TransferMove.record(
            product_variant=variant, quantity=qty,
            source_location=self.stock, dest_location=self.customer,
            move_type="Delivery", transfer=transfer,
        )

    def _sum_leg(self, entry, account, side):
        # A FIFO delivery drawing down several layers posts one leg pair per
        # consumed layer, so sum them rather than reading a single line.
        total = 0.0
        for line in entry.lines or []:
            if line.account and line.account.id == account.id:
                total += (line.debit if side == "debit" else line.credit) or 0.0
        return total

    async def _delivery_entry(self):
        entries = await self._entries()
        delivery_entries = [e for e in entries if self._leg(e, self.cogs)]
        self.assertEqual(len(delivery_entries), 1)
        return delivery_entries[0]

    async def test_fifo_delivery_posts_layered_cogs(self):
        await self._enable_perpetual()
        variant = await self._make_product("FIFO", "Perp FIFO")

        await self._receipt(variant, 10, 4.0)   # layer A: 10 @ 4
        await self._receipt(variant, 10, 6.0)   # layer B: 10 @ 6
        await self._deliver(variant, 15)        # FIFO drain: 10@4 + 5@6 = 70

        entry = await self._delivery_entry()
        self.assertAlmostEqual(self._sum_leg(entry, self.cogs, "debit"), 70.0, places=2)
        self.assertAlmostEqual(self._sum_leg(entry, self.valuation, "credit"), 70.0, places=2)

    async def test_average_delivery_posts_moving_average_cogs(self):
        await self._enable_perpetual()
        variant = await self._make_product("Average", "Perp AVCO")

        await self._receipt(variant, 10, 4.0)   # avg 4.00
        await self._receipt(variant, 10, 6.0)   # avg (40 + 60) / 20 = 5.00
        await self._deliver(variant, 15)        # AVCO: 15 @ 5.00 = 75 (NOT the FIFO 70)

        entry = await self._delivery_entry()
        self.assertAlmostEqual(self._sum_leg(entry, self.cogs, "debit"), 75.0, places=2)
        self.assertAlmostEqual(self._sum_leg(entry, self.valuation, "credit"), 75.0, places=2)
