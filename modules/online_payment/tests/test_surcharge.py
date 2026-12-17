# SPDX-License-Identifier: Apache-2.0
"""Per-method fee-recovery (surcharge / discount) quote tests.

The selection surface is (gateway × method); each method is quoted independently so a
card surcharge or a bank discount shows the customer a different total per method —
company-level policy, gated by what the gateways actually offer.
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx

from fullfinity.modules.online_payment.tests.test_online_payment import OnlinePaymentTestBase


class TestPaymentSurcharge(OnlinePaymentTestBase):
    async def _sandbox_ach(self):
        """A sandbox integration (offers Card + Bank Account (ACH))."""
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="SB Surcharge Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True
        )
        await integ.update(is_sandbox=True, integration_mode="Test")
        return await Integration.filter(id=integ.id).bypass_cache().first()

    async def test_card_surcharge_applied_bank_exempt(self):
        Charge = get_model("PaymentMethodCharge")
        Integration = get_model("Integration")
        env = env_ctx.get()
        prev = env.active_company_ids
        try:
            env.active_company_ids = [self.company.id]
            integ = await self._sandbox_ach()
            await Charge.create(company=self.company.id, method_type="Card", kind="Surcharge", percent=3.0)

            quotes = await Integration.quote_payment_methods(100.0, "USD")
            by = {q["method_type"]: q for q in quotes if q["integration_id"] == integ.id}

            # Card carries the 3% surcharge; ACH is untouched.
            self.assertAlmostEqual(by["Card"]["adjustment"], 3.0, places=2)
            self.assertAlmostEqual(by["Card"]["total"], 103.0, places=2)
            self.assertEqual(by["Bank Account (ACH)"]["adjustment"], 0.0)
            self.assertAlmostEqual(by["Bank Account (ACH)"]["total"], 100.0, places=2)
        finally:
            env.active_company_ids = prev

    async def test_ach_not_offered_for_non_usd(self):
        # ACH is USD-only — a EUR invoice must not surface a Bank (ACH) choice.
        Integration = get_model("Integration")
        env = env_ctx.get()
        prev = env.active_company_ids
        try:
            env.active_company_ids = [self.company.id]
            integ = await self._sandbox_ach()  # supports ACH
            usd = await Integration.quote_payment_methods(100.0, "USD")
            eur = await Integration.quote_payment_methods(100.0, "EUR")
            usd_methods = {q["method_type"] for q in usd if q["integration_id"] == integ.id}
            eur_methods = {q["method_type"] for q in eur if q["integration_id"] == integ.id}
            self.assertIn("Bank Account (ACH)", usd_methods)
            self.assertNotIn("Bank Account (ACH)", eur_methods)
            self.assertIn("Card", eur_methods)  # card still offered
        finally:
            env.active_company_ids = prev

    async def test_bank_discount_is_negative(self):
        Charge = get_model("PaymentMethodCharge")
        Integration = get_model("Integration")
        env = env_ctx.get()
        prev = env.active_company_ids
        try:
            env.active_company_ids = [self.company.id]
            integ = await self._sandbox_ach()
            await Charge.create(
                company=self.company.id, method_type="Bank Account (ACH)", kind="Discount", percent=2.0
            )

            quotes = await Integration.quote_payment_methods(100.0, "USD")
            by = {q["method_type"]: q for q in quotes if q["integration_id"] == integ.id}

            self.assertAlmostEqual(by["Bank Account (ACH)"]["adjustment"], -2.0, places=2)
            self.assertAlmostEqual(by["Bank Account (ACH)"]["total"], 98.0, places=2)
            self.assertEqual(by["Card"]["adjustment"], 0.0)  # no card rule → no fee
        finally:
            env.active_company_ids = prev

    async def test_percent_plus_fixed_and_discount_clamped(self):
        Charge = get_model("PaymentMethodCharge")
        env = env_ctx.get()
        # percent + fixed combine
        r = await Charge.create(
            company=self.company.id, method_type="Card", kind="Surcharge", percent=2.0, fixed=1.5
        )
        adj = r.adjustment_for(100.0)
        self.assertAlmostEqual(adj["amount"], 3.5, places=2)  # 2% of 100 + 1.5

        # a discount can never exceed the amount (no negative total)
        r.kind = "Discount"
        r.percent = 200.0
        r.fixed = 0.0
        adj = r.adjustment_for(100.0)
        self.assertAlmostEqual(adj["amount"], -100.0, places=2)

    async def test_inactive_rule_no_adjustment(self):
        Charge = get_model("PaymentMethodCharge")
        r = await Charge.create(
            company=self.company.id, method_type="Card", kind="Surcharge", percent=3.0, active=False
        )
        self.assertEqual(r.adjustment_for(100.0)["amount"], 0.0)


class TestApplyMethodCharge(OnlinePaymentTestBase):
    """apply_method_charge folds the chosen method's surcharge/discount into the amount
    the gateway charges, and records it as payment_adjustment for the accounting split."""

    async def _sandbox(self):
        Integration = get_model("Integration")
        integ = await Integration.create(
            name="SB Apply Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True
        )
        await integ.update(is_sandbox=True, integration_mode="Test")
        return await Integration.filter(id=integ.id).bypass_cache().first()

    async def test_apply_folds_surcharge_and_is_idempotent(self):
        Charge = get_model("PaymentMethodCharge")
        PaymentTransaction = get_model("PaymentTransaction")
        env = env_ctx.get()
        prev = env.active_company_ids
        try:
            env.active_company_ids = [self.company.id]
            integ = await self._sandbox()
            await Charge.create(company=self.company.id, method_type="Card", kind="Surcharge", percent=3.0)

            txn = await PaymentTransaction.create(
                integration=integ.id, amount=100.0, currency=self.usd.id,
                company=self.company.id, contact=self.customer.id, state="Draft",
            )
            await txn.apply_method_charge("Card")
            txn = await PaymentTransaction.filter(id=txn.id).first()
            self.assertAlmostEqual(float(txn.amount), 103.0, places=2)
            self.assertAlmostEqual(float(txn.payment_adjustment), 3.0, places=2)
            self.assertEqual(txn.payment_method_type, "Card")

            # Re-choosing a method backs out the old adjustment (idempotent re-quote):
            # ACH has no rule → amount returns to the 100 base, adjustment cleared.
            await txn.apply_method_charge("Bank Account (ACH)")
            txn = await PaymentTransaction.filter(id=txn.id).first()
            self.assertAlmostEqual(float(txn.amount), 100.0, places=2)
            self.assertAlmostEqual(float(txn.payment_adjustment), 0.0, places=2)
        finally:
            env.active_company_ids = prev


class TestSurchargeAccounting(OnlinePaymentTestBase):
    """The accounting split: the invoice is settled at FACE; the surcharge/discount is
    booked separately so the document is never over- or under-paid."""

    async def _post_with_adjustment(self, invoice_amount, paid_amount, adjustment):
        PaymentTransaction = get_model("PaymentTransaction")
        await self.integration_enabled.update(payment_journal=self.bank_journal.id)
        invoice = await self.create_posted_invoice(amount=invoice_amount)
        txn = await PaymentTransaction.create(
            integration=self.integration_enabled.id,
            financial_document=invoice.id,
            amount=paid_amount,
            payment_adjustment=adjustment,
            currency=self.usd.id,
            company=self.company.id,
            contact=self.customer.id,
            state="Pending",
        )
        await txn.process_gateway_response(status="captured", gateway_reference=f"gw_{uuid.uuid4().hex[:6]}")
        return await PaymentTransaction.filter(id=txn.id).first(), invoice.id

    async def test_surcharge_settles_invoice_at_face(self):
        FinancialDocument = get_model("FinancialDocument")
        # customer pays 103 (100 + 3 card surcharge)
        txn, inv_id = await self._post_with_adjustment(100.0, 103.0, 3.0)

        # the Payment that settles the invoice is the FACE, not 103.
        await txn.fetch_related("payment")
        self.assertAlmostEqual(float(txn.payment.total_amount), 100.0, places=2)
        # invoice fully settled (not over-paid by the surcharge).
        invoice = await FinancialDocument.filter(id=inv_id).first()
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_discount_settles_invoice_at_face(self):
        FinancialDocument = get_model("FinancialDocument")
        # customer pays 98 (100 − 2 bank discount); invoice still fully settled.
        txn, inv_id = await self._post_with_adjustment(100.0, 98.0, -2.0)

        await txn.fetch_related("payment")
        self.assertAlmostEqual(float(txn.payment.total_amount), 100.0, places=2)
        invoice = await FinancialDocument.filter(id=inv_id).first()
        self.assertEqual(invoice.payment_status, "Paid")

    async def test_no_adjustment_unchanged(self):
        FinancialDocument = get_model("FinancialDocument")
        txn, inv_id = await self._post_with_adjustment(100.0, 100.0, 0.0)
        await txn.fetch_related("payment")
        self.assertAlmostEqual(float(txn.payment.total_amount), 100.0, places=2)
        invoice = await FinancialDocument.filter(id=inv_id).first()
        self.assertEqual(invoice.payment_status, "Paid")


    async def test_payment_and_surcharge_dated_by_the_company_day(self):
        """The Payment and its surcharge entry carry the COMPANY's day, not the server's:
        near midnight the two differ, and the server's lands in the wrong day or period.
        The moved clock is the company's only, so `date.today()` would not follow it."""
        from datetime import date

        from fullfinity.engine.base import company_today

        with self.move_clock(days=2):
            txn, _ = await self._post_with_adjustment(100.0, 103.0, 3.0)
            today = await company_today(self.company.id)
        self.assertNotEqual(today, date.today())
        await txn.fetch_related("payment")
        self.assertEqual(txn.payment.date, today)
        line = await get_model("JournalEntryLine").filter(
            label=f"Card surcharge - {txn.reference}").prefetch_related("entry").first()
        self.assertIsNotNone(line)
        self.assertEqual(line.entry.date, today)

