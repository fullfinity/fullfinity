# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""When a sales commission is actually created — driven through real invoices and real payments.

The existing commission tests build plans, rules and calculations in isolation and create
Commission rows by hand. That is why both triggers could be completely broken while the suite
stayed green: nothing ever posted an invoice and watched for a commission to appear.

So every test here starts from a posted customer invoice with real lines and, where payment
matters, settles it through the Record Payment wizard — the path the product actually uses.
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class CommissionTriggerBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()

        Account = get_model("Account")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Group = get_model("Group")
        Journal = get_model("Journal")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        ProductVariant = get_model("ProductVariant")
        Sequence = get_model("Sequence")
        User = get_model("User")

        u = uuid.uuid4().hex[:8]
        cls.u = u

        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Commission Co {u}", currency=cls.usd.id)

        cls.receivable = await Account.create(
            name="AR", code=f"1200-CT-{u}", type="Receivable", reconcile=True
        )
        cls.income = await Account.create(name="Income", code=f"4000-CT-{u}", type="Income")
        cls.bank = await Account.create(name="Bank", code=f"1100-CT-{u}", type="Bank and Cash")
        cls.outstanding_receipts = await Account.create(
            name="Outstanding Receipts", code=f"1201-CT-{u}", type="Receivable", reconcile=True
        )
        cls.outstanding_payments = await Account.create(
            name="Outstanding Payments", code=f"2101-CT-{u}", type="Payable", reconcile=True
        )

        cls.sale_journal = await Journal.create(
            name=f"Sales CT {u}", type="Sale", default_account=cls.receivable.id,
            company=cls.company.id, currency=cls.usd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"ct_inv_{u}", prefix=f"CT-INV-{u}-", size=4, next_number=1
            )).id,
        )
        cls.bank_journal = await Journal.create(
            name=f"Bank CT {u}", type="Bank", default_account=cls.bank.id,
            payment_debit_account=cls.outstanding_receipts.id,
            payment_credit_account=cls.outstanding_payments.id,
            company=cls.company.id, currency=cls.usd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"ct_bnk_{u}", prefix=f"CT-BNK-{u}-", size=4, next_number=1
            )).id,
        )

        cls.customer = await Contact.create(
            name=f"Commission Customer {u}", is_customer=True, entity_type="Company"
        )
        cls.category = await ProductCategory.create(
            name=f"Widgets {u}", income_account=cls.income.id
        )
        cls.product = await Product.create(
            name=f"Widget {u}", default_code=f"WID-{u}", category=cls.category.id,
            sale_price=100.0, sale_allowed=True,
        )
        cls.variant = await ProductVariant.filter(product=cls.product[0].id).first()

        internal = await Group.filter(identifier="core_internal").first()
        cls.salesperson = (await User.create(
            name=f"Salesperson {u}",
            email=f"sales-{u}@example.com",
            active=True,
            groups=[["link", [internal.id]]] if internal else None,
        ))[0]

    async def _plan(self, trigger_on, rate=10.0):
        """A plan covering our salesperson, with one general percentage rule."""
        CommissionPlan = get_model("CommissionPlan")
        CommissionRule = get_model("CommissionRule")

        plan = (await CommissionPlan.create(
            name=f"{trigger_on} {uuid.uuid4().hex[:6]}",
            trigger_on=trigger_on,
            active=True,
            company=self.company.id,
            users=[["link", [self.salesperson.id]]],
        ))[0]
        await CommissionRule.create(
            plan=plan.id, name="General", commission_type="Percentage",
            rate=rate, based_on="Subtotal", active=True,
        )
        return plan

    async def _invoice(self, amount=1000.0, post=True):
        FinancialDocument = get_model("FinancialDocument")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            journal=self.sale_journal.id,
            company=self.company.id,
            currency=self.usd.id,
            user=self.salesperson.id,
            date=date.today(),
            due_date=date.today() + timedelta(days=30),
        ))[0]
        await invoice.update(lines=[["create", {
            "product": self.variant.id,
            "description": "Widget",
            "quantity": 1.0,
            "unit_price": amount,
            "account": self.income.id,
        }]])
        if post:
            await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def _pay(self, invoice, amount=None):
        """Settle through the Record Payment wizard — the path the product actually uses."""
        FinancialDocument = get_model("FinancialDocument")
        Wizard = get_model("RecordPaymentWizard")
        due = invoice.total_due
        wizard = await Wizard.new({
            "financial_document": invoice.id,
            "amount": due if amount is None else amount,
            "date": date.today(),
            "journal": self.bank_journal.id,
            "currency": self.usd.id,
            "invoice_number": invoice.number,
            "amount_due": due,
            "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def _commissions(self, invoice, plan=None):
        Commission = get_model("Commission")
        query = {"invoice": invoice.id}
        if plan:
            query["plan"] = plan.id
        return await Commission.filter(**query).all()


class TestInvoicePostedTrigger(CommissionTriggerBase):
    async def test_posting_creates_a_commission(self):
        """The rule matching reads the line's variant. It read a field that does not exist, and
        `_sync_commissions` logs and swallows — so this produced nothing, silently."""
        plan = await self._plan("Invoice Posted")
        invoice = await self._invoice(amount=1000.0)

        commissions = await self._commissions(invoice, plan)
        self.assertEqual(len(commissions), 1)
        self.assertEqual(commissions[0].commission_amount, 100.0)
        self.assertEqual(commissions[0].user_id, self.salesperson.id)

    async def test_the_commission_records_the_rate_it_was_earned_at(self):
        """"Rate %" was never written, so every commission read 0.00."""
        plan = await self._plan("Invoice Posted", rate=10.0)
        invoice = await self._invoice(amount=1000.0)
        commission = (await self._commissions(invoice, plan))[0]
        self.assertAlmostEqual(commission.rate, 10.0, places=4)

    async def test_a_paid_trigger_plan_does_not_fire_on_posting(self):
        plan = await self._plan("Invoice Paid")
        invoice = await self._invoice(amount=1000.0)
        self.assertEqual(await self._commissions(invoice, plan), [])

    async def test_posting_is_idempotent_per_plan(self):
        plan = await self._plan("Invoice Posted")
        invoice = await self._invoice(amount=1000.0)

        await invoice._sync_commissions("Invoice Posted")

        self.assertEqual(len(await self._commissions(invoice, plan)), 1)


class TestInvoicePaidTrigger(CommissionTriggerBase):
    async def test_paying_through_the_wizard_creates_the_commission(self):
        """The bug this seam exists for. The trigger used to hang off `register_payment`, which
        the wizard never calls — so a salesperson on a paid-trigger plan was never paid."""
        plan = await self._plan("Invoice Paid")
        invoice = await self._invoice(amount=1000.0)
        self.assertEqual(await self._commissions(invoice, plan), [])

        invoice = await self._pay(invoice)
        self.assertEqual(invoice.payment_status, "Paid")

        commissions = await self._commissions(invoice, plan)
        self.assertEqual(len(commissions), 1)
        self.assertEqual(commissions[0].commission_amount, 100.0)

    async def test_a_partial_payment_does_not_fire_it(self):
        """Half the money is not "Invoice Paid" — firing here would pay commission on revenue
        that may never arrive."""
        plan = await self._plan("Invoice Paid")
        invoice = await self._invoice(amount=1000.0)

        invoice = await self._pay(invoice, amount=invoice.total_due / 2.0)

        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertEqual(await self._commissions(invoice, plan), [])

    async def test_settling_the_remainder_fires_it_once(self):
        plan = await self._plan("Invoice Paid")
        invoice = await self._invoice(amount=1000.0)

        invoice = await self._pay(invoice, amount=400.0)
        self.assertEqual(await self._commissions(invoice, plan), [])

        invoice = await self._pay(invoice)
        self.assertEqual(invoice.payment_status, "Paid")
        self.assertEqual(len(await self._commissions(invoice, plan)), 1)

    async def test_a_posted_trigger_plan_does_not_fire_again_on_payment(self):
        """Both triggers run over the same invoice; a plan must produce one commission, not two."""
        plan = await self._plan("Invoice Posted")
        invoice = await self._invoice(amount=1000.0)
        self.assertEqual(len(await self._commissions(invoice, plan)), 1)

        invoice = await self._pay(invoice)
        self.assertEqual(len(await self._commissions(invoice, plan)), 1)

    async def test_an_invoice_with_no_salesperson_earns_nothing(self):
        FinancialDocument = get_model("FinancialDocument")
        plan = await self._plan("Invoice Paid")
        invoice = await self._invoice(amount=1000.0)
        await FinancialDocument.update([invoice], user=None)

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        invoice = await self._pay(invoice)

        self.assertEqual(await self._commissions(invoice, plan), [])


class TestInvoiceLevelBases(CommissionTriggerBase):
    """A rule based on the invoice's subtotal or total pays once for the invoice. It used to be
    applied to every matching LINE and summed, so a three-line invoice paid it three times."""

    async def _three_line_invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.usd.id, user=self.salesperson.id,
            date=date.today(), due_date=date.today() + timedelta(days=30),
        ))[0]
        await invoice.update(lines=[
            ["create", {"product": self.variant.id, "description": "Widget", "quantity": 1.0,
                        "unit_price": price, "account": self.income.id}]
            for price in (333.33, 333.33, 333.33)
        ])
        return await FinancialDocument.filter(id=invoice.id).first()

    async def test_subtotal_rule_pays_once_and_rounds_to_the_currency(self):
        plan = await self._plan("Invoice Paid", rate=10.0)
        invoice = await self._three_line_invoice()
        self.assertAlmostEqual(invoice.subtotal, 999.99, places=2)
        amount = await plan.calculate_commission_for_invoice(invoice)
        self.assertEqual(amount, 100.0)  # 10% of 999.99, rounded — not 3 x 99.999

    async def test_line_subtotal_rule_still_pays_per_line(self):
        CommissionRule = get_model("CommissionRule")
        plan = await self._plan("Invoice Paid", rate=10.0)
        rule = await CommissionRule.filter(plan=plan.id).first()
        await rule.update(based_on="Line Subtotal")
        invoice = await self._three_line_invoice()
        amount = await plan.calculate_commission_for_invoice(invoice)
        self.assertEqual(amount, 100.0)  # 3 x 33.333 = 99.999, rounded


