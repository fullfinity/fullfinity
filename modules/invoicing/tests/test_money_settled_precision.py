# SPDX-License-Identifier: Apache-2.0
"""Whether an invoice is settled has ONE answer, in its currency, everywhere it is asked.

The document's payment status judged "nothing left" at its currency's own step, but the
ledger's open items (which the aged balance, the customer statement and the follow-ups all
read) used a fixed half-cent. So they disagreed for every currency that is not two decimals:

- a dinar invoice (three decimals) with 4 fils left read Partially Paid on the invoice and
  had vanished from the aged balance — the fils were owed and nobody would chase them;
- a yen invoice (no decimals) with 0.4 yen left read Paid on the invoice and still sat
  "open" on the aged balance.

Both now go through `money_is_zero(amount, currency)`. A dollar invoice with 0.004 left
reads settled on both — the case the half-cent always got right, kept as the control.

Run:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_money_settled_precision
"""
import uuid
from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class SettlementPrecisionBase(TestCase):
    """Three companies — dinar, dollar, yen — each with one overdue invoice left short of
    paid by less than one of the old two-decimal cents.

    `cls.cases[code]` holds {company, contact, invoice, residual}."""

    # currency code -> (invoice amount, amount paid)
    PLAN = {
        "BHD": (10.0, 9.996),     # 0.004 BHD = 4 fils left: OPEN
        "USD": (10.0, 9.996),     # 0.004 USD: under half a cent, SETTLED
        "JPY": (1000.0, 999.6),   # 0.4 JPY: under half a yen, SETTLED
    }

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Account = get_model("Account")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        FinancialDocument = get_model("FinancialDocument")

        sfx = uuid.uuid4().hex[:6]
        cls.receivable = await Account.create(name="AR", code=f"SP12-{sfx}", type="Receivable", reconcile=True)
        cls.income = await Account.create(name="Sales", code=f"SP40-{sfx}", type="Income")
        cls.bank = await Account.create(name="Bank", code=f"SP11-{sfx}", type="Bank and Cash")
        cls.overdue_since = date.today() - timedelta(days=40)

        cls.cases = {}
        for code, (amount, paid) in cls.PLAN.items():
            currency = await Currency.filter(name=code).include_archived().first()
            if not currency.active:
                await currency.update(active=True)
            company = await Company.create(name=f"Settle {code} {sfx}", currency=currency.id)
            contact = await Contact.create(name=f"Settle Customer {code} {sfx}", is_customer=True)

            def seq(kind):
                return Sequence.create(
                    identifier=f"sp_{kind}_{code}_{sfx}", prefix=f"SP{kind}{code}{sfx}-", size=4, next_number=1
                )

            sale = await Journal.create(
                name=f"Sales {code} {sfx}", type="Sale", default_account=cls.receivable.id,
                company=company.id, currency=currency.id,
                numbering_sequence=(await seq("I")).id, reversal_numbering_sequence=(await seq("R")).id,
            )
            misc = await Journal.create(
                name=f"Misc {code} {sfx}", type="Miscellaneous", default_account=cls.bank.id,
                company=company.id, currency=currency.id, numbering_sequence=(await seq("M")).id,
            )
            with as_company(company.id):
                invoice = await FinancialDocument.create(
                    type="Customer Invoice", contact=contact.id, journal=sale.id, company=company.id,
                    currency=currency.id, date=cls.overdue_since, due_date=cls.overdue_since,
                )
                await invoice.update(lines=[["create", {
                    "description": "Service", "quantity": 1.0, "unit_price": amount, "account": cls.income.id,
                }]])
                await invoice.post()
                invoice = await FinancialDocument.filter(id=invoice.id).first()

                receipt = await JournalEntry.create(
                    date=date.today() - timedelta(days=5), journal=misc.id, state="Draft", company=company.id,
                )
                receipt_lines = await JournalEntryLine.create([
                    {"entry": receipt.id, "account": cls.bank.id, "debit": paid, "credit": 0.0, "label": "Receipt"},
                    {"entry": receipt.id, "account": cls.receivable.id, "debit": 0.0, "credit": paid,
                     "label": "Receipt", "contact": contact.id},
                ])
                await receipt.post()

                invoice_line = await JournalEntryLine.filter(
                    entry=invoice.entry_id, account=cls.receivable.id
                ).first()
                await get_model("Reconciliation").create(
                    debit_line=invoice_line.id, credit_line=receipt_lines[1].id, amount=paid,
                    date=date.today() - timedelta(days=5),
                )
            cls.cases[code] = {
                "company": company, "contact": contact, "invoice_id": invoice.id,
                "invoice_line_id": invoice_line.id, "residual": round(amount - paid, 6),
            }

    async def _invoice(self, code):
        return await get_model("FinancialDocument").filter(id=self.cases[code]["invoice_id"]).first()


class TestSettlementPrecision(SettlementPrecisionBase):
    async def _open_items(self, code):
        from fullfinity.modules.invoicing.models._ledger import open_items_as_of

        case = self.cases[code]
        with as_company(case["company"].id):
            return await open_items_as_of(case["company"].id, date.today(), "Receivable", case["contact"].id)

    async def _aged_contacts(self, code):
        case = self.cases[code]
        with as_company(case["company"].id):
            wizard = await get_model("AgedReceivablesWizard").new(
                {"company": case["company"].id, "as_of_date": date.today()}
            )
            data = await wizard._get_report_data()
        return {c["contact_name"]: c["total"] for c in data["contacts"]}

    async def _assert_reads(self, code, is_open):
        case = self.cases[code]
        invoice = await self._invoice(code)
        line = await get_model("JournalEntryLine").filter(id=case["invoice_line_id"]).first()
        self.assertAlmostEqual(line.amount_residual, case["residual"], places=6)

        self.assertEqual(invoice.payment_status, "Partially Paid" if is_open else "Paid")
        self.assertEqual(line.reconciled, not is_open)
        items = await self._open_items(code)
        self.assertEqual(bool(items), is_open, items)
        aged = await self._aged_contacts(code)
        self.assertEqual(case["contact"].name in aged, is_open, aged)
        if is_open:
            self.assertAlmostEqual(aged[case["contact"].name], case["residual"], places=6)

    async def test_dinar_four_fils_left_reads_open_everywhere(self):
        await self._assert_reads("BHD", is_open=True)

    async def test_dollar_under_half_a_cent_reads_settled_everywhere(self):
        await self._assert_reads("USD", is_open=False)

    async def test_yen_under_half_a_yen_reads_settled_everywhere(self):
        await self._assert_reads("JPY", is_open=False)
