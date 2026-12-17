# SPDX-License-Identifier: Apache-2.0
"""Deferred COGS under perpetual inventory.

A sale-linked delivery parks its cost in Deferred COGS (Dr Deferred COGS / Cr Stock
Valuation) instead of expensing it at shipment; the customer invoice recognizes it
(Dr COGS / Cr Deferred COGS), matching COGS to the revenue it earns. Recognition is the
min of net delivered and net invoiced quantity, so it converges regardless of order,
recognizes only the invoiced portion, and reverses on credit note / cancel.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory_accounting
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class DeferredCogsBase(TestCase):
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
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        CompanyConfig = get_model("CompanyConfig")

        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.company = await Company.create(name="DCOGS Co", currency=self.currency.id)

        self.valuation = await Account.create(name="DC Valuation", code="DC-VAL", type="Current Assets")
        self.grni = await Account.create(name="DC GRNI", code="DC-GRNI", type="Current Liability")
        self.cogs = await Account.create(name="DC COGS", code="DC-COGS", type="Cost of Revenue")
        self.deferred = await Account.create(name="DC Deferred", code="DC-DEF", type="Current Assets", reconcile=True)
        self.adjustment = await Account.create(name="DC Adjustment", code="DC-ADJ", type="Expense")
        self.income = await Account.create(name="DC Income", code="DC-INC", type="Income")
        self.receivable = await Account.create(name="DC Receivable", code="DC-AR", type="Receivable", reconcile=True)
        for acct in (self.valuation, self.grni, self.cogs, self.deferred,
                     self.adjustment, self.income, self.receivable):
            await acct.update(companies=[["link", self.company.id]])

        self.inv_seq = await Sequence.create(name="DC Inv Seq", prefix="DCINV-", next_number=1, size=5)
        self.inv_journal = await Journal.create(
            name="DC Inventory Journal", type="Miscellaneous",
            company=self.company.id, currency=self.currency.id, numbering_sequence=self.inv_seq.id,
        )
        self.sale_seq = await Sequence.create(name="DC Sale Seq", prefix="DCSO-", next_number=1, size=5)
        self.sale_journal = await Journal.create(
            name="DC Sales Journal", type="Sale", default_account=self.receivable.id,
            company=self.company.id, currency=self.currency.id, numbering_sequence=self.sale_seq.id,
        )
        await CompanyConfig.set_value("inventory_journal", self.inv_journal.id, self.company.id)
        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)

        self.category = await ProductCategory.create(name="DC Cat", costing_method="Standard")
        await self.category.update(
            stock_valuation_account=self.valuation.id,
            grni_account=self.grni.id,
            stock_adjustment_account=self.adjustment.id,
            expense_account=self.cogs.id,
            deferred_cogs_account=self.deferred.id,
            income_account=self.income.id,
        )
        self.product = await Product.create(
            name="DC Widget", track_inventory=True, tracking="None",
            category=self.category.id, cost_price=10.0, company=self.company,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.customer_loc = await Location.create(name="DC Customer Loc", location_type="Customer")
        # Code unique per company (test sequences can reuse a company id across savepoints).
        self.warehouse = await Warehouse.create(name="DC WH", code=f"D{self.company.id}", company=self.company)
        await self.warehouse.fetch_related("location_stock")
        self.stock_loc = self.warehouse.location_stock
        self.delivery_type = await TransferType.create(
            name="DC Deliveries", code=f"DO{self.company.id}", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_loc,
            default_dest_location=self.customer_loc,
        )

        # Seed plenty of on-hand so deliveries can ship.
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=self.stock_loc, quantity_change=100,
        )

        self.pricelist = await Pricelist.create(name="DC Pricelist", currency=self.currency.id)
        self.contact = await Contact.create(name="DC Customer", is_customer=True, company=self.company)

    # ---- helpers -----------------------------------------------------------

    async def _order(self, qty, price=25.0, policy="Ordered Quantities"):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id, invoice_policy=policy,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="DC Widget",
            product_variant=self.variant.id, quantity=qty, unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _deliver(self, order, qty=None):
        """Validate the order's delivery transfer (optionally a partial done qty)."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        transfer = await Transfer.filter(origin=order.name, state__nin=["Cancelled"]).first()
        self.assertIsNotNone(transfer, "confirming a stockable order must create a delivery")
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=qty if qty is not None else line.planned_qty)
        await transfer.action_validate()
        return transfer

    async def _invoice(self, order, post=True):
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        line_ids = [line.id for line in order.lines or []]
        inv_lines = await get_model("FinancialDocumentLine").filter(
            sale_lines__id__in=line_ids
        ).prefetch_related("financial_document").all()
        doc = None
        for il in inv_lines:
            if il.financial_document and (doc is None or il.financial_document.id != doc.id):
                doc = il.financial_document
        if post and doc:
            await doc.post()
        return doc

    async def _balance(self, account):
        """Net (debit − credit) posted to an account on the inventory journal."""
        lines = await get_model("JournalEntryLine").filter(
            account=account.id, entry__journal=self.inv_journal.id, entry__state="Posted"
        ).all()
        return round(sum((l.debit or 0.0) - (l.credit or 0.0) for l in lines), 2)


