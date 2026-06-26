"""End-to-end POS vertical slice: open session -> cash sale -> stock decrement ->
close session -> balanced GL entry. Covers tax exclusive/inclusive, idempotent
finalize, and cash rounding.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module pos
"""

import uuid

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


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
        cls.sale_seq = await cls.Sequence.create(identifier=f"pos_sale_{u}", prefix="POS/", size=5, next_number=1)
        cls.cash_seq = await cls.Sequence.create(identifier=f"pos_cash_{u}", prefix="POSC/", size=5, next_number=1)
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
        cls.gc_seq = await cls.Sequence.create(identifier=f"pos_gc_{u}", prefix="POSG/", size=5, next_number=1)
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
        cls.ar_seq = await cls.Sequence.create(identifier=f"pos_ar_{u}", prefix="POSA/", size=5, next_number=1)
        cls.ar_journal = await cls.Journal.create(
            name=f"POS AR {u}",
            type="Cash",
            default_account=cls.ar_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.ar_seq.id,
        )
        cls.account_tender = await cls.PosTenderType.create(
            name=f"On Account {u}",
            kind="Customer Account",
            journal=cls.ar_journal.id,
            is_cash=False,
            company=cls.company.id,
        )

        # Invoice journal (Sale type, receivable default account) for invoice-from-POS
        cls.inv_seq = await cls.Sequence.create(identifier=f"pos_inv_{u}", prefix="POSI/", size=5, next_number=1)
        cls.inv_rev_seq = await cls.Sequence.create(identifier=f"pos_invr_{u}", prefix="POSIR/", size=5, next_number=1)
        cls.invoice_journal = await cls.Journal.create(
            name=f"POS Invoice {u}",
            type="Sale",
            default_account=cls.ar_account.id,
            company=cls.company.id,
            currency=cls.currency.id,
            numbering_sequence=cls.inv_seq.id,
            reversal_numbering_sequence=cls.inv_rev_seq.id,
        )

        # Loyalty program + points-redemption tender (posts to a discount expense account)
        cls.loyalty_program = await get_model("LoyaltyProgram").create(
            name=f"Rewards {u}",
            points_per_unit=1.0,
            currency_per_point=0.05,
            company=cls.company.id,
        )
        cls.loyalty_exp_account = await cls.Account.create(name=f"POS Loyalty {u}", code=f"6800-{u}", type="Expense")
        cls.loyalty_seq = await cls.Sequence.create(identifier=f"pos_loy_{u}", prefix="POSL/", size=5, next_number=1)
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
            product_type="Storable",
            sale_price=price,
        )
        if tax:
            await product.update(sale_taxes=[["L", tax.id]])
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
        sseq = await self.Sequence.create(identifier=f"sj_{u}", prefix=f"SJ{u}/", size=5, next_number=1)
        cseq = await self.Sequence.create(identifier=f"cj_{u}", prefix=f"CJ{u}/", size=5, next_number=1)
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
            tender_types=[["L", tender.id]],
        )
        return reg, tender

    async def _make_gift_card(self, balance):
        Coupon = get_model("Coupon")
        u = uuid.uuid4().hex[:6]
        return await Coupon.create(
            code=f"GC{u}",
            coupon_type="Gift Card",
            initial_balance=balance,
            state="Active",
            currency=self.currency.id,
            company=self.company.id,
        )

    async def _add_stock(self, variant, qty, unit_cost=10.0):
        await self.TransferMove.record(
            product_variant=variant,
            quantity=qty,
            dest_location=self.stock_loc,
            move_type="Receipt",
            unit_cost=unit_cost,
            origin="POS test seed",
        )

    async def _make_register(self, cash_rounding=None, loyalty_program=None):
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
            loyalty_program=loyalty_program.id if loyalty_program else None,
            tender_types=[
                ["L", self.cash_tender.id],
                ["L", self.gc_tender.id],
                ["L", self.account_tender.id],
                ["L", self.loyalty_tender.id],
            ],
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


