# SPDX-License-Identifier: Apache-2.0
"""A foreign document settled in its own currency leaves nothing open in the company's.

A euro invoice in a dinar company is booked at one rate: 1.00 EUR x 0.4105 = 0.411 BHD on
the receivable. Paid in two halves at that same rate, each half is converted and rounded on
its own: 0.50 x 0.4105 = 0.205 BHD, twice — 0.410. The euros are all paid, so the invoice
reads Paid; but 1 fils stays open on the receivable, forever, on the aged balance and the
statement of a customer who owes nothing. That fils is a realised exchange difference (two
roundings of one rate), and settling the document books it as one, so the receivable
reconciles too.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_foreign_settlement_residue
"""
import uuid
from datetime import date

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase

RATE = 0.4105


class ForeignSettlementBase(TestCase):
    HOME = "BHD"   # the company's currency (held on `bhd`); a subclass may trade in another

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")

        sfx = uuid.uuid4().hex[:6]
        cls.bhd = await Currency.filter(name=cls.HOME).include_archived().first()
        cls.eur = await Currency.filter(name="EUR").include_archived().first()
        for currency in (cls.bhd, cls.eur):
            if not currency.active:
                await currency.update(active=True)
        cls.company = await get_model("Company").create(name=f"Gulf FX {sfx}", currency=cls.bhd.id)
        cls.customer = await get_model("Contact").create(name=f"Euro Customer {sfx}", is_customer=True)
        cls.receivable = await Account.create(name="AR", code=f"FX12-{sfx}", type="Receivable", reconcile=True)
        cls.income = await Account.create(name="Sales", code=f"FX40-{sfx}", type="Income")
        cls.bank = await Account.create(name="Bank", code=f"FX11-{sfx}", type="Bank and Cash")
        cls.gain = await Account.create(name="FX Gain", code=f"FX70-{sfx}", type="Other Income")
        cls.loss = await Account.create(name="FX Loss", code=f"FX71-{sfx}", type="Expense")
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("currency_exchange_gain", cls.gain.id, cls.company.id)
        await Mapping.set_account("currency_exchange_loss", cls.loss.id, cls.company.id)
        await Mapping.set_account("accounts_receivable", cls.receivable.id, cls.company.id)

        def seq(kind):
            return Sequence.create(identifier=f"fx_{kind}_{sfx}", prefix=f"FX{kind}{sfx}-", size=4, next_number=1)

        cls.sale_journal = await Journal.create(
            name=f"Sales {sfx}", type="Sale", default_account=cls.receivable.id, company=cls.company.id,
            currency=cls.bhd.id, numbering_sequence=(await seq("I")).id,
            reversal_numbering_sequence=(await seq("R")).id,
        )
        cls.bank_journal = await Journal.create(
            name=f"Bank {sfx}", type="Bank", default_account=cls.bank.id, company=cls.company.id,
            currency=cls.bhd.id, numbering_sequence=(await seq("B")).id,
        )

    async def _invoice(self, rate=RATE):
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.eur.id, exchange_rate=rate,
            date=date.today(), due_date=date.today(),
        )
        await invoice.update(lines=[["create", {
            "description": "Service", "quantity": 1.0, "unit_price": 1.0, "account": self.income.id,
        }]])
        await invoice.post()
        return await FinancialDocument.filter(id=invoice.id).first()

    async def _pay(self, invoice, amount, rate=RATE):
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": amount, "date": date.today(),
            "journal": self.bank_journal.id, "currency": self.eur.id, "exchange_rate": rate,
            "invoice_number": invoice.number, "amount_due": invoice.total_due,
            "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()