class TestCommissionFailureIsVisible(CommissionTriggerBase):
    async def test_a_failed_commission_does_not_block_posting_and_is_written_on_the_invoice(self):
        """Posting must not be blocked by a commission fault, and the fault must not be silent:
        it used to reach the log alone, which is how every commission went missing unnoticed."""
        from unittest import mock

        plan = await self._plan("Invoice Posted")

        async def failing(self, invoice):
            raise RuntimeError("commission rule is broken")

        with mock.patch.object(get_model("CommissionPlan"), "calculate_commission_for_invoice", failing):
            invoice = await self._invoice(amount=1000.0)

        self.assertEqual(invoice.state, "Posted")
        self.assertEqual(len(await self._commissions(invoice, plan)), 0)
        notes = await get_model("Message").filter(
            model="FinancialDocument", document=invoice.id, message_type="Note").all()
        self.assertTrue(any("commission rule is broken" in (n.content or "") for n in notes),
                        "the commission failure is only in the log")


class TestForeignCurrencyInvoice(CommissionTriggerBase):
    """A commission is earned in the invoice's COMPANY currency — the one its plan's
    thresholds and fixed rates are written in, and the one the salesperson is paid in. The
    invoice's figures cross over at the invoice's own exchange rate. They used to be read as
    if they were already the company's: a $50 fixed commission on a euro invoice was €50, and
    a $800 minimum was tested against the euro subtotal."""

    async def setUp(self):
        await super().setUp()
        CurrencyRate = get_model("CurrencyRate")
        self.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        if not self.eur.active:
            await self.eur.update(active=True)
        # 1 EUR = 2 USD, so a euro figure doubles in the company's dollars.
        existing = await CurrencyRate.filter(
            currency=self.eur.id, company=self.company.id, date=date.today()
        ).first()
        if existing:
            await existing.update(rate=2.0)
        else:
            await CurrencyRate.create(currency=self.eur.id, company=self.company.id, rate=2.0, date=date.today())

    async def _euro_invoice(self, amount, post=False):
        FinancialDocument = get_model("FinancialDocument")
        invoice = (await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.eur.id, user=self.salesperson.id,
            date=date.today(), due_date=date.today() + timedelta(days=30),
        ))[0]
        await invoice.update(lines=[["create", {
            "product": self.variant.id, "description": "Widget", "quantity": 1.0,
            "unit_price": amount, "account": self.income.id, "taxes": [["set", []]],
        }]])
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertAlmostEqual(invoice.exchange_rate, 2.0, places=6)
        if post:
            await invoice.post()
            invoice = await FinancialDocument.filter(id=invoice.id).first()
        return invoice

    async def _rule(self, plan, **vals):
        rule = await get_model("CommissionRule").filter(plan=plan.id).first()
        await rule.update(**vals)

    async def test_a_percentage_is_paid_on_the_invoice_in_company_currency(self):
        plan = await self._plan("Invoice Posted", rate=10.0)
        invoice = await self._euro_invoice(500.0, post=True)

        [commission] = await self._commissions(invoice, plan)
        await commission.fetch_related("currency")
        self.assertEqual(commission.currency.id, self.usd.id, "held in the company's currency")
        self.assertAlmostEqual(commission.commission_amount, 100.0, places=2)  # 10% of 1,000 USD
        self.assertAlmostEqual(commission.base_amount, 1000.0, places=2)

    async def test_a_fixed_commission_is_the_plans_amount_not_the_same_number_in_euros(self):
        plan = await self._plan("Invoice Paid")
        await self._rule(plan, commission_type="Fixed", rate=50.0)
        invoice = await self._euro_invoice(500.0)
        self.assertAlmostEqual(await plan.calculate_commission_for_invoice(invoice), 50.0, places=2)

    async def test_a_minimum_is_compared_with_the_invoice_in_company_currency(self):
        plan = await self._plan("Invoice Paid", rate=10.0)
        await self._rule(plan, min_amount=800.0)
        # 500 EUR is 1,000 USD: over the 800 USD minimum. Read as 500, it earned nothing.
        invoice = await self._euro_invoice(500.0)
        self.assertAlmostEqual(await plan.calculate_commission_for_invoice(invoice), 100.0, places=2)

    async def test_a_maximum_caps_the_base_in_company_currency(self):
        plan = await self._plan("Invoice Paid", rate=10.0)
        await self._rule(plan, max_amount=600.0)
        invoice = await self._euro_invoice(500.0)  # 1,000 USD, capped at 600 USD
        self.assertAlmostEqual(await plan.calculate_commission_for_invoice(invoice), 60.0, places=2)

    async def test_commissions_recorded_in_the_invoice_currency_are_converted(self):
        """Fixture for the `commissions_in_company_currency` data ledger entry."""
        from fullfinity.engine.context import env_ctx
        from fullfinity.enterprise.accounting.migrations import commissions_in_company_currency

        plan = await self._plan("Invoice Posted", rate=10.0)
        foreign = await self._euro_invoice(500.0, post=True)
        home = await self._invoice(amount=1000.0)
        [on_foreign] = await self._commissions(foreign, plan)
        [on_home] = await self._commissions(home, plan)
        await get_model("Commission").flush("Commission")
        env = env_ctx.get()
        # As a database from before the change holds the foreign one: in euros, adjusted.
        await env.conn.execute(
            "UPDATE commission SET base_amount = 500, commission_amount = 50, adjustment = 5, "
            "net_amount = 55 WHERE id = $1", on_foreign.id,
        )

        await commissions_in_company_currency(env)

        row = await env.conn.fetchrow(
            "SELECT base_amount, commission_amount, adjustment, net_amount FROM commission WHERE id = $1",
            on_foreign.id,
        )
        self.assertEqual([float(v) for v in row], [1000.0, 100.0, 10.0, 110.0])
        untouched = await env.conn.fetchrow(
            "SELECT commission_amount FROM commission WHERE id = $1", on_home.id,
        )
        self.assertAlmostEqual(float(untouched[0]), on_home.commission_amount, places=2)