class TestPosGiftCard(PosTestBase):
    async def test_gift_card_tender_debits_balance_and_posts(self):
        product, variant = await self._make_product(40.0)  # no tax, isolate the tender
        await self._add_stock(variant, 10)
        gc = await self._make_gift_card(50.0)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=40.0)
        await sale.add_tender(self.gc_tender, 40.0, coupon=gc)
        await sale.action_finalize()

        await gc.fetch_related("transactions")
        balance = (gc.initial_balance or 0) + sum(tx.amount or 0 for tx in (gc.transactions or []))
        self.assertAlmostEqual(float(balance), 10.0, places=2)  # 50 - 40

        await session.action_close(counted_cash=0.0)
        await session.fetch_related("entry", "entry__lines")
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 40.0, places=2)  # Dr gift-card liability = Cr sales


class TestPosCustomerAccount(PosTestBase):
    async def test_on_account_posts_to_receivable_with_contact(self):
        product, variant = await self._make_product(60.0)  # no tax
        await self._add_stock(variant, 10)
        cust = await self.Contact.create(name=f"Acct Cust {uuid.uuid4().hex[:6]}", is_customer=True)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=cust)
        await sale.add_line(variant, qty=1, unit_price=60.0)
        await sale.add_tender(self.account_tender, 60.0)
        await sale.action_finalize()

        await session.action_close(counted_cash=0.0)
        await session.fetch_related("entry", "entry__lines", "entry__lines__contact", "entry__lines__account")
        self.assertEqual(session.entry.state, "Posted")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        # the receivable debit line carries the customer contact
        ar_line = next(l for l in lines if l.account and l.account.id == self.ar_account.id)
        self.assertAlmostEqual(float(ar_line.debit), 60.0, places=2)
        self.assertIsNotNone(ar_line.contact)
        self.assertEqual(ar_line.contact.id, cust.id)

    async def test_on_account_uses_commercial_parent_for_person(self):
        """A Person customer's on-account debt posts to their parent company's AR."""
        product, variant = await self._make_product(30.0)
        await self._add_stock(variant, 10)
        u = uuid.uuid4().hex[:6]
        parent = await self.Contact.create(name=f"Acme {u}", is_customer=True, entity_type="Company")
        person = await self.Contact.create(name=f"John {u}", is_customer=True, entity_type="Person", parent=parent.id)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=person)
        await sale.add_line(variant, qty=1, unit_price=30.0)
        await sale.add_tender(self.account_tender, 30.0)
        await sale.action_finalize()
        await session.action_close(counted_cash=0.0)
        await session.fetch_related("entry", "entry__lines", "entry__lines__contact", "entry__lines__account")
        ar_line = next(l for l in session.entry.lines if l.account and l.account.id == self.ar_account.id)
        self.assertEqual(ar_line.contact.id, parent.id)  # parent, not the person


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

    async def test_coupon_percentage_discount(self):
        Coupon = get_model("Coupon")
        u = uuid.uuid4().hex[:6]
        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        coupon = await Coupon.create(
            code=f"SAVE10{u}",
            coupon_type="Discount",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=100.0)
        sale = await sale.apply_coupon(coupon.code)
        self.assertAlmostEqual(float(sale.total), 90.0, places=2)
        self.assertEqual(sale.coupon_id, coupon.id)