class TestForeignSettlementResidue(ForeignSettlementBase):
    async def test_paid_in_halves_leaves_no_fils_open(self):
        with as_company(self.company.id):
            invoice = await self._invoice()
            line = await get_model("JournalEntryLine").filter(
                entry=invoice.entry_id, account=self.receivable.id
            ).first()
            self.assertEqual(line.debit, 0.411)

            await self._pay(invoice, 0.5)
            await self._pay(invoice, 0.5)

            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            line = await get_model("JournalEntryLine").filter(id=line.id).first()
            self.assertEqual(invoice.payment_status, "Paid")
            self.assertTrue(line.reconciled, f"{line.amount_residual} BHD left open on the receivable")
            self.assertEqual(line.amount_residual, 0.0)

            # The fils went to the exchange loss account, and the books still balance.
            fx = await get_model("JournalEntryLine").filter(account=self.loss.id).all()
            self.assertEqual([round(l.debit - l.credit, 6) for l in fx], [0.001])

    async def test_cancelling_the_settlement_takes_the_difference_back(self):
        with as_company(self.company.id):
            invoice = await self._invoice()
            await self._pay(invoice, 0.5)
            await self._pay(invoice, 0.5)
            last = await get_model("Payment").filter(financial_document=invoice.id).order_by("id DESC").first()
            await last.cancel()

            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            line = await get_model("JournalEntryLine").filter(
                entry=invoice.entry_id, account=self.receivable.id
            ).first()
            self.assertEqual(invoice.payment_status, "Partially Paid")
            self.assertAlmostEqual(line.amount_residual, 0.206, places=6)
            posted = await get_model("JournalEntryLine").filter(
                account=self.loss.id, entry__state="Posted"
            ).all()
            self.assertEqual(posted, [])


class TestOverClearingClosesBothSides(ForeignSettlementBase):
    """The mirror case: the parts round UP. 1.00 EUR at 0.4113 is booked as 0.411; two halves
    each clear round(0.50 × 0.4113) = 0.206 — 0.412 of a 0.411 receivable. The invoice was
    Paid, but the extra fils sat on the second payment's receivable line as a 0.001 credit to
    the customer, for good (found by the 3-month DE run: 34.52 + 34.51 of a 69.03 invoice at
    1.176934 cleared 40.63 + 40.62 of 81.24). The closing payment now clears what the
    invoice still carries, and the fils is its realised exchange gain."""

    async def test_no_stray_credit_is_left_on_the_customer(self):
        with as_company(self.company.id):
            invoice = await self._invoice(rate=0.4113)
            await self._pay(invoice, 0.5, rate=0.4113)
            await self._pay(invoice, 0.5, rate=0.4113)
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.payment_status, "Paid")
            payments = await get_model("Payment").filter(financial_document=invoice.id).all()
            receivable = await get_model("JournalEntryLine").filter(
                Q(entry__in=[invoice.entry_id] + [p.entry_id for p in payments]) & Q(account=self.receivable.id)
            ).all()
            self.assertEqual([(l.reconciled, round(l.amount_residual, 6)) for l in receivable],
                             [(True, 0.0)] * 3)
            gain = await get_model("JournalEntryLine").filter(account=self.gain.id).all()
            self.assertEqual(round(sum(l.credit - l.debit for l in gain), 6), 0.001)


