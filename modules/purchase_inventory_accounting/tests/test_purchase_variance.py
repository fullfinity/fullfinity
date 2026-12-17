# SPDX-License-Identifier: Apache-2.0
"""Vendor-bill purchase-price / FX variance reconciliation.

Receipts value goods at the PO price at the receipt-date rate and freeze that cost.
When the vendor bill lands at a different price or FX rate, this module resolves the
GR/IR residual: price variance revalues on-hand stock (or hits COGS if consumed), the
FX-rate variance goes to P&L (never inventory, per IAS 21), and GR/IR nets to zero.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module purchase_inventory_accounting
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class PurchaseVarianceBase(TestCase):
    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        Contact = get_model("Contact")
        CompanyConfig = get_model("CompanyConfig")

        self.usd = await Currency.filter(name="USD").first() or await Currency.create(
            name="USD", symbol="$", rounding=0.01, active=True
        )
        self.eur = await Currency.filter(name="EUR").include_archived().first() or await Currency.create(
            name="EUR", symbol="E", rounding=0.01, active=True
        )
        self.company = await Company.create(name="PV Co", currency=self.usd.id)
        # 1 EUR = 1.10 USD at receipt time.
        await CurrencyRate.create(
            currency=self.eur.id, company=self.company.id, date=date.today() - timedelta(days=5), rate=1.10
        )

        self.valuation = await Account.create(name="PV Valuation", code="PV-VAL", type="Current Assets")
        self.grir = await Account.create(name="PV GRNI", code="PV-GRIR", type="Current Liability")
        self.cogs = await Account.create(name="PV COGS", code="PV-COGS", type="Expense")
        self.adjustment = await Account.create(name="PV Adjustment", code="PV-ADJ", type="Expense")
        self.payable = await Account.create(name="PV Payable", code="PV-AP", type="Payable", reconcile=True)
        self.fx_gain = await Account.create(name="PV FX Gain", code="PV-FXG", type="Income")
        self.fx_loss = await Account.create(name="PV FX Loss", code="PV-FXL", type="Expense")
        self.ppv = await Account.create(name="PV Price Variance", code="PV-PPV", type="Cost of Revenue")
        for acct in (self.valuation, self.grir, self.cogs, self.adjustment, self.payable, self.fx_gain,
                     self.fx_loss, self.ppv):
            await acct.update(companies=[["link", self.company.id]])

        self.inv_seq = await Sequence.create(name="PV Inv Seq", prefix="PVINV-", next_number=1, size=5)
        self.inv_journal = await Journal.create(
            name="PV Inventory Journal", type="Miscellaneous",
            company=self.company.id, currency=self.usd.id, numbering_sequence=self.inv_seq.id,
        )
        self.pur_seq = await Sequence.create(name="PV Pur Seq", prefix="PVBILL-", next_number=1, size=5)
        self.pur_journal = await Journal.create(
            name="PV Purchase Journal", type="Purchase", default_account=self.payable.id,
            company=self.company.id, currency=self.usd.id, numbering_sequence=self.pur_seq.id,
        )

        await CompanyConfig.set_value("inventory_journal", self.inv_journal.id, self.company.id)
        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("currency_exchange_gain", self.fx_gain.id, self.company.id)
        await Mapping.set_account("currency_exchange_loss", self.fx_loss.id, self.company.id)
        await Mapping.set_account("purchase_price_variance", self.ppv.id, self.company.id)

        self.category = await ProductCategory.create(name="PV Cat", costing_method="FIFO")
        await self.category.update(
            stock_valuation_account=self.valuation.id,
            grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id,
            expense_account=self.cogs.id,
        )
        self.product = await Product.create(
            name="PV Widget", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=0.0, company=self.company,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.supplier_loc = await Location.create(name="PV Supplier", location_type="Supplier")
        self.customer_loc = await Location.create(name="PV Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="PV WH", code="PVW", company=self.company)
        # Use the warehouse's own stock location (company-linked) so on-hand is attributable.
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock
        self.receipt_type = await TransferType.create(
            name="PV Receipts", code="PVT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.supplier_loc,
            default_dest_location=self.stock_loc,
        )
        self.vendor = await Contact.create(name="PV Vendor", is_vendor=True, company=self.company)

    async def _confirm_po(self, qty, unit_price, currency=None, variant=None):
        """Create and confirm a PO (receipt Transfer created, not yet validated)."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, operation_type=self.receipt_type.id,
            currency=(currency or self.usd).id,
        )
        await PurchaseOrderLine.create(
            order=po.id, display_type="Product", description="PV Widget",
            product_variant=(variant or self.variant).id, quantity=qty, unit_price=unit_price,
        )
        await po.action_confirm()
        return po, await PurchaseOrderLine.filter(order=po.id, display_type="Product").first()

    async def _validate_receipt(self, po):
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        receipt = await Transfer.filter(origin=po.name).first()
        for line in await TransferLine.filter(transfer=receipt).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

    async def _receive(self, qty, unit_price, currency=None):
        """Confirm a PO and validate its receipt; returns the PO line."""
        po, po_line = await self._confirm_po(qty, unit_price, currency=currency)
        await self._validate_receipt(po)
        return po_line

    async def _deliver(self, qty):
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=self.variant, quantity=qty,
            source_location=self.stock_loc, dest_location=self.customer_loc,
            move_type="Delivery", origin="PV-ship",
        )

    async def _bill_and_post(self, po_line, qty, unit_price, currency=None, exchange_rate=1.0):
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        bill = await FinancialDocument.create(
            type="Vendor Bill", contact=self.vendor.id, company=self.company.id,
            currency=(currency or self.usd).id, journal=self.pur_journal.id,
            exchange_rate=exchange_rate, date=date.today(), due_date=date.today() + timedelta(days=30),
        )
        # The bill line references the PO line's product (the kit variant for a kit PO).
        await po_line.fetch_related("product_variant")
        bill_line = await FinancialDocumentLine.create(
            financial_document=bill.id, product=po_line.product_variant.id, description="PV Widget",
            quantity=qty, unit_price=unit_price, account=self.cogs.id,
        )
        await po_line.update(bill_lines=[["link", bill_line.id]])
        await bill.post()
        return bill

    async def _variance_entry(self):
        """The variance journal entries posted to the inventory journal (reference PV-…)."""
        JournalEntry = get_model("JournalEntry")
        entries = await JournalEntry.filter(journal=self.inv_journal).prefetch_related(
            "lines", "lines__account"
        ).all()
        return [e for e in entries if (e.reference or "").startswith("PV-")]

    async def _reversal_entry(self):
        """Variance reversal entries (reference PV-REV-…)."""
        JournalEntry = get_model("JournalEntry")
        entries = await JournalEntry.filter(journal=self.inv_journal).prefetch_related(
            "lines", "lines__account"
        ).all()
        return [e for e in entries if (e.reference or "").startswith("PV-REV-")]

    def _sum(self, entry, account, side):
        total = 0.0
        for line in entry.lines or []:
            if line.account and line.account.id == account.id:
                total += (line.debit if side == "debit" else line.credit) or 0.0
        return total

    async def _inventory_value(self):
        CostLayer = get_model("CostLayer")
        layers = await CostLayer.filter(product_variant=self.variant).all()
        return sum(l.total_cost or 0.0 for l in layers)