class TestSurchargeCurrencyPrecision(OnlinePaymentTestBase):
    """A quote is stated to the payment currency's own step — fils for a dinar, whole yen.

    Every figure was rounded to two decimals: a 1.25% card fee on 10.000 BHD quoted 0.12
    (0.125 is owed), and on 1,001 JPY quoted 12.51 yen, a fraction no one can be charged."""

    _sandbox_ach = TestPaymentSurcharge._sandbox_ach

    async def _quote(self, amount, currency_name):
        Charge = get_model("PaymentMethodCharge")
        Integration = get_model("Integration")
        env = env_ctx.get()
        prev = env.active_company_ids
        try:
            env.active_company_ids = [self.company.id]
            integ = await self._sandbox_ach()
            await Charge.create(company=self.company.id, method_type="Card", kind="Surcharge", percent=1.25)
            quotes = await Integration.quote_payment_methods(amount, currency_name)
            return next(q for q in quotes if q["integration_id"] == integ.id and q["method_type"] == "Card")
        finally:
            env.active_company_ids = prev

    async def test_dinar_surcharge_keeps_its_fils(self):
        card = await self._quote(10.0, "BHD")
        self.assertEqual(card["adjustment"], 0.125)
        self.assertEqual(card["total"], 10.125)

    async def test_yen_surcharge_is_whole_yen(self):
        card = await self._quote(1001.0, "JPY")
        self.assertEqual(card["adjustment"], 13.0)  # 12.5125, half up
        self.assertEqual(card["total"], 1014.0)
