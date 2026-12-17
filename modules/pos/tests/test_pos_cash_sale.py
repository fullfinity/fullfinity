# SPDX-License-Identifier: Apache-2.0
"""End-to-end POS vertical slice: open session -> cash sale -> stock decrement ->
close session -> balanced GL entry. Covers tax exclusive/inclusive, idempotent
finalize, and cash rounding.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module pos
"""

import asyncio
import json
import uuid

from datetime import date, datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import company_date, get_model, UserError
from fullfinity.engine.utils import utc_now


class PosTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        cls.Company = get_model("Company")
        cls.Currency = get_model("Currency")
        cls.Account = get_model("Account")
        cls.Journal = get_model("Journal")
        cls.Sequence = get_model("Sequence")
        cls.Tax = get_model("Tax")
        cls.TaxDistribution = get_model("TaxDistribution")
        cls.Contact = get_model("Contact")
        cls.Warehouse = get_model("Warehouse")
        cls.Location = get_model("Location")
        cls.Product = get_model("Product")
        cls.ProductVariant = get_model("ProductVariant")
        cls.StockLevel = get_model("StockLevel")
        cls.TransferMove = get_model("TransferMove")
        cls.PosRegister = get_model("PosRegister")
        cls.PosTenderType = get_model("PosTenderType")
        cls.PosCashRounding = get_model("PosCashRounding")
        cls.RegisterSession = get_model("RegisterSession")
        cls.PosSale = get_model("PosSale")

        u = uuid.uuid4().hex[:8]

        cls.company = await cls.Company.filter().first()
        await cls.company.fetch_related("currency")
        cls.currency = (
            cls.company.currency or await cls.Currency.filter(name="USD").first() or await cls.Currency.filter().first()
        )

        # Warehouse + locations
        cls.warehouse = await cls.Warehouse.filter().first()
        if not cls.warehouse:
            cls.warehouse = await cls.Warehouse.create(name=f"POS WH {u}", code=f"PW{u[:4]}", company=cls.company.id)
        await cls.warehouse.fetch_related("location_stock", "company")
        cls.stock_loc = cls.warehouse.location_stock
        cls.company = cls.warehouse.company or cls.company
        # Ensure the operating company has a currency (POS derives sale/session currency
        # from it; a real company always has one).
        await cls.company.fetch_related("currency")
        if not cls.company.currency:
            await cls.company.update(currency=cls.currency.id)
            await cls.company.fetch_related("currency")
        cls.currency = cls.company.currency
        cls.customer_loc = await cls.Location.filter(location_type="Customer").first()
        if not cls.customer_loc:
            cls.customer_loc = await cls.Location.create(name=f"Customers {u}", location_type="Customer")

        # Accounts
        cls.sales_account = await cls.Account.create(name=f"POS Sales {u}", code=f"4000-{u}", type="Income")
        cls.tax_account = await cls.Account.create(name=f"POS Tax {u}", code=f"2200-{u}", type="Current Liability")
        cls.tax_refund_account = await cls.Account.create(
            name=f"POS TaxRfnd {u}", code=f"2201-{u}", type="Current Liability"
        )
        cls.cash_account = await cls.Account.create(name=f"POS Cash {u}", code=f"1000-{u}", type="Bank and Cash")
        cls.cash_diff_account = await cls.Account.create(name=f"POS CashDiff {u}", code=f"6900-{u}", type="Expense")

        # Sequences + journals
        cls.sale_seq = await cls.Sequence.create(identifier=f"pos_sale_{u}", prefix="POS-", size=5, next_number=1)
        cls.cash_seq = await cls.Sequence.create(identifier=f"pos_cash_{u}", prefix="POSC-", size=5, next_number=1)
        cls.sale_journal = await cls.Journal.create(
            name=f"POS Sales {u}",
            type="Sale",
            default_account=cls.sales_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.sale_seq.id,
        )
        cls.cash_journal = await cls.Journal.create(
            name=f"POS Cash {u}",
            type="Cash",
            default_account=cls.cash_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.cash_seq.id,
        )

        # Cash tender
        cls.cash_tender = await cls.PosTenderType.create(
            name=f"Cash {u}",
            kind="Cash",
            journal=cls.cash_journal.id,
            is_cash=True,
            company=cls.company.id,
        )

        # Gift-card tender (posts to a gift-card liability account)
        cls.gc_account = await cls.Account.create(name=f"POS GiftCard {u}", code=f"2300-{u}", type="Current Liability")
        cls.gc_seq = await cls.Sequence.create(identifier=f"pos_gc_{u}", prefix="POSG-", size=5, next_number=1)
        cls.gc_journal = await cls.Journal.create(
            name=f"POS GiftCard {u}",
            type="Cash",
            default_account=cls.gc_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.gc_seq.id,
        )
        cls.gc_tender = await cls.PosTenderType.create(
            name=f"Gift Card {u}",
            kind="Gift Card",
            journal=cls.gc_journal.id,
            is_cash=False,
            company=cls.company.id,
        )

        # Customer-account ("on account") tender -> posts to receivable
        cls.ar_account = await cls.Account.create(
            name=f"POS AR {u}", code=f"1200-{u}", type="Receivable", reconcile=True
        )
        cls.ar_seq = await cls.Sequence.create(identifier=f"pos_ar_{u}", prefix="POSA-", size=5, next_number=1)
        cls.ar_journal = await cls.Journal.create(
            name=f"POS AR {u}",
            type="Cash",
            default_account=cls.ar_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.ar_seq.id,
        )

        # Invoice journal (Sale type, receivable default account) for invoice-from-POS
        cls.inv_seq = await cls.Sequence.create(identifier=f"pos_inv_{u}", prefix="POSI-", size=5, next_number=1)
        cls.inv_rev_seq = await cls.Sequence.create(identifier=f"pos_invr_{u}", prefix="POSIR-", size=5, next_number=1)
        cls.invoice_journal = await cls.Journal.create(
            name=f"POS Invoice {u}",
            type="Sale",
            default_account=cls.ar_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.inv_seq.id,
            reversal_numbering_sequence=cls.inv_rev_seq.id,
        )

        # Points-redemption tender (posts to a discount expense account). The
        # loyalty *program* itself is a promotions feature — created in the
        # pos_promotions test base, not here.
        cls.loyalty_exp_account = await cls.Account.create(name=f"POS Loyalty {u}", code=f"6800-{u}", type="Expense")
        cls.loyalty_seq = await cls.Sequence.create(identifier=f"pos_loy_{u}", prefix="POSL-", size=5, next_number=1)
        cls.loyalty_journal = await cls.Journal.create(
            name=f"POS Loyalty {u}",
            type="Cash",
            default_account=cls.loyalty_exp_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.loyalty_seq.id,
        )
        cls.loyalty_tender = await cls.PosTenderType.create(
            name=f"Points {u}",
            kind="Loyalty",
            journal=cls.loyalty_journal.id,
            is_cash=False,
            company=cls.company.id,
        )

        # Walk-in customer
        cls.walkin = await cls.Contact.create(name=f"Walk-in {u}", is_customer=True)

    async def _make_tax(self, rate, method):
        u = uuid.uuid4().hex[:6]
        tax = await self.Tax.create(
            name=f"Tax {rate} {method} {u}",
            rate=rate,
            computation_method=method,
            applies_on="Both",
            sequence=10,
        )
        await self.TaxDistribution.create(
            tax=tax.id,
            account=self.tax_account.id,
            refund_account=self.tax_refund_account.id,
            percentage=100.0,
        )
        return tax

    async def _make_product(self, price, tax=None, name=None):
        u = uuid.uuid4().hex[:6]
        product = await self.Product.create(
            name=name or f"POS Item {u}",
            track_inventory=True,
            sale_price=price,
        )
        if tax:
            await product.update(sale_taxes=[["link", tax.id]])
        variant = await self.ProductVariant.filter(product=product.id).first()
        return product, variant

    async def _company_register(self, company, warehouse):
        """Build a full register (accounts + journals + cash tender) for `company`."""
        u = uuid.uuid4().hex[:6]
        await company.fetch_related("currency")
        cur = (company.currency or self.currency).id
        inc = await self.Account.create(name=f"Sales {u}", code=f"4000-{u}", type="Income")
        cash = await self.Account.create(name=f"Cash {u}", code=f"1000-{u}", type="Bank and Cash")
        diff = await self.Account.create(name=f"Diff {u}", code=f"6900-{u}", type="Expense")
        sseq = await self.Sequence.create(identifier=f"sj_{u}", prefix=f"SJ{u}-", size=5, next_number=1)
        cseq = await self.Sequence.create(identifier=f"cj_{u}", prefix=f"CJ{u}-", size=5, next_number=1)
        sj = await self.Journal.create(
            name=f"SJ {u}",
            type="Sale",
            default_account=inc.id,
            company=company.id,
            currency=cur,
            numbering_sequence=sseq.id,
        )
        cj = await self.Journal.create(
            name=f"CJ {u}",
            type="Cash",
            default_account=cash.id,
            company=company.id,
            currency=cur,
            numbering_sequence=cseq.id,
        )
        tender = await self.PosTenderType.create(
            name=f"Cash {u}", kind="Cash", journal=cj.id, is_cash=True, company=company.id
        )
        await warehouse.fetch_related("location_stock")
        reg = await self.PosRegister.create(
            name=f"Reg {u}",
            code=f"R{u[:3]}",
            company=company.id,
            warehouse=warehouse.id,
            stock_location=warehouse.location_stock.id,
            customer_location=self.customer_loc.id,
            sale_journal=sj.id,
            sales_account=inc.id,
            cash_difference_account=diff.id,
            tender_types=[["link", tender.id]],
        )
        return reg, tender

    async def _add_stock(self, variant, qty, unit_cost=10.0):
        await self.TransferMove.record(
            product_variant=variant,
            quantity=qty,
            dest_location=self.stock_loc,
            move_type="Receipt",
            unit_cost=unit_cost,
            origin="POS test seed",
        )

    async def _make_register(self, cash_rounding=None, **extra):
        u = uuid.uuid4().hex[:6]
        return await self.PosRegister.create(
            name=f"Register {u}",
            code=f"R{u[:3]}",
            company=self.company.id,
            warehouse=self.warehouse.id,
            stock_location=self.stock_loc.id,
            customer_location=self.customer_loc.id,
            sale_journal=self.sale_journal.id,
            sales_account=self.sales_account.id,
            cash_difference_account=self.cash_diff_account.id,
            gift_card_account=self.gc_account.id,
            default_customer=self.walkin.id,
            cash_rounding=cash_rounding.id if cash_rounding else None,
            invoice_journal=self.invoice_journal.id,
            tender_types=[
                ["link", self.cash_tender.id],
                ["link", self.gc_tender.id],
                ["link", self.loyalty_tender.id],
            ],
            **extra,
        )