class TestAppliedPaymentResidue(ForeignSettlementBase):
    """The same residue, reached by applying POSTED payments — and the second one at a new
    rate, so the settlement books a rate difference of its own as well. Cancelling it must
    take back BOTH entries: the residue entry used to be left posted, linked to nothing."""

    async def _posted_payment(self, amount, rate):
        Payment = get_model("Payment")
        payment = await Payment.create(
            type="Receive", date=date.today(), contact=self.customer.id, journal=self.bank_journal.id,
            company=self.company.id, total_amount=amount, currency=self.eur.id, exchange_rate=rate,
        )
        payment = await Payment.filter(id=payment.id).first()
        await payment.post()
        return payment

    async def _fx_posted(self):
        return await get_model("JournalEntryLine").filter(
            Q(account__in=[self.gain.id, self.loss.id]) & Q(entry__state="Posted")
        ).all()

    async def test_rate_difference_and_residue_are_both_booked_and_both_undone(self):
        with as_company(self.company.id):
            invoice = await self._invoice()
            first = await self._posted_payment(0.5, RATE)
            await first.apply_to_document(invoice)
            line = await get_model("JournalEntryLine").filter(
                entry=invoice.entry_id, account=self.receivable.id
            ).first()
            before = (await get_model("FinancialDocument").filter(id=invoice.id).first()).payment_status
            self.assertEqual(before, "Partially Paid")
            self.assertAlmostEqual(
                (await get_model("JournalEntryLine").filter(id=line.id).first()).amount_residual, 0.206, places=6
            )

            second = await self._posted_payment(0.5, 0.42)   # worth 0.210 BHD, booked as 0.205
            await second.apply_to_document(invoice)
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            fresh = await get_model("JournalEntryLine").filter(id=line.id).first()
            self.assertEqual(invoice.payment_status, "Paid")
            self.assertTrue(fresh.reconciled, f"{fresh.amount_residual} BHD left open")
            fx = await self._fx_posted()
            # One difference for the closing settlement: the 5-fils rate gain less the 1 fils
            # the halves under-cleared (it clears exactly the 0.206 the invoice still carried).
            self.assertEqual(sorted(round(l.credit - l.debit, 6) for l in fx), [0.004])

            await second.cancel()
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            fresh = await get_model("JournalEntryLine").filter(id=line.id).first()
            self.assertEqual(invoice.payment_status, "Partially Paid")
            self.assertAlmostEqual(fresh.amount_residual, 0.206, places=6)
            self.assertEqual(await self._fx_posted(), [])


class TestOverClearingOnEveryPath(ForeignSettlementBase):
    """Over-clearing (parts rounding UP past what the document booked) closes the same way on
    every settlement path — the wizard, an applied posted payment, an applied credit note:
    the closing settlement clears exactly what the document carries, the extra is its
    exchange gain, and cancelling it takes the gain back. It used to stay open on the
    payment's or the credit application's receivable line as a phantom credit."""

    OVER = 0.4113   # 1.00 EUR = 0.411 BHD; halves clear 0.206 + 0.206

    _posted_payment = TestAppliedPaymentResidue._posted_payment

    async def _receivable_open(self, entry_ids):
        lines = await get_model("JournalEntryLine").filter(
            Q(entry__in=entry_ids) & Q(account=self.receivable.id) & Q(entry__state="Posted")
        ).all()
        return [round(l.amount_residual, 6) for l in lines if round(l.amount_residual, 6)]

    async def _gain(self):
        lines = await get_model("JournalEntryLine").filter(
            Q(account=self.gain.id) & Q(entry__state="Posted")
        ).all()
        return round(sum(l.credit - l.debit for l in lines), 6)

    async def test_an_applied_posted_payment_closes_exactly(self):
        with as_company(self.company.id):
            invoice = await self._invoice(rate=self.OVER)
            first = await self._posted_payment(0.5, self.OVER)
            await first.apply_to_document(invoice)
            second = await self._posted_payment(0.5, self.OVER)
            await second.apply_to_document(invoice)
            entries = [invoice.entry_id, first.entry_id, second.entry_id]
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.payment_status, "Paid")
            self.assertEqual(await self._receivable_open(entries), [])   # no phantom credit
            self.assertEqual(await self._gain(), 0.001)

            await second.cancel()
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.payment_status, "Partially Paid")
            self.assertEqual(await self._receivable_open([invoice.entry_id]), [0.205])
            self.assertEqual(await self._gain(), 0.0)

    async def test_an_applied_credit_note_closes_exactly(self):
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.company.id):
            invoice = await self._invoice(rate=self.OVER)
            await self._pay(invoice, 0.5, rate=self.OVER)            # clears 0.206 of 0.411
            credit = await FinancialDocument.create(
                type="Credit Note", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=self.OVER,
                date=date.today(), due_date=date.today(),
            )
            await credit.update(lines=[["create", {
                "description": "Return", "quantity": 1.0, "unit_price": 0.5, "account": self.income.id,
            }]])
            await credit.post()
            credit = await FinancialDocument.filter(id=credit.id).first()      # 0.206 BHD
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            wizard = await get_model("ApplyCreditWizard").new({
                "target_document": invoice.id, "credit_document": credit.id, "amount": 0.5,
                "currency": self.eur.id, "target_number": invoice.number, "target_due": invoice.total_due,
                "credit_number": credit.number, "credit_available": credit.total_due,
            })
            await wizard.action_confirm()

            invoice = await FinancialDocument.filter(id=invoice.id).first()
            credit = await FinancialDocument.filter(id=credit.id).first()
            application = await get_model("Payment").filter(
                financial_document=invoice.id, journal=self.sale_journal.id
            ).first()
            entries = [invoice.entry_id, credit.entry_id, application.entry_id]
            self.assertEqual((invoice.payment_status, credit.payment_status), ("Paid", "Paid"))
            self.assertEqual(await self._receivable_open(entries), [])   # no phantom credit
            self.assertEqual(await self._gain(), 0.001)                  # 0.206 credit vs 0.205 owed

            await application.cancel()
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.payment_status, "Partially Paid")
            self.assertEqual(await self._gain(), 0.0)

    async def test_the_apply_payment_button_offers_the_receipts_own_amount(self):
        """Apply Payment offered what the receipt still held in the COMPANY's currency, read as
        euros: a 0.50 EUR receipt in a dinar company offered 0.206 (its 0.206 BHD residual)."""
        with as_company(self.company.id):
            invoice = await self._invoice(rate=self.OVER)
            receipt = await self._posted_payment(0.5, self.OVER)
            wizard = await get_model("ApplyCreditWizard").new({}, ctx={
                "default_target_document": invoice.id, "default_payment": receipt.id})
            self.assertEqual((wizard.amount, wizard.credit_available), (0.5, 0.5))
            await wizard.action_confirm()
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, 0.5)


