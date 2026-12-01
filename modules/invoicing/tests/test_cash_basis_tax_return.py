# SPDX-License-Identifier: Apache-2.0
"""On the cash basis, tax counts on the return when the invoice or bill is PAID.

The UK's VAT Cash Accounting Scheme, Australia's and Ireland's cash basis, New Zealand's
payments basis and Germany's Ist-Versteuerung all report tax in the period it is settled. A
company that chooses Cash Basis gets:

- nothing for an invoice nobody has paid yet;
- a part-payment's share of the tax in the period it was paid, and the rest when the rest is;
- a bill's input tax in the period the bill was paid, not the one it is dated in;
- an invoice and the credit note matched against it netting out where they were matched;
- tax on an entry with nothing to settle (a sale paid on the spot) on its own date.

The Invoice Basis, unchanged, is the control.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k cash_basis
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


Q1 = (date(2026, 1, 1), date(2026, 3, 31))
Q2 = (date(2026, 4, 1), date(2026, 6, 30))


class CashBasisTaxReturnTest(TestCase):
    async def setUp(self):
        await super().setUp()
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        self.usd = usd
        self.company = (await get_model("Company").create(name=f"Cash Co {sfx}", currency=usd.id))[0]
        self.ar = (await Account.create(name="AR", code=f"12-{sfx}", type="Receivable", reconcile=True))[0]
        self.ap = (await Account.create(name="AP", code=f"21-{sfx}", type="Payable", reconcile=True))[0]
        self.bank = (await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash"))[0]
        self.rev = (await Account.create(name="Rev", code=f"4-{sfx}", type="Income"))[0]
        self.exp = (await Account.create(name="Exp", code=f"6-{sfx}", type="Expense"))[0]
        self.vat = (await Account.create(name="VAT", code=f"23-{sfx}", type="Current Liability"))[0]
        sequence = (await get_model("Sequence").create(
            identifier=f"cash_misc_{sfx}", prefix="MISC-", size=4, next_number=1,
        ))[0]
        self.journal = (await get_model("Journal").create(
            name=f"Misc {sfx}", type="Miscellaneous", default_account=self.vat.id,
            company=self.company.id, currency=usd.id, numbering_sequence=sequence.id,
        ))[0]
        self.localization = await get_model("Module").filter(identifier="invoicing").first()
        loc = self.localization.id
        self.box_out = (await TaxReportBox.create(localization=loc, code=f"O{sfx}", name="Output", sequence=10))[0]
        self.box_in = (await TaxReportBox.create(localization=loc, code=f"I{sfx}", name="Input", sequence=20))[0]
        self.box_sales = (await TaxReportBox.create(localization=loc, code=f"S{sfx}", name="Sales", sequence=30))[0]
        self.box_purchases = (await TaxReportBox.create(localization=loc, code=f"P{sfx}", name="Purchases", sequence=40))[0]
        Tax = get_model("Tax")
        self.sale_tax = (await Tax.create(
            name=f"S {sfx}", rate=10.0, computation_method="Exclusive", applies_on="Sale",
            tax_box=self.box_out.id, base_box=self.box_sales.id,
        ))[0]
        self.purchase_tax = (await Tax.create(
            name=f"P {sfx}", rate=10.0, computation_method="Exclusive", applies_on="Purchase",
            tax_box=self.box_in.id, base_box=self.box_purchases.id,
        ))[0]

    async def _basis(self, basis, effective_from=date(2025, 1, 1)):
        await get_model("TaxBasisChange").create(
            company=self.company.id, basis=basis, effective_from=effective_from,
        )

    async def _entry(self, on, lines):
        JournalEntryLine = get_model("JournalEntryLine")
        entry = (await get_model("JournalEntry").create(
            date=on, journal=self.journal.id, currency=self.usd.id, state="Draft",
        ))[0]
        created = {}
        for key, vals in lines.items():
            created[key] = (await JournalEntryLine.create(entry=entry.id, label=key, **vals))[0]
        await entry.post()
        return created

    async def _invoice(self, on, base, credit_note=False):
        """Dr AR / Cr revenue / Cr VAT — the other way round for a credit note."""
        tax = round(base * 0.1, 2)
        sign = -1 if credit_note else 1
        def side(amount):
            return {"debit": amount, "credit": 0.0} if amount > 0 else {"debit": 0.0, "credit": -amount}
        return await self._entry(on, {
            "ar": {"account": self.ar.id, **side(sign * (base + tax))},
            "rev": {"account": self.rev.id, **side(-sign * base)},
            "vat": {"account": self.vat.id, **side(-sign * tax), "tax": self.sale_tax.id, "tax_base": sign * base},
        })

    async def _bill(self, on, base):
        tax = round(base * 0.1, 2)
        return await self._entry(on, {
            "exp": {"account": self.exp.id, "debit": base, "credit": 0.0},
            "vat": {"account": self.vat.id, "debit": tax, "credit": 0.0, "tax": self.purchase_tax.id, "tax_base": base},
            "ap": {"account": self.ap.id, "debit": 0.0, "credit": base + tax},
        })

    async def _settle(self, debit_line, credit_line, amount, on):
        await get_model("Reconciliation").create(
            debit_line=debit_line.id, credit_line=credit_line.id, amount=amount,
            currency=self.usd.id, date=on,
        )

    async def _receive(self, invoice, amount, on):
        payment = await self._entry(on, {
            "bank": {"account": self.bank.id, "debit": amount, "credit": 0.0},
            "ar": {"account": self.ar.id, "debit": 0.0, "credit": amount},
        })
        await self._settle(invoice["ar"], payment["ar"], amount, on)

    async def _pay(self, bill, amount, on):
        payment = await self._entry(on, {
            "ap": {"account": self.ap.id, "debit": amount, "credit": 0.0},
            "bank": {"account": self.bank.id, "debit": 0.0, "credit": amount},
        })
        await self._settle(payment["ap"], bill["ap"], amount, on)

    async def _boxes(self, period):
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": period[0], "date_to": period[1], "company": self.company.id,
        })
        report = await wizard.compute_box_report(self.localization.id)
        return {
            name: next(b["value"] for b in report if b["code"] == box.code)
            for name, box in (("out", self.box_out), ("in", self.box_in),
                              ("sales", self.box_sales), ("purchases", self.box_purchases))
        }

    async def test_tax_counts_when_it_is_paid(self):
        await self._basis("Cash Basis")
        unpaid = await self._invoice(date(2026, 2, 1), 500.0)                # never paid
        invoice = await self._invoice(date(2026, 2, 10), 1000.0)             # 1,100 due
        await self._receive(invoice, 440.0, date(2026, 3, 15))               # 40% in Q1
        await self._receive(invoice, 660.0, date(2026, 4, 20))               # 60% in Q2
        bill = await self._bill(date(2026, 3, 5), 200.0)                      # dated Q1
        await self._pay(bill, 220.0, date(2026, 5, 2))                        # paid Q2

        self.assertEqual(await self._boxes(Q1), {"out": 40.0, "in": 0.0, "sales": 400.0, "purchases": 0.0})
        self.assertEqual(await self._boxes(Q2), {"out": 60.0, "in": 20.0, "sales": 600.0, "purchases": 200.0})
        self.assertTrue(unpaid)

    async def test_the_invoice_basis_counts_it_when_dated(self):
        await self._basis("Invoice Basis")
        invoice = await self._invoice(date(2026, 2, 10), 1000.0)
        await self._receive(invoice, 1100.0, date(2026, 4, 20))
        bill = await self._bill(date(2026, 3, 5), 200.0)
        await self._pay(bill, 220.0, date(2026, 5, 2))

        self.assertEqual(await self._boxes(Q1), {"out": 100.0, "in": 20.0, "sales": 1000.0, "purchases": 200.0})
        self.assertEqual(await self._boxes(Q2), {"out": 0.0, "in": 0.0, "sales": 0.0, "purchases": 0.0})

    async def test_a_credit_note_matched_to_its_invoice_nets_out_there(self):
        await self._basis("Cash Basis")
        invoice = await self._invoice(date(2026, 2, 10), 1000.0)
        note = await self._invoice(date(2026, 3, 1), 300.0, credit_note=True)   # 330 credited
        await self._settle(invoice["ar"], note["ar"], 330.0, date(2026, 3, 1))
        await self._receive(invoice, 770.0, date(2026, 4, 5))

        # Q1: 30% of the invoice was settled by the note, and the whole note by the invoice.
        self.assertEqual(await self._boxes(Q1), {"out": 0.0, "in": 0.0, "sales": 0.0, "purchases": 0.0})
        # Q2: the remaining 70% of the invoice, paid in cash.
        self.assertEqual(await self._boxes(Q2), {"out": 70.0, "in": 0.0, "sales": 700.0, "purchases": 0.0})

    async def test_moving_to_the_cash_basis_never_counts_tax_twice(self):
        """An invoice dated on the invoice basis was reported when dated: paid after the move
        to the cash basis, it reports nothing more, and the return already filed is unchanged."""
        before_q1 = await self._boxes(Q1)
        invoice = await self._invoice(date(2026, 2, 10), 1000.0)            # invoice basis
        await self._basis("Cash Basis", effective_from=Q2[0])
        await self._receive(invoice, 1100.0, date(2026, 5, 1))
        later = await self._invoice(date(2026, 4, 10), 500.0)               # cash basis
        await self._receive(later, 275.0, date(2026, 6, 1))                 # half paid

        self.assertEqual(before_q1["out"], 0.0)
        self.assertEqual(await self._boxes(Q1), {"out": 100.0, "in": 0.0, "sales": 1000.0, "purchases": 0.0})
        self.assertEqual(await self._boxes(Q2), {"out": 25.0, "in": 0.0, "sales": 250.0, "purchases": 0.0})

    async def test_moving_back_makes_what_is_unpaid_due_that_day(self):
        """A cash-basis invoice part-paid when the company returns to the invoice basis: the
        unpaid rest falls due on the day it returns, and paying it later adds nothing."""
        await self._basis("Cash Basis", effective_from=date(2026, 1, 1))
        await self._basis("Invoice Basis", effective_from=Q2[0])
        invoice = await self._invoice(date(2026, 2, 10), 1000.0)
        await self._receive(invoice, 440.0, date(2026, 3, 15))              # 40% on the cash basis
        await self._receive(invoice, 660.0, date(2026, 5, 20))              # after the move back
        fresh = await self._invoice(date(2026, 4, 15), 200.0)               # invoice basis again

        self.assertEqual(await self._boxes(Q1), {"out": 40.0, "in": 0.0, "sales": 400.0, "purchases": 0.0})
        # 60% falls due on 1 April, plus the April invoice in full.
        self.assertEqual(await self._boxes(Q2), {"out": 80.0, "in": 0.0, "sales": 800.0, "purchases": 0.0})
        self.assertTrue(fresh)

    async def test_a_sale_paid_on_the_spot_counts_on_its_date(self):
        await self._basis("Cash Basis")
        await self._entry(date(2026, 2, 3), {
            "bank": {"account": self.bank.id, "debit": 110.0, "credit": 0.0},
            "rev": {"account": self.rev.id, "debit": 0.0, "credit": 100.0},
            "vat": {"account": self.vat.id, "debit": 0.0, "credit": 10.0, "tax": self.sale_tax.id, "tax_base": 100.0},
        })
        self.assertEqual(await self._boxes(Q1), {"out": 10.0, "in": 0.0, "sales": 100.0, "purchases": 0.0})


class BooksFilledReturnBoxTest(CashBasisTaxReturnTest):
    """A box can report the books instead of tax: Singapore's GST F5 puts the net realised
    exchange difference — without its sign — in Box 3 and the period's revenue in Box 13. A box
    the form asks as a question is answered Yes when it holds an amount."""

    async def _map_role(self, role_identifier, account):
        role = await get_model("AccountRole").filter(identifier=role_identifier).first()
        Mapping = get_model("AccountRoleMapping")
        existing = await Mapping.filter(company=self.company.id, role=role.id).first()
        if existing:
            await existing.update(account=account.id)
        else:
            await Mapping.create(company=self.company.id, role=role.id, account=account.id)

    async def test_boxes_from_account_balances_and_questions(self):
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        sfx = uuid.uuid4().hex[:6]
        gain = (await Account.create(name="FX gain", code=f"71-{sfx}", type="Other Income"))[0]
        loss = (await Account.create(name="FX loss", code=f"72-{sfx}", type="Finance Cost"))[0]
        await self._map_role("currency_exchange_gain", gain)
        await self._map_role("currency_exchange_loss", loss)
        loc = self.localization.id
        exchange = (await TaxReportBox.create(
            localization=loc, code=f"X{sfx}", name="Exchange", sequence=50,
            balance_account_roles="currency_exchange_gain, currency_exchange_loss", balance_absolute=True,
        ))[0]
        revenue = (await TaxReportBox.create(
            localization=loc, code=f"R{sfx}", name="Revenue", sequence=60,
            balance_account_types="Income, Other Income",
        ))[0]
        asked = (await TaxReportBox.create(
            localization=loc, code=f"Q{sfx}", name="Did you buy anything?", sequence=70, yes_no=True,
            formula=f"B{self.box_purchases.code}",
        ))[0]

        await self._invoice(date(2026, 2, 10), 1000.0)                     # revenue 1,000
        await self._entry(date(2026, 2, 20), {                              # gain 100
            "bank": {"account": self.bank.id, "debit": 100.0, "credit": 0.0},
            "gain": {"account": gain.id, "debit": 0.0, "credit": 100.0},
        })
        await self._entry(date(2026, 3, 20), {                              # loss 350
            "loss": {"account": loss.id, "debit": 350.0, "credit": 0.0},
            "bank": {"account": self.bank.id, "debit": 0.0, "credit": 350.0},
        })

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": Q1[0], "date_to": Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b for b in await wizard.compute_box_report(loc)}
        self.assertEqual(report[exchange.code]["value"], 250.0)            # |100 − 350|
        self.assertEqual(report[revenue.code]["value"], 1100.0)            # sales 1,000 + FX gain 100
        self.assertEqual((report[asked.code]["value"], report[asked.code]["answer"]), (0.0, "No"))

        await self._bill(date(2026, 3, 5), 200.0)
        report = {b["code"]: b for b in await wizard.compute_box_report(loc)}
        self.assertEqual(report[asked.code]["answer"], "Yes")

    async def test_a_revaluation_is_not_a_realised_exchange_difference(self):
        """Singapore's Box 3 takes the net REALISED exchange difference: a period-end currency
        revaluation (and its reversal) restates balances, moves no money, and stays out."""
        Account = get_model("Account")
        TaxReportBox = get_model("TaxReportBox")
        sfx = uuid.uuid4().hex[:6]
        gain = (await Account.create(name="FX gain", code=f"73-{sfx}", type="Other Income"))[0]
        await self._map_role("currency_exchange_gain", gain)
        exchange = (await TaxReportBox.create(
            localization=self.localization.id, code=f"X{sfx}", name="Exchange", sequence=50,
            balance_account_roles="currency_exchange_gain", balance_absolute=True,
        ))[0]
        await self._entry(date(2026, 2, 20), {                              # realised gain 100
            "bank": {"account": self.bank.id, "debit": 100.0, "credit": 0.0},
            "gain": {"account": gain.id, "debit": 0.0, "credit": 100.0},
        })
        JournalEntryLine = get_model("JournalEntryLine")
        revaluation = (await get_model("JournalEntry").create(
            date=date(2026, 3, 31), journal=self.journal.id, currency=self.usd.id, state="Draft",
            unrealized_revaluation=True,
        ))[0]
        await JournalEntryLine.create(entry=revaluation.id, label="reval", account=self.ar.id, debit=400.0, credit=0.0)
        await JournalEntryLine.create(entry=revaluation.id, label="reval", account=gain.id, debit=0.0, credit=400.0)
        await revaluation.post()

        wizard = await get_model("TaxReturnWizard").new({
            "date_from": Q1[0], "date_to": Q1[1], "company": self.company.id,
        })
        report = {b["code"]: b["value"] for b in await wizard.compute_box_report(self.localization.id)}
        self.assertEqual(report[exchange.code], 100.0)

    # The cash-basis cases are inherited; they need not run twice.
    test_tax_counts_when_it_is_paid = None
    test_the_invoice_basis_counts_it_when_dated = None
    test_a_credit_note_matched_to_its_invoice_nets_out_there = None
    test_a_sale_paid_on_the_spot_counts_on_its_date = None
    test_moving_to_the_cash_basis_never_counts_tax_twice = None
    test_moving_back_makes_what_is_unpaid_due_that_day = None


class ReturnBoxSourceNamesTest(TestCase):
    """A box reporting accounts by type or role must name real ones: a misspelling would
    match nothing and put a silent 0 on a statutory return."""

    async def _refused(self, attempt, bad_name):
        from fullfinity.engine.base import ValidationError
        try:
            await attempt
        except ValidationError as error:
            self.assertIn(bad_name, str(error))
            return
        self.fail(f"{bad_name} was accepted")

    async def test_an_unknown_account_type_or_role_is_refused(self):
        TaxReportBox = get_model("TaxReportBox")
        loc = (await get_model("Module").filter(identifier="invoicing").first()).id
        await self._refused(TaxReportBox.create(
            localization=loc, code="T1", name="Revenue", balance_account_types="Income, Incme"), "Incme")
        await self._refused(TaxReportBox.create(
            localization=loc, code="T2", name="FX", balance_account_roles="currency_exchange_gian"),
            "currency_exchange_gian")
        box = (await TaxReportBox.create(
            localization=loc, code="T3", name="Revenue", balance_account_types="Income, Other Income",
            balance_account_roles="currency_exchange_gain",
        ))[0]
        await self._refused(box.update(balance_account_types="Expenses"), "Expenses")