class TestPosCashSale(PosTestBase):
    async def test_cash_sale_end_to_end(self):
        """Open -> 2 units @ 50 + 10% exclusive tax -> pay 110 cash -> finalize ->
        stock -2 -> close -> one balanced, posted GL entry; cash reconciles."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        before = await self.StockLevel.get_quantity(variant, self.stock_loc)
        register = await self._make_register()

        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=100.0)

        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        await sale.fetch_related("lines")
        self.assertAlmostEqual(float(sale.subtotal), 100.0, places=2)
        self.assertAlmostEqual(float(sale.tax_total), 10.0, places=2)
        self.assertAlmostEqual(float(sale.total), 110.0, places=2)

        await sale.add_tender(self.cash_tender, 110.0)
        await sale.action_finalize()
        self.assertEqual(sale.state, "Done")

        after = await self.StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(before) - float(after), 2.0, places=2)

        await session.action_close(counted_cash=210.0)  # opening 100 + 110 cash sale
        self.assertEqual(session.state, "Closed")
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)

        await session.fetch_related("entry", "entry__lines")
        self.assertIsNotNone(session.entry)
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 110.0, places=2)

    async def test_cash_change_balances(self):
        """Over-tender cash (200 for a 110 sale -> 90 change): the close must book cash
        *kept* (110), not cash *tendered* (200) — a balanced entry, and the drawer
        reconciles against the net +110. Regression for the change-not-netted GL imbalance."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()

        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=100.0)

        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)  # 100 + 10 tax = 110
        await sale.add_tender(self.cash_tender, 200.0)         # over-tender
        await sale.fetch_related("tenders")
        self.assertAlmostEqual(float(sale.paid), 200.0, places=2)
        self.assertAlmostEqual(float(sale.change_due), 90.0, places=2)
        await sale.action_finalize()
        self.assertEqual(sale.state, "Done")

        # Cashier keeps 110, hands back 90 change -> drawer net +110 -> opening 100 = 210.
        await session.action_close(counted_cash=210.0)
        self.assertEqual(session.state, "Closed")
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)

        await session.fetch_related("entry", "entry__lines")
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)   # balanced (was off by 90 before)
        self.assertAlmostEqual(debit, 110.0, places=2)    # cash kept, not the 200 tendered

    async def test_tax_inclusive_backs_out(self):
        """A tax-included price of 110 with a 10% inclusive tax nets 100 + 10 tax."""
        tax = await self._make_tax(10.0, "Inclusive")
        product, variant = await self._make_product(110.0, tax)
        await self._add_stock(variant, 50)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=110.0)
        await sale.fetch_related("lines")
        self.assertAlmostEqual(float(sale.subtotal), 100.0, places=2)
        self.assertAlmostEqual(float(sale.tax_total), 10.0, places=2)
        self.assertAlmostEqual(float(sale.total), 110.0, places=2)

    async def test_finalize_is_idempotent(self):
        """A second finalize must not decrement stock again."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=3, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 165.0)
        await sale.action_finalize()
        mid = await self.StockLevel.get_quantity(variant, self.stock_loc)
        await sale.action_finalize()  # retry/sync — must be a no-op
        after = await self.StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(mid), float(after), places=2)


class TestPosRefund(PosTestBase):
    async def test_refund_restores_stock_and_reverses_gl(self):
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()

        # Original sale in session 1
        s1 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s1.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, s1)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 110.0)
        await sale.action_finalize()
        await s1.action_close(counted_cash=110.0)
        sold = await self.StockLevel.get_quantity(variant, self.stock_loc)  # 98

        # Refund in session 2
        s2 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s2.action_open(opening_float=200.0)
        refund = await self.PosSale.refund_from(sale, session=s2)
        await refund.fetch_related("lines")
        self.assertTrue(refund.is_refund)
        self.assertAlmostEqual(float(refund.subtotal), -100.0, places=2)
        self.assertAlmostEqual(float(refund.total), -110.0, places=2)
        await refund.add_tender(self.cash_tender, -110.0)
        await refund.action_finalize()

        restored = await self.StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(restored) - float(sold), 2.0, places=2)  # back +2

        await s2.action_close(counted_cash=90.0)  # 200 float - 110 refunded out
        self.assertAlmostEqual(float(s2.cash_difference), 0.0, places=2)
        await s2.fetch_related("entry", "entry__lines")
        self.assertEqual(s2.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in s2.entry.lines)
        credit = sum(float(l.credit or 0) for l in s2.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(credit, 110.0, places=2)  # cash out = 110


class TestPosDiscount(PosTestBase):
    async def test_order_discount_applies_to_lines_and_gl(self):
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        sale = await sale.apply_order_discount(10.0)  # 10% off the whole order
        self.assertAlmostEqual(float(sale.subtotal), 90.0, places=2)  # 100 - 10%
        self.assertAlmostEqual(float(sale.tax_total), 9.0, places=2)  # tax on discounted net
        self.assertAlmostEqual(float(sale.total), 99.0, places=2)
        await sale.add_tender(self.cash_tender, 99.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=99.0)
        await session.fetch_related("entry", "entry__lines")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 99.0, places=2)  # Dr cash 99 = Cr sales 90 + tax 9

    async def test_a_refund_gives_back_the_discounted_price(self):
        """A refund copied the unit price and line discount but not the order discount,
        so a sale rung at 10% off was refunded at full price."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        sale = await sale.apply_order_discount(10.0)
        await sale.add_tender(self.cash_tender, 99.0)
        await sale.action_finalize()
        refund = await self.PosSale.refund_from(sale, session=session)
        refund = await self.PosSale.filter(id=refund.id).first()
        self.assertAlmostEqual(float(refund.total), -99.0, places=2)