class TestPayingTheDisplayedDueClosesExactly(ForeignSettlementBase):
    """The 13-month run's INV-00028: 4,645.17 EUR at 1.080752 in a dollar company (5,020.28),
    paid 2,322.59 then "the rest". The form said 2,322.59 was still due — the open SHARE of
    the total, exactly half, rounded up — so paying it overpaid the invoice by a cent, which
    stayed on the customer, and the payment's exchange difference was a cent short. What is
    due is the total less what was paid: 2,322.58."""

    HOME = "USD"

    async def test_the_rest_is_the_total_less_what_was_paid(self):
        with as_company(self.company.id):
            FinancialDocument = get_model("FinancialDocument")
            invoice = await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=1.080752,
                date=date.today(), due_date=date.today(),
            )
            await invoice.update(lines=[["create", {
                "description": "Goods", "quantity": 1.0, "unit_price": 4645.17, "account": self.income.id,
            }]])
            await invoice.post()
            await self._pay(invoice, 2322.59, rate=1.080752)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, 2322.58)
            await self._pay(invoice, invoice.total_due, rate=1.081546)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.payment_status, "Paid")
            payments = await get_model("Payment").filter(financial_document=invoice.id).all()
            receivable = await get_model("JournalEntryLine").filter(
                Q(entry__in=[invoice.entry_id] + [p.entry_id for p in payments]) & Q(account=self.receivable.id)
            ).all()
            self.assertEqual([round(l.amount_residual, 6) for l in receivable], [0.0, 0.0, 0.0])
            # 2,322.58 × 1.081546 − (5,020.28 − 2,510.14) = 2,511.98 − 2,510.14
            gain = await get_model("JournalEntryLine").filter(account=self.gain.id).all()
            self.assertEqual(round(sum(l.credit - l.debit for l in gain), 6), 1.84)