class TestPurchasePriceVariance(PurchaseVarianceBase):
    async def test_price_increase_on_hand_revalues_inventory(self):
        # Receive 10 @ $8 -> layer $80; bill at $9 -> $10 price variance, all on hand.
        po_line = await self._receive(10, 8.0)
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)

        await self._bill_and_post(po_line, 10, 9.0)

        entries = await self._variance_entry()
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(entry.state, "Posted")
        # Dr Stock Valuation 10 / Cr GR/IR 10.
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.cogs, "debit"), 0.0, places=2)
        # Inventory revalued to $90 (10 @ $9).
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)

    async def test_variance_progress_is_written_onto_the_frozen_line(self):
        """Reconciliation runs AFTER the post froze the bill line, and writes its trackers
        there. The suite's ambient elevation skips the freeze, so the write is made
        un-elevated here: it used to fail the post with "'Variance Reconciled Qty' is locked"."""
        from fullfinity.engine.context import elevate_ctx
        from fullfinity.modules.purchase_inventory_accounting.models._variance_engine import _record_progress

        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        line = await get_model("FinancialDocumentLine").filter(financial_document=bill.id).first()

        token = elevate_ctx.set(False)
        try:
            # A real change: the lock bites on a modification, not on an identical write.
            await _record_progress(line, variance_reconciled_qty=line.variance_reconciled_qty + 1)
        finally:
            elevate_ctx.reset(token)

    async def test_price_decrease_on_hand_revalues_down(self):
        po_line = await self._receive(10, 8.0)
        await self._bill_and_post(po_line, 10, 7.0)  # $1 cheaper -> -$10 variance

        entry = (await self._variance_entry())[0]
        # Cr Stock Valuation 10 / Dr GR/IR 10.
        self.assertAlmostEqual(self._sum(entry, self.valuation, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "debit"), 10.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 70.0, places=2)

    async def test_price_variance_consumed_hits_cogs(self):
        po_line = await self._receive(10, 8.0)
        await self._deliver(10)  # ship everything -> nothing on hand
        self.assertAlmostEqual(await self._inventory_value(), 0.0, places=2)

        await self._bill_and_post(po_line, 10, 9.0)

        entry = (await self._variance_entry())[0]
        # Consumed: Dr COGS 10 / Cr GR/IR 10; inventory untouched (already shipped).
        self.assertAlmostEqual(self._sum(entry, self.cogs, "debit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 0.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 0.0, places=2)

    async def test_no_variance_posts_nothing(self):
        po_line = await self._receive(10, 8.0)
        await self._bill_and_post(po_line, 10, 8.0)  # same price, same currency
        self.assertEqual(len(await self._variance_entry()), 0)


class TestPurchaseFxVariance(PurchaseVarianceBase):
    async def test_fx_rate_move_books_to_pl_not_inventory(self):
        # Receive 10 @ €8 at rate 1.10 -> layer $88 (frozen).
        po_line = await self._receive(10, 8.0, currency=self.eur)
        self.assertAlmostEqual(await self._inventory_value(), 88.0, places=2)

        # Bill same €8 but at rate 1.20: pure FX variance = 8 * (1.20-1.10) * 10 = $8.
        await self._bill_and_post(po_line, 10, 8.0, currency=self.eur, exchange_rate=1.20)

        entry = (await self._variance_entry())[0]
        # Dr Exchange Loss 8 / Cr GR/IR 8. Inventory NOT revalued (IAS 21).
        self.assertAlmostEqual(self._sum(entry, self.fx_loss, "debit"), 8.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "credit"), 8.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 0.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 88.0, places=2)

    async def test_price_and_fx_split(self):
        # Receive 10 @ €8 at 1.10 -> layer $88. Bill €9 at 1.20.
        #   price variance = (9-8) * 1.10 * 10 = $11 (on hand -> inventory)
        #   fx variance    = 9 * (1.20-1.10) * 10 = $9 (P&L)
        po_line = await self._receive(10, 8.0, currency=self.eur)
        await self._bill_and_post(po_line, 10, 9.0, currency=self.eur, exchange_rate=1.20)

        entry = (await self._variance_entry())[0]
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 11.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.fx_loss, "debit"), 9.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "credit"), 20.0, places=2)
        # Inventory frozen at receipt rate but revalued for price: 10 @ €9 @ 1.10 = $99.
        self.assertAlmostEqual(await self._inventory_value(), 99.0, places=2)


    async def test_receipt_rounding_is_not_an_exchange_difference(self):
        """A bill at the very rate the goods were received at has no exchange difference,
        however the receipt's per-unit rounding came out. 1,000 at €1.2345 at 1.10 is
        $1.35795 a unit, received at four decimals — a few cents off the $1,357.95 billed.
        Those cents are the goods' (found by the independent FX proof, tests/book_proofs.py
        `fx_realisation`, which saw them booked to exchange loss on a bill in the company's
        own currency)."""
        po_line = await self._receive(1000, 1.2345, currency=self.eur)
        received = await self._inventory_value()
        self.assertNotEqual(round(received, 2), 1357.95)  # the receipt's rounding is off by cents
        await self._bill_and_post(po_line, 1000, 1.2345, currency=self.eur, exchange_rate=1.10)

        entry = (await self._variance_entry())[0]
        self.assertAlmostEqual(self._sum(entry, self.fx_gain, "credit") + self._sum(entry, self.fx_loss, "debit"),
                               0.0, places=2)
        self.assertAlmostEqual(
            self._sum(entry, self.valuation, "debit") - self._sum(entry, self.valuation, "credit"),
            round(1357.95 - received, 2), places=2)
        self.assertAlmostEqual(await self._inventory_value(), 1357.95, places=2)