class TestPosInvoice(PosTestBase):
    async def _allow_on_account(self, value=True):
        await get_model("CompanyConfig").set_value("pos_allow_on_account", value, company_id=self.company.id)

    async def test_on_account_is_refused_when_the_company_has_switched_it_off(self):
        """Regression: Allow On-Account Sales only hid the register's button — the server
        invoiced a sale on account for any caller with the setting off."""
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        cust = await self.Contact.create(name=f"Credit {uuid.uuid4().hex[:6]}", is_customer=True)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        await self._allow_on_account(False)
        su = uuid.uuid4().hex
        with self.assertRaises(UserError):
            await self.PosSale.invoice_on_account(
                register_id=register.id, session_id=session.id,
                lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
                customer_id=cust.id, sale_uuid=su,
            )
        self.assertFalse(await self.PosSale.filter(uuid=su).exists())   # nothing was built

    async def test_invoice_on_account_settles_by_invoice_no_tender(self):
        """On-account settlement: build the sale, raise a posted customer invoice (open AR),
        finalize with NO tender. The customer pays the invoice later; the session close doesn't
        touch it (revenue booked by the invoice, no cash collected)."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self.Contact.create(name=f"Credit {uuid.uuid4().hex[:6]}", is_customer=True, entity_type="Company")
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        await self._allow_on_account()
        su = uuid.uuid4().hex
        res = await self.PosSale.invoice_on_account(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su,
        )
        self.assertTrue(res.get("invoice_id"))

        sale = await self.PosSale.filter(uuid=su).first()
        self.assertEqual(sale.state, "Done")
        self.assertAlmostEqual(float(sale.paid or 0), 0.0, places=2)  # no money collected
        await sale.fetch_related("tenders", "invoice")
        self.assertFalse(sale.tenders)                                # no tender leg
        self.assertIsNotNone(sale.invoice)                            # settled by the invoice
        self.assertEqual(sale.invoice.state, "Posted")
        self.assertAlmostEqual(float(sale.invoice.total_amount or 0), 110.0, places=2)

        # Stock still moved (goods left the shelf).
        self.assertAlmostEqual(float(await self.StockLevel.get_quantity(variant, self.stock_loc)), 98.0, places=2)

        # Close: the on-account sale contributes nothing (no cash; revenue via the invoice).
        await session.action_close(counted_cash=0.0)
        self.assertAlmostEqual(float(session.cash_difference or 0), 0.0, places=2)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        accts = [l.account.id for l in (session.entry.lines if session.entry else []) if l.account]
        self.assertNotIn(self.sales_account.id, accts)  # revenue not recognized at close


    async def test_on_account_invoice_is_dated_by_the_company_day(self):
        """The invoice a sale on account raises is dated by the company's day, not the
        server's — the moved clock is the company's only, so a server date would not follow."""
        from datetime import date

        from fullfinity.engine.base import company_today

        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        cust = await self.Contact.create(name=f"Credit {uuid.uuid4().hex[:6]}", is_customer=True)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        await self._allow_on_account()
        su = uuid.uuid4().hex
        with self.move_clock(days=3):
            await self.PosSale.invoice_on_account(
                register_id=register.id, session_id=session.id,
                lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
                customer_id=cust.id, sale_uuid=su,
            )
            today = await company_today(self.company.id)
        self.assertNotEqual(today, date.today())
        sale = await self.PosSale.filter(uuid=su).prefetch_related("invoice").first()
        self.assertEqual(sale.invoice.date, today)


class TestPosCashMoves(PosTestBase):
    async def test_cash_in_out_affects_expected_cash(self):
        product, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=100.0)
        await session.add_cash_move("Out", 30.0, reason="petty cash")
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=120.0)  # 100 float + 50 cash - 30 out
        self.assertAlmostEqual(float(session.expected_cash), 120.0, places=2)
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)


class TestPosMultiCompany(PosTestBase):
    async def test_register_books_to_its_own_company(self):
        """A register in company B: its session, sale, and close entry all belong to B."""
        Company = get_model("Company")
        u = uuid.uuid4().hex[:6]
        cob = await Company.create(name=f"Co B {u}", currency=self.currency.id)
        whb = await self.Warehouse.create(name=f"WH B {u}", code=f"B{u[:4]}", company=cob.id)
        await whb.fetch_related("location_stock")
        reg_b, cash_b = await self._company_register(cob, whb)
        product, variant = await self._make_product(50.0)
        await self.TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=whb.location_stock,
            move_type="Receipt",
            unit_cost=10.0,
            origin="seed B",
        )
        # No company passed -> derived from the register (company B)
        session = await self.RegisterSession.create(register=reg_b.id)
        self.assertEqual(session.company_id, cob.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(reg_b, session)
        self.assertEqual(sale.company_id, cob.id)
        await sale.add_line(variant, qty=1, unit_price=50.0)
        await sale.add_tender(cash_b, 50.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=50.0)
        await session.fetch_related("entry", "entry__company")
        self.assertEqual(session.entry.company.id, cob.id)  # GL posts to company B


class TestPosUiFlow(PosTestBase):
    async def test_bootstrap_checkout_close(self):
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        await product.update(sale_allowed=True)
        register = await self._make_register()

        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertIsNone(boot["session"])
        self.assertTrue(any(p["variant_id"] == variant.id for p in boot["products"]))
        self.assertTrue(any(t["kind"] == "Cash" for t in boot["tenders"]))

        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        self.assertEqual(sess["state"], "Open")

        receipt = await self.PosSale.checkout(
            register.id,
            sess["id"],
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 110.0}],
            sale_uuid="ui-test-1",
        )
        self.assertEqual(receipt["state"], "Done")
        self.assertAlmostEqual(receipt["total"], 110.0, places=2)
        self.assertEqual(len(receipt["lines"]), 1)
        # The fiscal/localization slot is always present so the register can render it
        # unconditionally, and empty without a localization module (see test_receipt_blocks).
        self.assertEqual(receipt["blocks"], [])

        # Idempotent: re-submitting the same uuid returns the same sale, no double stock
        before = await self.StockLevel.get_quantity(variant, self.stock_loc)
        receipt2 = await self.PosSale.checkout(
            register.id,
            sess["id"],
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 110.0}],
            sale_uuid="ui-test-1",
        )
        self.assertEqual(receipt2["id"], receipt["id"])
        after = await self.StockLevel.get_quantity(variant, self.stock_loc)
        self.assertAlmostEqual(float(before), float(after), places=2)

        report = await self.RegisterSession.close_ui(sess["id"], counted_cash=110.0)
        self.assertEqual(report["state"], "Closed")
        self.assertAlmostEqual(report["gross"], 110.0, places=2)

    async def test_quote_then_split_pay(self):
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)

        q = await self.PosSale.quote(
            register.id,
            sess["id"],
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            sale_uuid="q-1",
        )
        self.assertAlmostEqual(q["total"], 110.0, places=2)  # authoritative, with tax
        self.assertAlmostEqual(q["tax"], 10.0, places=2)

        receipt = await self.PosSale.pay(
            "q-1",
            tenders=[
                {"tender_type_id": self.cash_tender.id, "amount": 60.0},
                {"tender_type_id": self.cash_tender.id, "amount": 50.0},
            ],
        )
        self.assertEqual(receipt["state"], "Done")
        self.assertAlmostEqual(receipt["paid"], 110.0, places=2)
        self.assertEqual(len(receipt["tenders"]), 2)


class TestPosReport(PosTestBase):
    async def test_session_report_totals(self):
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=50.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 110.0)
        await sale.action_finalize()

        rpt = await session.report()  # X report mid-session
        self.assertEqual(rpt["sale_count"], 1)
        self.assertEqual(rpt["refund_count"], 0)
        self.assertAlmostEqual(rpt["net"], 100.0, places=2)
        self.assertAlmostEqual(rpt["tax"], 10.0, places=2)
        self.assertAlmostEqual(rpt["gross"], 110.0, places=2)
        self.assertAlmostEqual(sum(rpt["tenders"].values()), 110.0, places=2)
        self.assertAlmostEqual(sum(rpt["taxes"].values()), 10.0, places=2)
        self.assertAlmostEqual(rpt["expected_cash"], 160.0, places=2)  # 50 float + 110 cash

        await session.action_close(counted_cash=160.0)
        zrpt = await session.report()  # Z report at close
        self.assertEqual(zrpt["state"], "Closed")
        self.assertAlmostEqual(zrpt["cash_difference"], 0.0, places=2)

    async def test_x_report_expects_the_cash_kept_not_the_cash_handed_over(self):
        """A 200 note for a 110 sale leaves 110 in the drawer. Regression: the X report —
        whose expected figure the register's close dialog shows — expected 200, while the
        close itself expected 110, so a cashier who counted right was shown 90 short."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=50.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 200.0)
        await sale.action_finalize()

        rpt = await session.report()
        self.assertAlmostEqual(rpt["expected_cash"], 160.0, places=2)   # 50 float + 110 kept
        self.assertAlmostEqual(rpt["tenders"][self.cash_tender.name], 110.0, places=2)
        await session.action_close(counted_cash=rpt["expected_cash"])
        self.assertAlmostEqual(float(session.expected_cash), rpt["expected_cash"], places=2)
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)