class TestDueIsReadInTheDocumentsOwnCurrency(ForeignSettlementBase):
    """At a rate below 1 a cent of the company's currency is more than half a cent of the
    document's, so the due worked out from the company-currency share can be a cent off:
    109.36 EUR at 0.925461 (101.21), with 54.68 received and applied (50.60), showed 54.69
    still due — the customer paid it, the invoice was overpaid by a cent and left Partially
    Paid with 0.01 open. What was settled is read in the document's own currency, off what
    settled it: 54.68 due, and paying it closes the invoice."""

    HOME = "USD"
    _posted_payment = TestAppliedPaymentResidue._posted_payment

    async def test_the_rest_is_what_is_really_left(self):
        with as_company(self.company.id):
            FinancialDocument = get_model("FinancialDocument")
            invoice = await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=0.925461,
                date=date.today(), due_date=date.today(),
            )
            await invoice.update(lines=[["create", {
                "description": "Goods", "quantity": 1.0, "unit_price": 109.36, "account": self.income.id,
            }]])
            await invoice.post()
            first = await self._posted_payment(54.68, 0.926614)
            await first.apply_to_document(invoice)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, 54.68)
            second = await self._posted_payment(invoice.total_due, 0.924568)
            await second.apply_to_document(invoice)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual((invoice.payment_status, invoice.total_due), ("Paid", 0.0))
            receivable = await get_model("JournalEntryLine").filter(
                Q(entry__in=[invoice.entry_id, first.entry_id, second.entry_id]) & Q(account=self.receivable.id)
            ).all()
            self.assertEqual([round(l.amount_residual, 6) for l in receivable], [0.0, 0.0, 0.0])

    async def test_a_receipt_booked_below_the_invoice_rate_counts_in_full(self):
        """The DE run's INV-00050: 1,435.91 EUR at 0.926614 (1,330.53), a receipt of 717.96
        booked at its day's lower rate (664.79) and applied — the 0.48 gap cleared by an
        exchange leg. The match settled 717.96 of the invoice, not the 717.44 its share of
        the company amount says; so 717.95 is left, and the second receipt closes it with its
        own rate difference only."""
        with as_company(self.company.id):
            FinancialDocument = get_model("FinancialDocument")
            invoice = await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=0.926614,
                date=date.today(), due_date=date.today(),
            )
            await invoice.update(lines=[["create", {
                "description": "Goods", "quantity": 1.0, "unit_price": 1435.91, "account": self.income.id,
            }]])
            await invoice.post()
            first = await self._posted_payment(717.96, 0.925949)
            await first.apply_to_document(invoice)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, 717.95)
            second = await self._posted_payment(717.95, 0.927028)
            await second.apply_to_document(invoice)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual((invoice.payment_status, invoice.total_due), ("Paid", 0.0))