class TestPosInvoice(PosTestBase):
    async def test_invoice_books_revenue_and_close_settles_receivable(self):
        """An invoiced sale: the invoice books revenue/tax (Dr AR / Cr income+tax);
        the session close only settles the payment (Dr cash / Cr AR) — no double-count."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(50.0, tax)
        await self._add_stock(variant, 100)
        cust = await self.Contact.create(name=f"B2B {uuid.uuid4().hex[:6]}", is_customer=True, entity_type="Company")
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=cust)
        await sale.add_line(variant, qty=2, unit_price=50.0)  # 100 + 10 tax = 110
        await sale.add_tender(self.cash_tender, 110.0)
        await sale.action_finalize()

        invoice = await sale.action_invoice()
        self.assertEqual(invoice.state, "Posted")

        await session.action_close(counted_cash=110.0)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 110.0, places=2)
        accts = [l.account.id for l in lines if l.account]
        self.assertIn(self.ar_account.id, accts)  # receivable settled
        self.assertNotIn(self.sales_account.id, accts)  # revenue not re-recognized here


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


class TestPosSellGiftCard(PosTestBase):
    async def test_sell_gift_card_creates_coupon_and_liability(self):
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_gift_card_sale(50.0)
        await sale.fetch_related("lines")
        self.assertAlmostEqual(float(sale.total), 50.0, places=2)  # tax-free
        self.assertAlmostEqual(float(sale.tax_total), 0.0, places=2)
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()

        line = await get_model("PosSaleLine").filter(sale=sale.id, creates_gift_card=True).first()
        await line.fetch_related("gift_card")
        self.assertIsNotNone(line.gift_card)
        self.assertAlmostEqual(float(line.gift_card.initial_balance), 50.0, places=2)

        await session.action_close(counted_cash=50.0)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 50.0, places=2)
        accts = [l.account.id for l in lines if l.account]
        self.assertIn(self.gc_account.id, accts)  # liability credited
        self.assertNotIn(self.sales_account.id, accts)  # no income recognized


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


class TestPosLoyalty(PosTestBase):
    async def test_earn_and_redeem_points(self):
        """Pay part of a sale with points (redeem) and earn on the net; the loyalty
        tender posts to a discount-expense account and the close balances."""
        program = self.loyalty_program  # 1 pt / unit, 0.05 per point
        cust = await self.Contact.create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(cust, program)
        await card.earn(2000.0)  # preload

        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register(loyalty_program=program)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=cust)
        await sale.add_line(variant, qty=1, unit_price=100.0)
        await sale.add_tender(self.cash_tender, 30.0)
        await sale.add_tender(self.loyalty_tender, 70.0)  # 70 / 0.05 = 1400 points
        await sale.action_finalize()

        card = await LoyaltyCard.filter(id=card.id).first()
        # 2000 - 1400 redeemed + 100 earned (net 100 * 1) = 700
        self.assertAlmostEqual(float(card.points), 700.0, places=2)

        await session.action_close(counted_cash=30.0)  # only cash counts to the drawer
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(credit, 100.0, places=2)  # Cr sales 100 = Dr cash 30 + Dr loyalty 70
        accts = [l.account.id for l in lines if l.account]
        self.assertIn(self.loyalty_exp_account.id, accts)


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


class TestPosTenderLookups(PosTestBase):
    """The register BFF lookups + the UI's split-tender checkout path (the offline
    queue posts tenders, incl. gift-card coupon_id, straight to PosSale.checkout)."""

    async def test_lookup_gift_card(self):
        gc = await self._make_gift_card(75.0)
        info = await self.PosRegister.lookup_gift_card(gc.code)
        self.assertEqual(info["id"], gc.id)
        self.assertAlmostEqual(info["balance"], 75.0, places=2)

    async def test_lookup_gift_card_unknown_raises(self):
        with self.assertRaises(UserError):
            await self.PosRegister.lookup_gift_card("NOPE-NO-SUCH-CARD")

    async def test_checkout_cash_plus_giftcard_via_coupon_id(self):
        product, variant = await self._make_product(100.0)  # no tax, isolate tenders
        await self._add_stock(variant, 10)
        gc = await self._make_gift_card(40.0)
        register = await self._make_register()
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        receipt = await self.PosSale.checkout(
            register.id, sess["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[
                {"tender_type_id": self.gc_tender.id, "amount": 40.0, "coupon_id": gc.id},
                {"tender_type_id": self.cash_tender.id, "amount": 60.0},
            ],
            sale_uuid="split-gc-1",
        )
        self.assertEqual(receipt["state"], "Done")
        self.assertAlmostEqual(receipt["paid"], 100.0, places=2)
        # The gift card was drawn down by 40.
        gc = await get_model("Coupon").filter(id=gc.id).first()
        await gc.fetch_related("transactions")
        bal = (gc.initial_balance or 0) + sum(tx.amount or 0 for tx in (gc.transactions or []))
        self.assertAlmostEqual(float(bal), 0.0, places=2)

    async def test_lookup_loyalty(self):
        program = self.loyalty_program  # 0.05 per point
        cust = await self.Contact.create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(cust, program)
        await card.earn(1000.0)
        register = await self._make_register(loyalty_program=program)
        info = await self.PosRegister.lookup_loyalty(register.id, cust.id)
        self.assertAlmostEqual(info["points"], 1000.0, places=2)
        self.assertAlmostEqual(info["value"], 50.0, places=2)  # 1000 * 0.05

    async def test_lookup_loyalty_no_program_is_empty(self):
        register = await self._make_register()  # no loyalty program on this register
        info = await self.PosRegister.lookup_loyalty(register.id, None)
        self.assertAlmostEqual(info["value"], 0.0, places=2)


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