class TestPosCashRounding(PosTestBase):
    async def test_cash_rounding_balances(self):
        """Rounding the cash total to 0.05 posts a rounding line and the entry balances."""
        rounding = await self.PosCashRounding.create(name="Nickel", rounding=0.05, strategy="Half-Up")
        tax = await self._make_tax(0.0, "Exclusive")  # no tax to isolate rounding
        product, variant = await self._make_product(10.02, tax)
        await self._add_stock(variant, 50)
        register = await self._make_register(cash_rounding=rounding)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=10.02)
        await sale.fetch_related("lines")
        self.assertAlmostEqual(float(sale.total), 10.02, places=2)
        self.assertAlmostEqual(float(sale.rounded_total), 10.00, places=2)
        await sale.add_tender(self.cash_tender, 10.00)
        await sale.action_finalize()
        await session.action_close(counted_cash=10.00)
        await session.fetch_related("entry", "entry__lines")
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)


class _FakeDisplaySocket:
    """Stands in for a connected customer display's WebSocket — records the frames the
    ws:fanout relay delivers to it."""

    def __init__(self):
        self.sent = []

    async def send_text(self, text):
        self.sent.append(text)


class TestPosCustomerDisplay(PosTestBase):
    """Pairing token (mint / reuse / rotate) + the networked relay that replaced the old
    same-browser BroadcastChannel. The relay is exercised end-to-end in-process: push_display
    publishes over the real Valkey ws:fanout and a locally-held socket receives it — the same
    path a paired tablet / built-in terminal screen uses over /pos/display/ws."""

    async def test_pair_display_mints_reuses_and_rotates_token(self):
        reg = await self._make_register()
        self.assertFalse(reg.display_token)  # nothing paired until asked

        info = await self.PosRegister.pair_display(reg.id, "https://shop.example/")
        self.assertTrue(info["token"])
        self.assertIn("/pos/display?", info["url"])
        self.assertIn(f"token={info['token']}", info["url"])
        self.assertIn("db=", info["url"])
        self.assertTrue(info["qr"].startswith("data:image/svg+xml"))

        # Pair-once: re-pairing returns the SAME token (a device paired earlier keeps working).
        again = await self.PosRegister.pair_display(reg.id, "https://shop.example/")
        self.assertEqual(again["token"], info["token"])

        # Rotate revokes: a fresh token, different from the old one.
        rotated = await self.PosRegister.rotate_display_token(reg.id, "https://shop.example/")
        self.assertTrue(rotated["token"])
        self.assertNotEqual(rotated["token"], info["token"])

    async def test_push_display_relays_over_ws_and_caches_state(self):
        from fullfinity.engine.websocket import attach_socket, detach_socket, start_ws_listener, stop_ws_listener
        from fullfinity.engine.valkey import get_async_valkey

        reg = await self._make_register()

        # Nothing paired yet -> a no-op that never raises (a display must never block a sale).
        self.assertEqual(await self.PosRegister.push_display(reg.id, {"type": "idle"}), {"paired": False})

        info = await self.PosRegister.pair_display(reg.id, "https://shop.example")
        token = info["token"]
        key = f"posdisp:{token}"
        state = {"type": "cart", "total": 42.5, "lines": [{"qty": 2, "name": "Widget", "total": 42.5}]}

        sock = _FakeDisplaySocket()
        attach_socket(key, sock)
        await start_ws_listener()
        try:
            # Re-publish until the async pubsub subscription is live and delivers (no buffering).
            for _ in range(40):
                res = await self.PosRegister.push_display(reg.id, state)
                self.assertEqual(res, {"paired": True})
                await asyncio.sleep(0.05)
                if sock.sent:
                    break
            self.assertTrue(sock.sent, "paired display received nothing over the ws:fanout relay")
            self.assertEqual(json.loads(sock.sent[-1]), state)

            # Last state cached so a screen opened mid-sale catches up on connect.
            cached = await get_async_valkey("websockets_valkey").get(f"posdisp:state:{token}")
            if isinstance(cached, (bytes, bytearray)):
                cached = cached.decode()
            self.assertEqual(json.loads(cached), state)
        finally:
            detach_socket(key, sock)
            await stop_ws_listener()
            try:
                await get_async_valkey("websockets_valkey").delete(f"posdisp:state:{token}")
            except Exception:
                pass