class InstalmentSettlementMixin:
    """A foreign invoice payable in three instalments (three receivable lines), paid by one
    receipt and by several, through the payment wizard and by applying receipts. Each match
    records what it settled in the invoice's own currency; for every payment those must add
    up to EXACTLY what it applied — rounding each match on its own can drop or add a unit
    across the instalments — and the invoice must close exactly, with nothing left open."""

    RATE = 0.4113
    TOTAL = 1000.01   # three instalments that do not divide evenly

    _posted_payment = TestAppliedPaymentResidue._posted_payment

    async def _instalment_invoice(self):
        terms = (await get_model("PaymentTerm").create(name=f"Thirds {self.HOME}"))[0]
        Line = get_model("PaymentTermLine")
        await Line.create(payment_term=terms.id, sequence=1, percentage=33.33, days=0)
        await Line.create(payment_term=terms.id, sequence=2, percentage=33.33, days=30)
        await Line.create(payment_term=terms.id, sequence=3, days=60)
        FinancialDocument = get_model("FinancialDocument")
        invoice = await FinancialDocument.create(
            type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
            company=self.company.id, currency=self.eur.id, exchange_rate=self.RATE,
            date=date.today(), due_date=date.today(), payment_terms=terms.id,
        )
        await invoice.update(lines=[["create", {
            "description": "Goods", "quantity": 1.0, "unit_price": self.TOTAL, "account": self.income.id,
        }]])
        await invoice.post()
        invoice = await FinancialDocument.filter(id=invoice.id).first()
        control = await get_model("JournalEntryLine").filter(
            entry=invoice.entry_id, account=self.receivable.id).all()
        self.assertEqual(len(control), 3, "three instalments, three receivable lines")
        return invoice

    async def _assert_applied_exactly(self, payment, applied, invoice=None):
        """What `payment` settled ON THE INVOICE, in its currency, is exactly `applied`."""
        lines = await get_model("JournalEntryLine").filter(entry=payment.entry_id, account=self.receivable.id).all()
        ids = [l.id for l in lines]
        matches = await get_model("Reconciliation").filter(
            Q(debit_line__in=ids) | Q(credit_line__in=ids)).all()
        if invoice is not None:
            own = {l.id for l in await get_model("JournalEntryLine").filter(entry=invoice.entry_id).all()}
            matches = [m for m in matches if m.debit_line_id in own or m.credit_line_id in own]
        settled = sum(abs(m.amount_currency) for m in matches if m.amount_currency)
        self.assertEqual(round(settled, 6), applied, [m.amount_currency for m in matches])

    async def _assert_closed(self, invoice, payments):
        invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
        self.assertEqual((invoice.payment_status, invoice.total_due), ("Paid", 0.0))
        lines = await get_model("JournalEntryLine").filter(
            Q(entry__in=[invoice.entry_id] + [p.entry_id for p in payments]) & Q(account=self.receivable.id)
        ).all()
        self.assertEqual([round(l.amount_residual, 6) for l in lines if round(l.amount_residual, 6)], [])

    async def test_one_recorded_payment(self):
        with as_company(self.company.id):
            invoice = await self._instalment_invoice()
            await self._pay(invoice, self.TOTAL, rate=self.RATE * 1.01)
            payment = await get_model("Payment").filter(financial_document=invoice.id).first()
            await self._assert_applied_exactly(payment, self.TOTAL)
            await self._assert_closed(invoice, [payment])

    async def test_recorded_in_parts(self):
        with as_company(self.company.id):
            invoice = await self._instalment_invoice()
            for amount in (123.45, 456.78):
                await self._pay(invoice, amount, rate=self.RATE * 0.99)
                invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, round(self.TOTAL - 123.45 - 456.78, 2))
            await self._pay(invoice, invoice.total_due, rate=self.RATE * 1.02)
            payments = await get_model("Payment").filter(financial_document=invoice.id).order_by("id").all()
            for payment in payments:
                await self._assert_applied_exactly(payment, float(payment.total_amount))
            await self._assert_closed(invoice, payments)

    async def test_one_receipt_applied(self):
        with as_company(self.company.id):
            invoice = await self._instalment_invoice()
            receipt = await self._posted_payment(self.TOTAL, self.RATE * 0.98)
            await receipt.apply_to_document(invoice)
            await self._assert_applied_exactly(receipt, self.TOTAL)
            await self._assert_closed(invoice, [receipt])

    async def test_receipts_applied_in_parts(self):
        with as_company(self.company.id):
            invoice = await self._instalment_invoice()
            receipts = []
            for amount, rate in ((333.37, self.RATE * 0.98), (250.05, self.RATE * 1.01)):
                receipt = await self._posted_payment(amount, rate)
                await receipt.apply_to_document(invoice)
                receipts.append(receipt)
            invoice = await get_model("FinancialDocument").filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, round(self.TOTAL - 333.37 - 250.05, 2))
            last = await self._posted_payment(invoice.total_due, self.RATE * 1.03)
            await last.apply_to_document(invoice)
            receipts.append(last)
            for receipt in receipts:
                await self._assert_applied_exactly(receipt, float(receipt.total_amount))
            await self._assert_closed(invoice, receipts)