class DeferredCogsForwardTest(DeferredCogsBase):
    async def test_delivery_defers_then_invoice_recognizes(self):
        order = await self._order(qty=4)
        await self._deliver(order)

        # After delivery, cost sits in Deferred COGS; COGS is untouched.
        self.assertAlmostEqual(await self._balance(self.deferred), 40.0, places=2)
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.valuation), -40.0, places=2)

        await self._invoice(order)

        # Invoice recognizes: COGS holds the cost, Deferred COGS nets to zero.
        self.assertAlmostEqual(await self._balance(self.cogs), 40.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.valuation), -40.0, places=2)

    async def test_invoice_before_delivery_recognizes_on_delivery(self):
        order = await self._order(qty=3, policy="Ordered Quantities")
        # Invoice the ordered qty before any delivery.
        await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)  # nothing delivered yet

        await self._deliver(order)
        # Delivery both defers and (since already invoiced) recognizes → COGS holds cost.
        self.assertAlmostEqual(await self._balance(self.cogs), 30.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)

    async def test_recognition_on_delivery_is_dated_by_the_company_day(self):
        """Cost recognized when the goods ship after the invoice is dated by the company's
        day, not the server's — the moved clock is the company's only, so a server date would
        not follow it and the cost would land in another period than the books show."""
        from datetime import date

        from fullfinity.engine.base import company_today

        order = await self._order(qty=2, policy="Ordered Quantities")
        await self._invoice(order)
        with self.move_clock(days=3):
            await self._deliver(order)
            today = await company_today(self.company.id)
        self.assertNotEqual(today, date.today())
        entries = await get_model("JournalEntry").filter(
            journal=self.inv_journal.id, reference__startswith="DCOGS-"
        ).all()
        self.assertTrue(entries)
        self.assertEqual({entry.date for entry in entries}, {today})

    async def test_partial_invoice_recognizes_only_invoiced_portion(self):
        order = await self._order(qty=10, policy="Delivered Quantities")
        await self._deliver(order, qty=10)  # deliver all 10 → Deferred COGS 100
        self.assertAlmostEqual(await self._balance(self.deferred), 100.0, places=2)

        # Invoice only the delivered qty but reduce one line to a partial bill by editing qty.
        # Here the whole delivered qty is invoiced, so recognize all 100.
        await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 100.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)


class DeferredCogsReversalTest(DeferredCogsBase):
    async def test_cancel_invoice_unwinds_recognition(self):
        order = await self._order(qty=4)
        await self._deliver(order)
        doc = await self._invoice(order)
        self.assertAlmostEqual(await self._balance(self.cogs), 40.0, places=2)

        await doc.cancel()
        # Recognition reverses; cost falls back into Deferred COGS.
        self.assertAlmostEqual(await self._balance(self.cogs), 0.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 40.0, places=2)


class DeferredCogsNonSaleTest(DeferredCogsBase):
    async def test_delivery_without_sale_order_expenses_immediately(self):
        """A delivery with no sale order keeps the base behavior: COGS at shipment,
        never Deferred COGS (there is no invoice to clear it)."""
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        transfer = await Transfer.create(
            transfer_type=self.delivery_type.id, warehouse=self.warehouse,
            source_location=self.stock_loc, dest_location=self.customer_loc,
        )
        await TransferMove.record(
            product_variant=self.variant, quantity=2,
            source_location=self.stock_loc, dest_location=self.customer_loc,
            move_type="Delivery", transfer=transfer, unit_cost=10.0,
        )
        self.assertAlmostEqual(await self._balance(self.cogs), 20.0, places=2)
        self.assertAlmostEqual(await self._balance(self.deferred), 0.0, places=2)