class TestPosReturnWindow(PosTestBase):
    """The POS return window: a refund is blocked once a sale is older than the configured
    window (default 15 days), and the company-wide sale search flags out-of-window sales."""

    async def _finalized_sale(self, days_ago=0):
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()
        if days_ago:
            await self.PosSale.update([sale], created_date=utc_now() - timedelta(days=days_ago))
        return register, session, sale

    async def test_refund_blocked_past_default_window(self):
        """A sale older than the default 15-day window can't be refunded (full or partial)."""
        register, _, sale = await self._finalized_sale(days_ago=20)
        s2 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s2.action_open(opening_float=200.0)
        with self.assertRaises(UserError):
            await self.PosSale.refund_to_original(sale.uuid, s2.id)
        await sale.fetch_related("lines")
        with self.assertRaises(UserError):
            await self.PosSale.refund_partial(sale.uuid, s2.id, [{"line_id": sale.lines[0].id, "qty": 1}])

    async def test_refund_allowed_within_window(self):
        """A recent sale (inside the window) refunds via the uuid-based picker path."""
        register, _, sale = await self._finalized_sale(days_ago=3)
        s2 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s2.action_open(opening_float=200.0)
        receipt = await self.PosSale.refund_to_original(sale.uuid, s2.id)
        self.assertTrue(receipt.get("name"))
        self.assertTrue(await self.PosSale.filter(refunded_sale=sale.id, state="Done").exists())

    async def test_receipt_numbers_do_not_restart_each_shift(self):
        """Regression: numbered per shift, every shift's first sale was <code>-00001."""
        register = await self._make_register()
        names = []
        for _ in range(2):
            session = await self.RegisterSession.create(register=register.id, company=self.company.id)
            await session.action_open(opening_float=0.0)
            names.append((await self.PosSale.start(register, session)).name)
            await session.action_close(counted_cash=0.0)
        self.assertEqual(len(set(names)), 2, names)

    async def test_partly_refunded_sale_can_still_be_refunded(self):
        """A sale returned in part keeps its Refund button for the rest. Regression: the
        History screen called it Refunded as soon as ANY refund existed, so the remaining
        items could never be returned at the register."""
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=3, unit_price=50.0)
        await sale.add_tender(self.cash_tender, 150.0)
        await sale.action_finalize()
        await sale.fetch_related("lines")
        s2 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s2.action_open(opening_float=200.0)
        line_id = sale.lines[0].id

        await self.PosSale.refund_partial(sale.uuid, s2.id, [{"line_id": line_id, "qty": 1}])
        row = next(r for r in await self.PosSale.search_sales(sale.name) if r["uuid"] == sale.uuid)
        self.assertFalse(row["refunded"])

        await self.PosSale.refund_partial(sale.uuid, s2.id, [{"line_id": line_id, "qty": 2}])
        row = next(r for r in await self.PosSale.search_sales(sale.name) if r["uuid"] == sale.uuid)
        self.assertTrue(row["refunded"])

    async def test_search_sales_spans_sessions_and_flags_window(self):
        """search_sales finds any completed sale by receipt number, marking within_window."""
        _, _, fresh = await self._finalized_sale(days_ago=1)
        _, _, old = await self._finalized_sale(days_ago=30)
        fresh_rows = await self.PosSale.search_sales(fresh.name)
        self.assertTrue(any(r["uuid"] == fresh.uuid and r["within_window"] for r in fresh_rows))
        old_rows = await self.PosSale.search_sales(old.name)
        hit = next((r for r in old_rows if r["uuid"] == old.uuid), None)
        self.assertIsNotNone(hit)
        self.assertFalse(hit["within_window"])

    async def test_refund_succeeds_when_on_hand_negative(self):
        """A refund's stock return must succeed even when on-hand is already negative (POS
        sales can oversell). Regression: the return's Receipt was blocked by the non-negative
        guard because the result was still < 0, even though it's a stock *increase*."""
        _, variant = await self._make_product(50.0)
        await self._add_stock(variant, 1)  # only 1 on hand
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=3, unit_price=50.0)  # oversell -> on-hand -2
        await sale.add_tender(self.cash_tender, 150.0)
        await sale.action_finalize()
        before = float(await self.StockLevel.get_quantity(variant, self.stock_loc))
        self.assertLess(before, 0)  # driven negative

        s2 = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await s2.action_open(opening_float=200.0)
        receipt = await self.PosSale.refund_to_original(sale.uuid, s2.id)  # must not raise
        self.assertTrue(receipt.get("name"))
        after = float(await self.StockLevel.get_quantity(variant, self.stock_loc))
        self.assertAlmostEqual(after - before, 3.0, places=2)  # all 3 returned to stock