class InstalmentCreditMixin:
    async def test_a_credit_note_then_the_rest(self):
        FinancialDocument = get_model("FinancialDocument")
        with as_company(self.company.id):
            invoice = await self._instalment_invoice()
            credit = await FinancialDocument.create(
                type="Credit Note", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=self.RATE * 1.01,
                date=date.today(), due_date=date.today(),
            )
            await credit.update(lines=[["create", {
                "description": "Return", "quantity": 1.0, "unit_price": 400.01, "account": self.income.id,
            }]])
            await credit.post()
            credit = await FinancialDocument.filter(id=credit.id).first()
            wizard = await get_model("ApplyCreditWizard").new({
                "target_document": invoice.id, "credit_document": credit.id, "amount": 400.01,
                "currency": self.eur.id, "target_number": invoice.number, "target_due": invoice.total_due,
                "credit_number": credit.number, "credit_available": credit.total_due,
            })
            await wizard.action_confirm()
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, round(self.TOTAL - 400.01, 2))
            await self._pay(invoice, invoice.total_due, rate=self.RATE * 0.99)
            payments = await get_model("Payment").filter(financial_document=invoice.id).order_by("id").all()
            for payment in payments:
                await self._assert_applied_exactly(payment, float(payment.total_amount), invoice)
            await self._assert_closed(invoice, payments)


class TestInstalmentsInDinars(InstalmentCreditMixin, InstalmentSettlementMixin, ForeignSettlementBase):
    HOME = "BHD"   # three decimals; EUR at 0.4113


class TestInstalmentsInDollars(InstalmentCreditMixin, InstalmentSettlementMixin, ForeignSettlementBase):
    HOME = "USD"   # two decimals; EUR at 0.925461
    RATE = 0.925461


class TestReceiptAppliedInFull(ForeignSettlementBase):
    """The US run's INV-00055: 93.90 at 0.74547 (70.00), paid by two receipts of 46.95. The
    first, booked as 35.09 at 0.747472, read as 46.94 unapplied (35.09 / 0.747472 = 46.9449),
    so Apply Payment applied 46.94 and the customer was then asked for 46.96. What a receipt
    has left is its own amount less what its matches settled: 46.95."""

    HOME = "USD"
    _posted_payment = TestAppliedPaymentResidue._posted_payment

    async def _apply(self, invoice, receipt):
        wizard = await get_model("ApplyCreditWizard").new({}, ctx={
            "default_target_document": invoice.id, "default_payment": receipt.id})
        amount = wizard.amount
        await wizard.action_confirm()
        return amount

    async def test_each_receipt_is_applied_whole(self):
        with as_company(self.company.id):
            FinancialDocument = get_model("FinancialDocument")
            invoice = await FinancialDocument.create(
                type="Customer Invoice", contact=self.customer.id, journal=self.sale_journal.id,
                company=self.company.id, currency=self.eur.id, exchange_rate=0.74547,
                date=date.today(), due_date=date.today(),
            )
            await invoice.update(lines=[["create", {
                "description": "Goods", "quantity": 1.0, "unit_price": 93.90, "account": self.income.id,
            }]])
            await invoice.post()
            first = await self._posted_payment(46.95, 0.747472)
            self.assertEqual(await first.unallocated_amount(), 46.95)
            self.assertEqual(await self._apply(invoice, first), 46.95)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual(invoice.total_due, 46.95)
            self.assertEqual(await first.unallocated_amount(), 0.0)
            second = await self._posted_payment(46.95, 0.74902)
            self.assertEqual(await self._apply(invoice, second), 46.95)
            invoice = await FinancialDocument.filter(id=invoice.id).first()
            self.assertEqual((invoice.payment_status, invoice.total_due), ("Paid", 0.0))
            gain = await get_model("JournalEntryLine").filter(account=self.gain.id).all()
            self.assertEqual(round(sum(l.credit - l.debit for l in gain), 6), 0.26)  # 0.09 + 0.17