class TestFxVarianceRoundsHalfUp(PurchaseVarianceBase):
    """Money rounds one way: half up, at the company currency's step. The exchange difference
    on a bill was rounded with Python's round(), which reads the float's BINARY value and takes
    an exact half to the even neighbour: €4.02 billed at 1.25 against a receipt at 1.00 is
    exactly $1.005 of exchange difference, held as 1.00499999…, and round() booked 1.00."""

    async def test_an_exact_half_cent_rounds_up(self):
        await get_model("CurrencyRate").create(
            currency=self.eur.id, company=self.company.id, date=date.today(), rate=1.0
        )
        po_line = await self._receive(1, 4.02, currency=self.eur)         # layer $4.02
        await self._bill_and_post(po_line, 1, 4.02, currency=self.eur, exchange_rate=1.25)
        entries = await self._variance_entry()
        self.assertEqual(len(entries), 1)
        self.assertEqual(self._sum(entries[0], self.fx_loss, "debit"), 1.01)   # 4.02 × 0.25 = 1.005
        self.assertEqual(self._sum(entries[0], self.grir, "credit"), 1.01)


class TestStandardCostingVariance(PurchaseVarianceBase):
    async def setUp(self):
        await super().setUp()
        # Same product, but Standard costing at a fixed $8 standard cost.
        await self.category.update(costing_method="Standard")
        await self.product.update(cost_price=8.0)

    async def test_standard_costing_takes_whole_diff_to_purchase_price_variance(self):
        # Receipt values at standard $8 -> layer $80. Bill at $9 -> the whole $10 is the
        # purchase price variance — the same account a landed cost on standard goods goes
        # to — and inventory stays at standard cost.
        po_line = await self._receive(10, 8.0)
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)

        bill = await self._bill_and_post(po_line, 10, 9.0)

        entry = (await self._variance_entry())[0]
        self.assertAlmostEqual(self._sum(entry, self.ppv, "debit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.cogs, "debit"), 0.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.grir, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 0.0, places=2)
        # Inventory unchanged — standard cost holds.
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)

        # Cancelling the bill takes the variance back out of the same account.
        await bill.cancel()
        reversal = (await self._reversal_entry())[0]
        self.assertAlmostEqual(self._sum(reversal, self.ppv, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(reversal, self.grir, "debit"), 10.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)

    async def test_standard_without_a_standard_absorbs_the_bill_price(self):
        # No standard set: the goods come in at what they were bought for and the bill's
        # price difference is folded into them, as under FIFO — held at a standard of
        # nothing they would come in free and the whole cost would be a variance.
        await self.product.update(cost_price=0.0)
        po_line = await self._receive(10, 8.0)
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)

        await self._bill_and_post(po_line, 10, 9.0)

        entry = (await self._variance_entry())[0]
        self.assertAlmostEqual(self._sum(entry, self.valuation, "debit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entry, self.ppv, "debit"), 0.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)


class TestVarianceTriggersAndReversal(PurchaseVarianceBase):
    async def test_bill_before_receipt_reconciles_on_receipt(self):
        # Bill posts before the goods arrive: nothing to reconcile yet...
        po, po_line = await self._confirm_po(10, 8.0)
        await self._bill_and_post(po_line, 10, 9.0)
        self.assertEqual(len(await self._variance_entry()), 0)

        # ...the receipt-validate trigger recognizes it when the goods arrive.
        await self._validate_receipt(po)
        entries = await self._variance_entry()
        self.assertEqual(len(entries), 1)
        self.assertAlmostEqual(self._sum(entries[0], self.valuation, "debit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(entries[0], self.grir, "credit"), 10.0, places=2)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)

    async def test_receipt_then_bill_posts_exactly_once(self):
        # Receipt-side trigger fires first (no bill yet → no-op), bill-side posts once.
        po_line = await self._receive(10, 8.0)
        await self._bill_and_post(po_line, 10, 9.0)
        self.assertEqual(len(await self._variance_entry()), 1)

    async def test_cancel_reverses_variance_and_inventory(self):
        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)

        await bill.cancel()
        # Inventory back to the receipt value; a reversal entry unwinds the GL.
        self.assertAlmostEqual(await self._inventory_value(), 80.0, places=2)
        revs = await self._reversal_entry()
        self.assertEqual(len(revs), 1)
        self.assertAlmostEqual(self._sum(revs[0], self.valuation, "credit"), 10.0, places=2)
        self.assertAlmostEqual(self._sum(revs[0], self.grir, "debit"), 10.0, places=2)

    async def test_reversal_is_dated_by_the_company_day(self):
        """The variance reversal a cancelled bill posts is dated by the company's day, not
        the server's — the moved clock is the company's only, so a server date would not
        follow it and the entry would land in the wrong period."""
        from fullfinity.engine.base import company_today

        po_line = await self._receive(10, 8.0)
        bill = await self._bill_and_post(po_line, 10, 9.0)
        with self.move_clock(days=3):
            await bill.cancel()
            today = await company_today(self.company.id)
        self.assertNotEqual(today, date.today())
        revs = await self._reversal_entry()
        self.assertEqual(len(revs), 1)
        self.assertEqual(revs[0].date, today)

    async def test_two_partial_bills_reconcile_their_shares(self):
        po_line = await self._receive(10, 8.0)
        await self._bill_and_post(po_line, 6, 9.0)
        await self._bill_and_post(po_line, 4, 9.0)
        entries = await self._variance_entry()
        total_val = sum(self._sum(e, self.valuation, "debit") for e in entries)
        self.assertAlmostEqual(total_val, 10.0, places=2)  # $1 * 10 units across both bills
        self.assertAlmostEqual(await self._inventory_value(), 90.0, places=2)

    async def test_over_billed_qty_capped_at_received(self):
        # Received 6 (full PO of 6) but billed 10 @ +$1: only the 6 received units
        # reconcile (variance $6); the extra 2 billed units have no receipt to match.
        po_line = await self._receive(6, 8.0)
        await self._bill_and_post(po_line, 10, 9.0)
        entries = await self._variance_entry()
        total_val = sum(self._sum(e, self.valuation, "debit") for e in entries)
        self.assertAlmostEqual(total_val, 6.0, places=2)


class TestKitBillVariance(PurchaseVarianceBase):
    async def setUp(self):
        await super().setUp()
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        # FIFO components valued 6:4 for the kit-price allocation basis.
        self.comp_a = await Product.create(
            name="KV Comp A", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=6.0, company=self.company,
        )
        self.comp_b = await Product.create(
            name="KV Comp B", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=4.0, company=self.company,
        )
        self.var_a = await ProductVariant.filter(product=self.comp_a).first()
        self.var_b = await ProductVariant.filter(product=self.comp_b).first()

        self.kit = await Product.create(name="KV Kit", is_kit=True, company=self.company)
        self.kit_variant = await ProductVariant.filter(product=self.kit).first()
        bom = await Bom.create(product=self.kit, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=self.var_a, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=self.var_b, quantity=1.0)

    async def _grir_balance(self):
        """Net GR/IR movement across all inventory-journal entries (Dr − Cr)."""
        JournalEntry = get_model("JournalEntry")
        entries = await JournalEntry.filter(journal=self.inv_journal).prefetch_related(
            "lines", "lines__account"
        ).all()
        dr = sum(self._sum(e, self.grir, "debit") for e in entries)
        cr = sum(self._sum(e, self.grir, "credit") for e in entries)
        return round(dr - cr, 2)

    async def test_kit_bill_clears_component_grir_no_double_count(self):
        # PO 5 kits @ $20 -> component receipts credit GR/IR $100 (A $60 + B $40).
        # The kit bill (phantom) isn't retargeted, so without us GR/IR would dangle and the
        # cost would double-count. Bill 5 @ $22: we move the $100 component cost out of the
        # expense line into GR/IR (Dr GR/IR 100 / Cr Expense 100), clearing GR/IR to zero
        # and leaving the $10 variance (110 - 100) in P&L.
        po, po_line = await self._confirm_po(5, 20.0, variant=self.kit_variant)
        await self._validate_receipt(po)
        # After receipt, component receipts have credited GR/IR by $100.
        self.assertAlmostEqual(await self._grir_balance(), -100.0, places=2)

        await self._bill_and_post(po_line, 5, 22.0)

        entries = await self._variance_entry()
        self.assertEqual(len(entries), 1)
        self.assertAlmostEqual(self._sum(entries[0], self.grir, "debit"), 100.0, places=2)
        self.assertAlmostEqual(self._sum(entries[0], self.cogs, "credit"), 100.0, places=2)
        # GR/IR nets to zero — no dangling clearing balance, no double-count.
        self.assertAlmostEqual(await self._grir_balance(), 0.0, places=2)

    async def test_kit_cancel_reverses_grir_clearing(self):
        po, po_line = await self._confirm_po(5, 20.0, variant=self.kit_variant)
        await self._validate_receipt(po)
        bill = await self._bill_and_post(po_line, 5, 22.0)
        self.assertAlmostEqual(await self._grir_balance(), 0.0, places=2)

        await bill.cancel()
        # Reversed: GR/IR back to the dangling receipt credit it had before the bill.
        self.assertAlmostEqual(await self._grir_balance(), -100.0, places=2)