class TestPosBootstrapCatalog(PosTestBase):
    """ui_bootstrap: available_in_pos filters the grid, and grid grouping uses the
    POS category when set, else falls back to the internal product category."""

    async def _sellable(self, name, *, available_in_pos=True, pos_category=None):
        product, variant = await self._make_product(10.0, name=name)
        await product.update(
            sale_allowed=True,
            available_in_pos=available_in_pos,
            pos_category=pos_category.id if pos_category else None,
        )
        return product, variant

    async def test_bootstrap_availability_and_pos_category_grouping(self):
        PosCategory = get_model("PosCategory")
        drinks = await PosCategory.create(name="Drinks")

        # A: has a POS category -> groups under it.
        prod_a, _ = await self._sellable("Cola", pos_category=drinks)
        # B: no POS category -> ungrouped, NOT folded into the accounting tree.
        prod_b, _ = await self._sellable("Fallback Widget")
        # C: sellable but flagged off the till -> excluded entirely.
        prod_c, var_c = await self._sellable("Backroom Service", available_in_pos=False)

        register, _ = await self._company_register(self.company, self.warehouse)
        boot = await self.PosRegister.ui_bootstrap(register.id)

        by_name = {p["name"]: p for p in boot["products"]}
        self.assertIn("Cola", by_name)
        self.assertIn("Fallback Widget", by_name)
        self.assertNotIn("Backroom Service", by_name)  # available_in_pos=False hidden

        # A grouped under the POS category (namespaced "pos:<id>").
        cola = by_name["Cola"]
        self.assertEqual(cola["category"], "Drinks")
        self.assertIn(f"pos:{drinks.id}", cola["category_path"])

        # B is UNGROUPED. It used to fall back to the product's internal category, which
        # put the accounting tree on the counter: that tree is shaped for reporting, root
        # and all, so a category literally named "All" appeared as a chip beside the
        # register's own All, and two different chips could carry the same word. The two
        # taxonomies answer different questions — what kind of thing this is on the books,
        # versus what the cashier reaches for — and only the second belongs here.
        #
        # An ungrouped product is still sold, searched, scanned and shown under All. That
        # reads as "the grid is not organised yet", which is true and fixable in Setup.
        widget = by_name["Fallback Widget"]
        self.assertEqual(widget["category_path"], [])
        self.assertFalse(
            any(c.startswith("prod:") for c in widget["category_path"]),
            "the internal category tree must not reach the register",
        )

        # The categories payload carries the used POS node, keyed by its namespaced id —
        # and nothing from the internal tree.
        cats = {c["id"]: c for c in boot["categories"]}
        self.assertIn(f"pos:{drinks.id}", cats)
        self.assertEqual(cats[f"pos:{drinks.id}"]["name"], "Drinks")
        self.assertFalse(
            [c for c in cats if c.startswith("prod:")],
            "only POS categories group the register's grid",
        )


class TestPosPrintBeforePayment(PosTestBase):
    """Direct-store-delivery / commit-then-collect: printing the receipt COMMITS the sale
    (invoice booked, stock delivered) BEFORE payment. Cash collected after settles the
    receivable (invoice -> Paid); no cash = left on account (invoice open). The session close
    touches AR only for these paid invoices, and never recognizes their revenue twice."""

    async def _dsd_customer(self):
        return await self.Contact.create(
            name=f"Route {uuid.uuid4().hex[:6]}", is_customer=True, entity_type="Company"
        )

    async def test_commit_on_print_invoices_finalizes_stock_unpaid(self):
        """Print = commit: the sale is Done, invoiced (open AR), stock delivered — with NO
        payment yet. This is the anti-fraud invariant: recorded the instant it prints."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        su = uuid.uuid4().hex
        receipt = await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su,
        )
        sale = await self.PosSale.filter(uuid=su).first()
        self.assertEqual(sale.state, "Done")                          # committed
        self.assertAlmostEqual(float(sale.paid or 0), 0.0, places=2)  # before any payment
        await sale.fetch_related("invoice")
        self.assertIsNotNone(sale.invoice)                            # booked revenue + open AR
        self.assertEqual(sale.invoice.state, "Posted")
        self.assertAlmostEqual(float(sale.invoice.total_amount or 0), 110.0, places=2)
        self.assertNotEqual(sale.invoice.payment_status, "Paid")      # unpaid at commit
        self.assertAlmostEqual(
            float(await self.StockLevel.get_quantity(variant, self.stock_loc)), 98.0, places=2
        )
        self.assertAlmostEqual(float(receipt["rounded_total"]), 110.0, places=2)  # receipt = goods

    async def test_dsd_cash_settles_and_reconciles_invoice(self):
        """Cash collected after the receipt: settles the receivable. Close books a balanced
        entry (cash dr / AR cr — NOT revenue again), the drawer reconciles, and the invoice
        flips to Paid via reconciliation."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        su = uuid.uuid4().hex
        await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su,
        )
        await self.PosSale.settle_committed(su, [{"tender_type_id": self.cash_tender.id, "amount": 110.0}])
        sale = await self.PosSale.filter(uuid=su).first()
        self.assertAlmostEqual(float(sale.paid or 0), 110.0, places=2)

        await session.action_close(counted_cash=110.0)  # drawer holds the 110 collected
        self.assertEqual(session.state, "Closed")
        self.assertAlmostEqual(float(session.cash_difference or 0), 0.0, places=2)

        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)   # balanced
        self.assertAlmostEqual(debit, 110.0, places=2)    # cash in
        accts = [l.account.id for l in session.entry.lines if l.account]
        self.assertNotIn(self.sales_account.id, accts)    # revenue NOT re-recognized at close

        await sale.fetch_related("invoice")
        self.assertEqual(sale.invoice.payment_status, "Paid")               # reconciled
        self.assertAlmostEqual(float(sale.invoice.total_due or 0), 0.0, places=2)

    async def test_dsd_on_account_leaves_invoice_open(self):
        """No cash collected (left on account): the invoice stays open, the close touches
        neither its revenue nor its AR — the rep is accountable for the open receivable."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        su = uuid.uuid4().hex
        await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su,
        )
        # no settle_committed -> stays on account
        await session.action_close(counted_cash=0.0)
        self.assertAlmostEqual(float(session.cash_difference or 0), 0.0, places=2)

        sale = await self.PosSale.filter(uuid=su).first()
        await sale.fetch_related("invoice")
        self.assertNotEqual(sale.invoice.payment_status, "Paid")            # still owed
        self.assertAlmostEqual(float(sale.invoice.total_due or 0), 110.0, places=2)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        accts = [l.account.id for l in (session.entry.lines if session.entry else []) if l.account]
        self.assertNotIn(self.sales_account.id, accts)

    async def test_offline_commit_dates_invoice_to_delivery(self):
        """An offline route commit syncs on reconnect but must book the invoice to the DELIVERY
        date (committed_date), not the sync date — so revenue lands in the right period."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        delivery = date.today() - timedelta(days=3)
        su = uuid.uuid4().hex
        await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su, committed_date=delivery.isoformat(),
        )
        sale = await self.PosSale.filter(uuid=su).first()
        await sale.fetch_related("invoice")
        self.assertEqual(sale.invoice.state, "Posted")
        self.assertEqual(sale.invoice.date, delivery)  # delivery date, NOT today

    async def test_an_offline_sale_is_booked_on_the_companys_day_of_its_moment(self):
        """The register sends the moment the receipt printed, in UTC. It is booked on the
        company's day of that moment — the UTC date is the neighbouring day's books for a
        company far from UTC. The company is placed where the date differs from UTC now."""
        from datetime import datetime as _dt, timezone as _tz

        zone = "Pacific/Kiritimati" if _dt.now(_tz.utc).hour >= 10 else "Pacific/Pago Pago"
        await self.company.update(timezone=zone)
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        printed = _dt.now(_tz.utc)
        su = uuid.uuid4().hex
        await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su, committed_date=printed.isoformat().replace("+00:00", "Z"),
        )
        sale = await self.PosSale.filter(uuid=su).first()
        await sale.fetch_related("invoice")
        expected = await company_date(printed, self.company.id)
        self.assertNotEqual(expected, printed.date())
        self.assertEqual(sale.invoice.date, expected)

    async def test_credit_limit_blocks_over_and_allows_under(self):
        """Online commit: within the limit commits; the one that would breach it is blocked."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        await cust.update(credit_limit=150.0)
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        su1 = uuid.uuid4().hex
        await self.PosSale.commit_on_print(  # 110 <= 150 limit -> commits
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su1,
        )
        su2 = uuid.uuid4().hex
        with self.assertRaises(UserError):  # 110 + 110 = 220 > 150 -> blocked
            await self.PosSale.commit_on_print(
                register_id=register.id, session_id=session.id,
                lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
                customer_id=cust.id, sale_uuid=su2,
            )
        s2 = await self.PosSale.filter(uuid=su2).first()
        self.assertNotEqual(s2.state if s2 else None, "Done")  # blocked sale did not finalize

    async def test_offline_over_limit_commits_flagged(self):
        """An OFFLINE commit over the limit is NOT rejected (goods delivered) — it commits and
        is flagged for credit-control review."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        await cust.update(credit_limit=50.0)  # 110 exceeds immediately
        register = await self._make_register(print_before_payment=True)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        su = uuid.uuid4().hex
        await self.PosSale.commit_on_print(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
            customer_id=cust.id, sale_uuid=su, committed_date=date.today().isoformat(),
        )
        sale = await self.PosSale.filter(uuid=su).first()
        self.assertEqual(sale.state, "Done")
        self.assertTrue(sale.over_credit_limit)  # committed but flagged

    async def test_credit_limit_blocks_normal_pos_on_account(self):
        """The credit gate is general — a normal (non-delivery) register's On Account is blocked
        over the limit too."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self._dsd_customer()
        await cust.update(credit_limit=50.0)  # 110 on-account exceeds
        register = await self._make_register()  # normal register, not print-before-payment
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        # On-account allowed, so what refuses the sale below is the credit limit.
        await get_model("CompanyConfig").set_value("pos_allow_on_account", True, company_id=self.company.id)
        with self.assertRaises(UserError):
            await self.PosSale.invoice_on_account(
                register_id=register.id, session_id=session.id,
                lines=[{"variant_id": variant.id, "qty": 2, "unit_price": 50.0}],
                customer_id=cust.id, sale_uuid=uuid.uuid4().hex,
            )
