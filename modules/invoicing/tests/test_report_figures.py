# SPDX-License-Identifier: Apache-2.0
"""The accounting reports agree with the ledger they summarise.

Each of these shipped wrong without raising anything:
- a credit note's taxable base was ADDED to the period's sales on the tax return;
- the general ledger and trial balance carried every earlier year's income and expense into
  this year, with no retained-earnings line for them;
- the cash flow statement counted depreciation twice (added back, and again as an
  investing inflow through accumulated depreciation);
- the aged balances dropped a customer in credit and items with no contact, so their total
  disagreed with the receivable account.

Run: ./fullfinity-server -c config.yaml test --module invoicing -k test_report_figures
"""

from datetime import date, timedelta

from fullfinity.engine.base import as_company, get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class ReportFiguresTest(InvoicingGapsTestBase):
    async def _document(self, doc_type, amount, account, on=None, tax=True, contact=None):
        FD = get_model("FinancialDocument")
        journal = self.purchase_journal if doc_type in ("Vendor Bill", "Debit Note") else self.sale_journal
        doc = (await FD.create(
            type=doc_type, contact=(contact or self.customer).id, journal=journal.id,
            company=self.company_a.id, currency=self.usd.id, date=on or date.today(),
        ))[0]
        line = {"description": "Line", "quantity": 1.0, "unit_price": amount, "account": account.id}
        if tax:
            line["taxes"] = [["link", self.tax_10.id]]
        await doc.update(lines=[["create", line]])
        await doc.post()
        return await FD.filter(id=doc.id).first()

    async def _entry(self, on, *lines):
        """A posted manual entry: lines of (account, debit, credit[, contact])."""
        Journal = get_model("Journal")
        misc = await Journal.filter(company=self.company_a.id, type="Miscellaneous").first()
        if not misc:
            seq = (await get_model("Sequence").create(
                identifier=f"rf_misc_{self.company_a.id}", prefix=f"RF-MISC-{self.company_a.id}-", size=4, next_number=1,
            ))[0]
            misc = (await Journal.create(
                name="Misc - Report Figures", type="Miscellaneous", default_account=self.bank_account.id,
                company=self.company_a.id, currency=self.usd.id, numbering_sequence=seq.id,
            ))[0]
        entry = (await get_model("JournalEntry").create(date=on, journal=misc.id, currency=self.usd.id, state="Draft"))[0]
        for account, debit, credit, *contact in lines:
            await get_model("JournalEntryLine").create(
                entry=entry.id, account=account.id, debit=debit, credit=credit, label="Manual",
                contact=contact[0].id if contact else None,
            )
        await entry.post()
        return entry

    async def _wizard(self, model, **vals):
        return await get_model(model).new({"company": self.company_a.id, **vals})

    async def test_a_credit_note_reduces_the_taxable_base(self):
        await self._document("Customer Invoice", 1000.0, self.income_account)
        await self._document("Credit Note", 400.0, self.income_account)
        wizard = await self._wizard("TaxReturnWizard", date_from=date.today(), date_to=date.today())
        data = await wizard._get_report_data()
        self.assertAlmostEqual(data["total_output_tax"], 60.0, places=2)
        self.assertAlmostEqual(data["total_output_base"], 600.0, places=2)

    async def test_income_and_expense_start_each_fiscal_year_at_zero(self):
        with as_company(self.company_a.id):
            start, _end = await get_model("Configuration").fiscal_year(date.today())
        last_year = start - timedelta(days=200)
        await self._document("Customer Invoice", 700.0, self.income_account_2, on=last_year, tax=False)
        await self._document("Customer Invoice", 300.0, self.income_account_2, on=start, tax=False)

        ledger = await (await self._wizard(
            "GeneralLedgerWizard", date_from=start, date_to=date.today(), account=self.income_account_2.id,
        ))._get_report_data()
        self.assertEqual([a["opening_balance"] for a in ledger["accounts"]], [0.0])
        self.assertAlmostEqual(ledger["accounts"][0]["closing_balance"], -300.0, places=2)

        everything = await (await self._wizard(
            "GeneralLedgerWizard", date_from=start, date_to=date.today(),
        ))._get_report_data()
        retained = [a for a in everything["accounts"] if not a["account_code"]]
        self.assertEqual(len(retained), 1)
        self.assertAlmostEqual(retained[0]["opening_balance"], -700.0, places=2)
        self.assertAlmostEqual(sum(a["opening_balance"] for a in everything["accounts"]), 0.0, places=2)

        trial = await (await self._wizard("TrialBalanceWizard", as_of_date=date.today()))._get_report_data()
        income = next(a for a in trial["accounts"] if a["account_code"] == self.income_account_2.code)
        self.assertAlmostEqual(income["credit"], 300.0, places=2)
        earlier = next(a for a in trial["accounts"] if not a["account_code"])
        self.assertAlmostEqual(earlier["credit"], 700.0, places=2)
        self.assertTrue(trial["is_balanced"])

    async def test_depreciation_is_not_counted_twice_in_cash_flow(self):
        Account = get_model("Account")
        depreciation = (await Account.create(name="Depreciation - RF", code="6800-RF", type="Depreciation"))[0]
        accumulated = (await Account.create(name="Accum. Depreciation - RF", code="1590-RF", type="Fixed Assets"))[0]
        equipment = (await Account.create(name="Equipment - RF", code="1500-RF", type="Fixed Assets"))[0]
        today = date.today()
        await self._entry(today, (equipment, 1000.0, 0.0), (self.bank_account, 0.0, 1000.0))
        await self._entry(today, (depreciation, 100.0, 0.0), (accumulated, 0.0, 100.0))

        data = await (await self._wizard("CashFlowStatementWizard", date_from=today, date_to=today))._get_report_data()
        self.assertAlmostEqual(data["total_depreciation"], 100.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], -1000.0, places=2)
        self.assertAlmostEqual(
            data["net_change_in_cash"], data["closing_cash_balance"] - data["opening_cash_balance"], places=2
        )

    async def test_a_disposal_gain_is_investing_cash_not_operating(self):
        """Equipment bought for 1000, depreciated 100, sold for 950: a gain of 50 on a book
        value of 900. The gain is not cash — it comes back out of operating activities — and
        the 950 the buyer paid is the investing inflow. Before, the gain sat in operating cash
        and investing showed the 900 book value."""
        Account = get_model("Account")
        depreciation = (await Account.create(name="Depreciation - RFD", code="6800-RFD", type="Depreciation"))[0]
        accumulated = (await Account.create(name="Accum. Depreciation - RFD", code="1590-RFD", type="Fixed Assets"))[0]
        equipment = (await Account.create(name="Equipment - RFD", code="1500-RFD", type="Fixed Assets"))[0]
        gain_loss = (await Account.create(name="Disposal Gain/Loss - RFD", code="7090-RFD", type="Other Income"))[0]
        scrap_loss = (await Account.create(name="Write-off Loss - RFD", code="6900-RFD", type="Expense"))[0]
        today = date.today()
        await self._entry(today, (equipment, 1000.0, 0.0), (self.bank_account, 0.0, 1000.0))
        await self._entry(today, (depreciation, 100.0, 0.0), (accumulated, 0.0, 100.0))
        await self._entry(
            today, (accumulated, 100.0, 0.0), (self.bank_account, 950.0, 0.0),
            (equipment, 0.0, 1000.0), (gain_loss, 0.0, 50.0),
        )

        data = await (await self._wizard("CashFlowStatementWizard", date_from=today, date_to=today))._get_report_data()
        self.assertAlmostEqual(data["net_profit"], -50.0, places=2)
        self.assertAlmostEqual(data["disposal_gain_loss"], -50.0, places=2)
        self.assertAlmostEqual(data["total_non_cash_adjustments"], 50.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        proceeds = [i for i in data["investing_items"] if i["label"] == "Proceeds from Disposal of Assets"]
        self.assertEqual([i["amount"] for i in proceeds], [950.0])
        self.assertAlmostEqual(data["cash_from_investing"], -50.0, places=2)
        self.assertAlmostEqual(
            data["net_change_in_cash"], data["closing_cash_balance"] - data["opening_cash_balance"], places=2
        )

        # Scrapping a second machine outright: a loss, no proceeds — added back, nothing invested.
        tomorrow = today + timedelta(days=1)
        await self._entry(tomorrow, (equipment, 400.0, 0.0), (self.bank_account, 0.0, 400.0))
        await self._entry(tomorrow, (scrap_loss, 400.0, 0.0), (equipment, 0.0, 400.0))
        data = await (await self._wizard(
            "CashFlowStatementWizard", date_from=tomorrow, date_to=tomorrow,
        ))._get_report_data()
        self.assertAlmostEqual(data["disposal_gain_loss"], 400.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], -400.0, places=2)
        self.assertFalse([i for i in data["investing_items"] if i["label"] == "Proceeds from Disposal of Assets"])

    async def _disposal_accounts(self, tag):
        Account = get_model("Account")
        equipment = (await Account.create(name=f"Equipment - {tag}", code=f"1500-{tag}", type="Fixed Assets"))[0]
        gain_loss = (await Account.create(name=f"Disposal Gain/Loss - {tag}", code=f"7090-{tag}", type="Other Income"))[0]
        owed = (await Account.create(
            name=f"Asset Sale Receivable - {tag}", code=f"1390-{tag}", type="Current Assets", reconcile=True,
        ))[0]
        return equipment, gain_loss, owed

    async def _settle(self, sale, receipt, account, amount):
        """Match the sale's receivable with the receipt that pays it."""
        Line = get_model("JournalEntryLine")
        debit = await Line.filter(entry__id=sale.id, account__id=account.id).first()
        credit = await Line.filter(entry__id=receipt.id, account__id=account.id).first()
        await get_model("Reconciliation").create(
            debit_line=debit.id, credit_line=credit.id, amount=amount, date=receipt.date,
        )

    async def _cash_flow(self, on):
        return await (await self._wizard("CashFlowStatementWizard", date_from=on, date_to=on))._get_report_data()

    def _proceeds(self, data):
        return [i["amount"] for i in data["investing_items"] if i["label"] == "Proceeds from Disposal of Assets"]

    def _ties(self, data):
        """Opening cash plus the three activities is the closing cash in the bank accounts."""
        self.assertAlmostEqual(
            data["opening_cash_balance"] + data["cash_from_operations"] + data["cash_from_investing"]
            + data["cash_from_financing"],
            data["closing_cash_balance"], places=2,
        )
        self.assertAlmostEqual(
            data["net_change_in_cash"], data["closing_cash_balance"] - data["opening_cash_balance"], places=2
        )

    async def _range(self, date_from, date_to):
        return await (await self._wizard(
            "CashFlowStatementWizard", date_from=date_from, date_to=date_to,
        ))._get_report_data()

    async def test_a_disposal_sold_on_credit_and_paid_in_the_same_period(self):
        """Equipment bought for 600 is sold on credit for 800 (a gain of 200) and paid the
        same day: 800 of investing proceeds, nothing in operating."""
        equipment, gain_loss, owed = await self._disposal_accounts("RFC1")
        today = date.today()
        await self._entry(today, (equipment, 600.0, 0.0), (self.bank_account, 0.0, 600.0))
        sale = await self._entry(today, (owed, 800.0, 0.0), (equipment, 0.0, 600.0), (gain_loss, 0.0, 200.0))
        receipt = await self._entry(today, (self.bank_account, 800.0, 0.0), (owed, 0.0, 800.0))
        await self._settle(sale, receipt, owed, 800.0)

        data = await self._cash_flow(today)
        self.assertAlmostEqual(data["net_profit"], 200.0, places=2)
        self.assertAlmostEqual(data["disposal_gain_loss"], -200.0, places=2)
        self.assertAlmostEqual(data["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self.assertEqual(self._proceeds(data), [800.0])
        self.assertAlmostEqual(data["cash_from_investing"], 200.0, places=2)
        self._ties(data)

    async def test_a_disposal_paid_in_the_next_period_is_investing_cash_then(self):
        """Sold on credit for 500 (book value 500) on day one, paid on day two. Day one has
        no proceeds — nothing was received — and the receivable is no operating outflow; day
        two has the 500 under investing, and the collection is no operating inflow."""
        equipment, gain_loss, owed = await self._disposal_accounts("RFC2")
        day_one = date.today() + timedelta(days=2)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 500.0, 0.0), (self.bank_account, 0.0, 500.0))
        # A loss of 50 on a book value of 500 sold for 450.
        sale = await self._entry(day_one, (owed, 450.0, 0.0), (gain_loss, 50.0, 0.0), (equipment, 0.0, 500.0))
        receipt = await self._entry(day_two, (self.bank_account, 450.0, 0.0), (owed, 0.0, 450.0))
        await self._settle(sale, receipt, owed, 450.0)

        first = await self._cash_flow(day_one)
        self.assertAlmostEqual(first["disposal_gain_loss"], 50.0, places=2)
        self.assertAlmostEqual(first["cash_from_operations"], 0.0, places=2)
        self.assertEqual(self._proceeds(first), [])
        self.assertAlmostEqual(first["cash_from_investing"], -500.0, places=2)
        self._ties(first)

        second = await self._cash_flow(day_two)
        self.assertAlmostEqual(second["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(second["cash_from_operations"], 0.0, places=2)
        self.assertEqual(self._proceeds(second), [450.0])
        self.assertAlmostEqual(second["cash_from_investing"], 450.0, places=2)
        self._ties(second)

    async def test_a_disposal_sold_for_cash(self):
        """Sold for 350 cash straight into the bank (book value 300, a gain of 50): 350 of
        proceeds, the gain backed out of operating."""
        equipment, gain_loss, _owed = await self._disposal_accounts("RFC3")
        on = date.today() + timedelta(days=5)
        await self._entry(on, (equipment, 400.0, 0.0), (self.bank_account, 0.0, 400.0))
        await self._entry(
            on, (self.bank_account, 350.0, 0.0), (gain_loss, 0.0, 50.0), (equipment, 0.0, 300.0),
        )
        data = await self._cash_flow(on)
        self.assertEqual(self._proceeds(data), [350.0])
        self.assertAlmostEqual(data["disposal_gain_loss"], -50.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], -50.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self._ties(data)

    async def test_a_sale_at_book_value_on_credit_paid_next_period(self):
        """Sold on credit for exactly its book value of 700 — no gain or loss line at all —
        and paid the next day. Still a disposal: nothing in operating either day, and the
        700 is investing cash on the day it is received."""
        equipment, _gain_loss, owed = await self._disposal_accounts("RFC4")
        day_one = date.today() + timedelta(days=8)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 700.0, 0.0), (self.bank_account, 0.0, 700.0))
        sale = await self._entry(day_one, (owed, 700.0, 0.0), (equipment, 0.0, 700.0))
        receipt = await self._entry(day_two, (self.bank_account, 700.0, 0.0), (owed, 0.0, 700.0))
        await self._settle(sale, receipt, owed, 700.0)

        first = await self._cash_flow(day_one)
        self.assertAlmostEqual(first["disposal_gain_loss"], 0.0, places=2)
        self.assertAlmostEqual(first["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(first["cash_from_operations"], 0.0, places=2)
        self.assertEqual(self._proceeds(first), [])
        self.assertAlmostEqual(first["cash_from_investing"], -700.0, places=2)
        self._ties(first)

        second = await self._cash_flow(day_two)
        self.assertAlmostEqual(second["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(second["cash_from_operations"], 0.0, places=2)
        self.assertEqual(self._proceeds(second), [700.0])
        self.assertAlmostEqual(second["cash_from_investing"], 700.0, places=2)
        self._ties(second)

    async def test_a_fully_depreciated_asset_scrapped_for_nothing(self):
        """Cost 1000, fully depreciated, scrapped for nothing: no cash, no proceeds, and no
        operating effect."""
        Account = get_model("Account")
        equipment, _gain_loss, _owed = await self._disposal_accounts("RFC5")
        accumulated = (await Account.create(name="Accum. Depreciation - RFC5", code="1590-RFC5", type="Fixed Assets"))[0]
        on = date.today() + timedelta(days=11)
        await self._entry(on, (accumulated, 1000.0, 0.0), (equipment, 0.0, 1000.0))
        data = await self._cash_flow(on)
        self.assertEqual(self._proceeds(data), [])
        self.assertAlmostEqual(data["disposal_gain_loss"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], 0.0, places=2)
        self._ties(data)

    async def test_a_transfer_between_asset_accounts_is_not_a_disposal(self):
        """Construction in progress capitalised into equipment, and a sale on credit in the
        same period that IS a disposal: only the sale is. The transfer moves nothing between
        activities, and the sale's 200 still owed is not proceeds."""
        Account = get_model("Account")
        equipment, gain_loss, owed = await self._disposal_accounts("RFC6")
        in_progress = (await Account.create(name="Construction in Progress - RFC6", code="1510-RFC6", type="Non-Current Assets"))[0]
        on = date.today() + timedelta(days=13)
        await self._entry(on, (in_progress, 900.0, 0.0), (self.bank_account, 0.0, 900.0))
        await self._entry(on, (equipment, 900.0, 0.0), (in_progress, 0.0, 900.0))
        await self._entry(on, (owed, 200.0, 0.0), (gain_loss, 0.0, 50.0), (equipment, 0.0, 150.0))
        data = await self._cash_flow(on)
        self.assertEqual(self._proceeds(data), [])
        self.assertAlmostEqual(data["disposal_gain_loss"], -50.0, places=2)
        # The 900 spent on the build is the only investing cash; the transfer and the sale's
        # released 150 do not appear as investing flows.
        self.assertAlmostEqual(data["cash_from_investing"], -900.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        # Read as a disposal, the transfer's movements would be stripped from the investing
        # lines: equipment would show nothing and construction in progress the whole 900.
        by_label = {i["label"]: i["amount"] for i in data["investing_items"]}
        self.assertAlmostEqual(by_label["Purchase/Sale of Fixed Assets"], -900.0, places=2)
        self.assertAlmostEqual(by_label["Purchase/Sale of Non-Current Assets"], 0.0, places=2)
        self._ties(data)

    async def test_an_unmatched_receipt_in_instalments_is_investing_cash_when_it_arrives(self):
        """Sold on credit for 1000 (book value 800) on day one; the buyer pays 400 on day two
        and 600 on day three, each entered from the bank against the sale's receivable and
        never matched to it. Each instalment is investing cash on its own day; neither is an
        operating collection; and a statement over all three days shows the 1000 once."""
        equipment, gain_loss, owed = await self._disposal_accounts("RFU1")
        day_one = date.today() + timedelta(days=20)
        day_two, day_three = day_one + timedelta(days=1), day_one + timedelta(days=2)
        await self._entry(day_one, (equipment, 800.0, 0.0), (self.bank_account, 0.0, 800.0))
        await self._entry(day_one, (owed, 1000.0, 0.0), (equipment, 0.0, 800.0), (gain_loss, 0.0, 200.0))
        await self._entry(day_two, (self.bank_account, 400.0, 0.0), (owed, 0.0, 400.0))
        await self._entry(day_three, (self.bank_account, 600.0, 0.0), (owed, 0.0, 600.0))

        first = await self._cash_flow(day_one)
        self.assertEqual(self._proceeds(first), [])
        self.assertAlmostEqual(first["disposal_gain_loss"], -200.0, places=2)
        self.assertAlmostEqual(first["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(first["cash_from_investing"], -800.0, places=2)
        self._ties(first)

        for day, amount in ((day_two, 400.0), (day_three, 600.0)):
            data = await self._cash_flow(day)
            self.assertEqual(self._proceeds(data), [amount])
            self.assertAlmostEqual(data["total_working_capital_changes"], 0.0, places=2)
            self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
            self.assertAlmostEqual(data["cash_from_investing"], amount, places=2)
            self._ties(data)

        whole = await self._range(day_one, day_three)
        self.assertEqual(self._proceeds(whole), [1000.0])
        self.assertAlmostEqual(whole["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(whole["cash_from_investing"], 200.0, places=2)
        self._ties(whole)

    async def test_a_matched_and_an_unmatched_instalment_are_not_counted_twice(self):
        """Owed 900. The 300 paid first is never matched; the 600 paid next is matched. The
        match settles its 600 first, so the unmatched 300 takes only what is left — 900 in
        all, never 1200."""
        equipment, _gain_loss, owed = await self._disposal_accounts("RFU2")
        day_one = date.today() + timedelta(days=24)
        day_two, day_three = day_one + timedelta(days=1), day_one + timedelta(days=2)
        await self._entry(day_one, (equipment, 900.0, 0.0), (self.bank_account, 0.0, 900.0))
        sale = await self._entry(day_one, (owed, 900.0, 0.0), (equipment, 0.0, 900.0))
        await self._entry(day_two, (self.bank_account, 300.0, 0.0), (owed, 0.0, 300.0))
        receipt = await self._entry(day_three, (self.bank_account, 600.0, 0.0), (owed, 0.0, 600.0))
        await self._settle(sale, receipt, owed, 600.0)

        self.assertEqual(self._proceeds(await self._cash_flow(day_two)), [300.0])
        self.assertEqual(self._proceeds(await self._cash_flow(day_three)), [600.0])
        whole = await self._range(day_one, day_three)
        self.assertEqual(self._proceeds(whole), [900.0])
        self.assertAlmostEqual(whole["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(whole["cash_from_investing"], 0.0, places=2)
        self._ties(whole)

    async def test_a_receipt_beyond_what_is_owed_is_not_proceeds(self):
        """Owed 500, the buyer sends 650 unmatched: 500 is investing; the other 150 is not for
        the asset and stays an operating movement on the receivable."""
        equipment, _gain_loss, owed = await self._disposal_accounts("RFU3")
        day_one = date.today() + timedelta(days=28)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 500.0, 0.0), (self.bank_account, 0.0, 500.0))
        await self._entry(day_one, (owed, 500.0, 0.0), (equipment, 0.0, 500.0))
        await self._entry(day_two, (self.bank_account, 650.0, 0.0), (owed, 0.0, 650.0))

        data = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(data), [500.0])
        self.assertAlmostEqual(data["cash_from_investing"], 500.0, places=2)
        self.assertAlmostEqual(data["total_working_capital_changes"], 150.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 150.0, places=2)
        self._ties(data)

    async def test_a_receipt_from_another_contact_does_not_pay_for_the_asset(self):
        """The asset was sold to one buyer; another customer's unmatched receipt on the same
        account is not that buyer paying — it stays operating, and the sale stays unpaid."""
        Contact = get_model("Contact")
        buyer = (await Contact.create(name="RF Asset Buyer", is_customer=True))[0]
        other = (await Contact.create(name="RF Other Customer", is_customer=True))[0]
        equipment, _gain_loss, owed = await self._disposal_accounts("RFU4")
        day_one = date.today() + timedelta(days=32)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 400.0, 0.0), (self.bank_account, 0.0, 400.0))
        await self._entry(day_one, (owed, 400.0, 0.0, buyer), (equipment, 0.0, 400.0))
        await self._entry(day_two, (self.bank_account, 250.0, 0.0), (owed, 0.0, 250.0, other))
        await self._entry(day_two, (self.bank_account, 400.0, 0.0), (owed, 0.0, 400.0, buyer))

        data = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(data), [400.0])
        self.assertAlmostEqual(data["cash_from_operations"], 250.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], 400.0, places=2)
        self._ties(data)

    async def test_a_receipt_less_bank_charges(self):
        """Owed 1000; the bank credits 990 and keeps 10 as a charge, booked in one entry. The
        990 is investing; the 10 charge is an operating expense, and nothing else moves."""
        equipment, _gain_loss, owed = await self._disposal_accounts("RFU5")
        fees = (await get_model("Account").create(name="Bank Charges - RFU5", code="6600-RFU5", type="Expense"))[0]
        day_one = date.today() + timedelta(days=36)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 1000.0, 0.0), (self.bank_account, 0.0, 1000.0))
        await self._entry(day_one, (owed, 1000.0, 0.0), (equipment, 0.0, 1000.0))
        await self._entry(day_two, (self.bank_account, 990.0, 0.0), (fees, 10.0, 0.0), (owed, 0.0, 1000.0))

        data = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(data), [990.0])
        self.assertAlmostEqual(data["net_profit"], -10.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_investing"], 990.0, places=2)
        self._ties(data)

    async def test_a_payment_through_outstanding_receipts_is_cash_when_it_clears(self):
        """Owed 700. The buyer's payment is posted to Outstanding Receipts on day two (not yet
        in the bank) and the bank clears it on day three. Day two: no cash, nothing in any
        activity. Day three: 700 of investing proceeds, nothing operating — whether or not the
        payment was matched to the sale."""
        Account = get_model("Account")
        for tag, matched in (("RFU6", True), ("RFU7", False)):
            equipment, _gain_loss, owed = await self._disposal_accounts(tag)
            in_transit = (await Account.create(
                name=f"Outstanding Receipts - {tag}", code=f"1101-{tag}", type="Current Assets", reconcile=True,
            ))[0]
            day_one = date.today() + timedelta(days=40 if matched else 44)
            day_two, day_three = day_one + timedelta(days=1), day_one + timedelta(days=2)
            await self._entry(day_one, (equipment, 700.0, 0.0), (self.bank_account, 0.0, 700.0))
            sale = await self._entry(day_one, (owed, 700.0, 0.0), (equipment, 0.0, 700.0))
            payment = await self._entry(day_two, (in_transit, 700.0, 0.0), (owed, 0.0, 700.0))
            clearing = await self._entry(day_three, (self.bank_account, 700.0, 0.0), (in_transit, 0.0, 700.0))
            if matched:
                await self._settle(sale, payment, owed, 700.0)
            # The bank clearing is always matched to the payment it clears.
            await self._settle(payment, clearing, in_transit, 700.0)

            second = await self._cash_flow(day_two)
            self.assertEqual(self._proceeds(second), [], tag)
            self.assertAlmostEqual(second["total_working_capital_changes"], 0.0, places=2, msg=tag)
            self.assertAlmostEqual(second["cash_from_operations"], 0.0, places=2, msg=tag)
            self.assertAlmostEqual(second["cash_from_investing"], 0.0, places=2, msg=tag)
            self._ties(second)

            third = await self._cash_flow(day_three)
            self.assertEqual(self._proceeds(third), [700.0], tag)
            self.assertAlmostEqual(third["total_working_capital_changes"], 0.0, places=2, msg=tag)
            self.assertAlmostEqual(third["cash_from_operations"], 0.0, places=2, msg=tag)
            self.assertAlmostEqual(third["cash_from_investing"], 700.0, places=2, msg=tag)
            self._ties(third)

    async def test_cash_booked_straight_to_a_disposal_result_account(self):
        """An asset written off without proceeds (a 500 loss), and the buyer's 300 entered
        from the bank straight to the disposal gain/loss account. The 300 is investing cash —
        that account books nothing but disposals — and neither the loss nor the 300 is
        operating."""
        equipment, gain_loss, _owed = await self._disposal_accounts("RFU8")
        day_one = date.today() + timedelta(days=48)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 500.0, 0.0), (self.bank_account, 0.0, 500.0))
        await self._entry(day_one, (gain_loss, 500.0, 0.0), (equipment, 0.0, 500.0))
        await self._entry(day_two, (self.bank_account, 300.0, 0.0), (gain_loss, 0.0, 300.0))

        first = await self._cash_flow(day_one)
        self.assertAlmostEqual(first["disposal_gain_loss"], 500.0, places=2)
        self.assertAlmostEqual(first["cash_from_operations"], 0.0, places=2)
        self._ties(first)

        second = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(second), [300.0])
        self.assertAlmostEqual(second["net_profit"], 300.0, places=2)
        self.assertAlmostEqual(second["disposal_gain_loss"], -300.0, places=2)
        self.assertAlmostEqual(second["cash_from_operations"], 0.0, places=2)
        self.assertAlmostEqual(second["cash_from_investing"], 300.0, places=2)
        self._ties(second)

        whole = await self._range(day_one, day_two)
        self.assertEqual(self._proceeds(whole), [300.0])
        self.assertAlmostEqual(whole["disposal_gain_loss"], 200.0, places=2)
        self.assertAlmostEqual(whole["cash_from_operations"], 0.0, places=2)
        self._ties(whole)

    async def test_cash_to_a_shared_income_account_stays_operating(self):
        """The same, but the result account also books ordinary sales: cash credited to it
        cannot be told apart from that income, so it stays operating — and still ties."""
        equipment, _gain_loss, _owed = await self._disposal_accounts("RFU9")
        shared = (await get_model("Account").create(name="Other Income - RFU9", code="7000-RFU9", type="Other Income"))[0]
        day_one = date.today() + timedelta(days=52)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 500.0, 0.0), (self.bank_account, 0.0, 500.0))
        await self._entry(day_one, (shared, 500.0, 0.0), (equipment, 0.0, 500.0))
        await self._document("Customer Invoice", 100.0, shared, on=day_one, tax=False)
        await self._entry(day_two, (self.bank_account, 300.0, 0.0), (shared, 0.0, 300.0))

        second = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(second), [])
        self.assertAlmostEqual(second["cash_from_operations"], 300.0, places=2)
        self._ties(second)

    async def test_non_cash_disposals_are_disclosed_beside_the_statement(self):
        """IAS 7.43: what the period's disposals were sold for but had not reached the bank by
        its end, and what disposals were set against instead of paid, are left out of the
        activities and disclosed beside them — on the report itself, too."""
        Account = get_model("Account")
        equipment, gain_loss, owed = await self._disposal_accounts("RFN1")
        in_transit = (await Account.create(
            name="Outstanding Receipts - RFN1", code="1101-RFN1", type="Current Assets", reconcile=True,
        ))[0]
        supplier_owed = (await Account.create(name="Payables - RFN1", code="2000-RFN1", type="Payable"))[0]
        day_one = date.today() + timedelta(days=56)
        day_two = day_one + timedelta(days=1)
        await self._entry(day_one, (equipment, 2000.0, 0.0), (self.bank_account, 0.0, 2000.0))
        # Sold for 1000 on credit: 400 reaches the bank, 250 is posted as a payment still in
        # transit, 350 is still owed. Another machine (book value 300) goes to a supplier
        # against what we owe them.
        await self._entry(day_one, (owed, 1000.0, 0.0), (equipment, 0.0, 900.0), (gain_loss, 0.0, 100.0))
        await self._entry(day_one, (self.bank_account, 400.0, 0.0), (owed, 0.0, 400.0))
        await self._entry(day_one, (in_transit, 250.0, 0.0), (owed, 0.0, 250.0))
        await self._entry(day_one, (supplier_owed, 300.0, 0.0), (equipment, 0.0, 300.0))

        data = await self._cash_flow(day_one)
        self.assertEqual(self._proceeds(data), [400.0])
        self.assertAlmostEqual(data["non_cash_disposal_receivable"], 600.0, places=2)
        self.assertAlmostEqual(data["non_cash_disposal_offset"], 300.0, places=2)
        # The payable's 300 is not an operating payment to the supplier.
        self.assertAlmostEqual(data["total_working_capital_changes"], 0.0, places=2)
        self.assertAlmostEqual(data["cash_from_operations"], 0.0, places=2)
        self._ties(data)

        # The next day only the earlier sale's money moves: that sale is not the next day's
        # transaction, so nothing is disclosed.
        await self._entry(day_two, (self.bank_account, 350.0, 0.0), (owed, 0.0, 350.0))
        later = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(later), [350.0])
        self.assertAlmostEqual(later["non_cash_disposal_receivable"], 0.0, places=2)
        self.assertAlmostEqual(later["non_cash_disposal_offset"], 0.0, places=2)
        self._ties(later)

        # Over both days the whole 1000 has been paid or is in transit: only the 250 not yet
        # cleared to the bank is still to be received.
        both = await self._range(day_one, day_two)
        self.assertAlmostEqual(both["non_cash_disposal_receivable"], 250.0, places=2)
        self.assertAlmostEqual(both["non_cash_disposal_offset"], 300.0, places=2)
        self._ties(both)

        # The printed statement discloses them below the activities, and only when there are
        # any. (Rendered last: a report renders for a signed-in reader.)
        from fullfinity.engine.reports import generate_pdf_bytes
        self.act_as(await self.ensure_admin_user())
        report = await get_model("ReportAction").filter(identifier="cash_flow_statement_report").first()
        html, _f, _m = await generate_pdf_bytes(report_id=report.id, report_data=data, force_html=True)
        html = html.decode()
        self.assertIn("Non-Cash Investing and Financing Transactions", html)
        self.assertIn("Assets sold in the period: proceeds not yet received", html)
        self.assertIn("Assets disposed of against amounts owed or prepaid", html)
        html, _f, _m = await generate_pdf_bytes(report_id=report.id, report_data=later, force_html=True)
        self.assertNotIn("Non-Cash Investing and Financing Transactions", html.decode())

    async def test_a_contactless_sale_on_the_trade_receivable_is_settled_only_by_a_match(self):
        """A sale booked to the trade receivable with no buyer named: a customer's unmatched
        on-account payment on that account is not taken as the asset being paid — it stays
        operating. A receipt MATCHED to the sale still counts."""
        Account = get_model("Account")
        equipment, _gain_loss, _owed = await self._disposal_accounts("RFN2")
        trade = (await Account.create(
            name="Trade Receivable - RFN2", code="1200-RFN2", type="Receivable", reconcile=True,
        ))[0]
        day_one = date.today() + timedelta(days=60)
        day_two, day_three = day_one + timedelta(days=1), day_one + timedelta(days=2)
        await self._entry(day_one, (equipment, 800.0, 0.0), (self.bank_account, 0.0, 800.0))
        sale = await self._entry(day_one, (trade, 800.0, 0.0), (equipment, 0.0, 800.0))
        await self._entry(day_two, (self.bank_account, 500.0, 0.0), (trade, 0.0, 500.0, self.customer))

        second = await self._cash_flow(day_two)
        self.assertEqual(self._proceeds(second), [])
        self.assertAlmostEqual(second["cash_from_operations"], 500.0, places=2)
        self.assertAlmostEqual(second["cash_from_investing"], 0.0, places=2)
        self._ties(second)

        receipt = await self._entry(day_three, (self.bank_account, 800.0, 0.0), (trade, 0.0, 800.0))
        await self._settle(sale, receipt, trade, 800.0)
        third = await self._cash_flow(day_three)
        self.assertEqual(self._proceeds(third), [800.0])
        self.assertAlmostEqual(third["cash_from_operations"], 0.0, places=2)
        self._ties(third)

    async def test_aged_total_equals_the_receivable_balance(self):
        Contact = get_model("Contact")
        owing = (await Contact.create(name="RF Owing Customer", is_customer=True))[0]
        in_credit = (await Contact.create(name="RF Credit Customer", is_customer=True))[0]
        await self._document("Customer Invoice", 500.0, self.income_account, contact=owing, tax=False)
        await self._document("Credit Note", 80.0, self.income_account, contact=in_credit, tax=False)

        data = await (await self._wizard(
            "AgedReceivablesWizard", as_of_date=date.today(), aging_periods="30/60/90",
        ))._get_report_data()
        by_name = {c["contact_name"]: c for c in data["contacts"]}
        self.assertAlmostEqual(by_name["RF Credit Customer"]["total"], -80.0, places=2)
        self.assertAlmostEqual(sum(by_name["RF Credit Customer"]["buckets"].values()), -80.0, places=2)

        trial = await (await self._wizard("TrialBalanceWizard", as_of_date=date.today()))._get_report_data()
        receivable = sum(a["debit"] - a["credit"] for a in trial["accounts"] if a["account_type"] == "Receivable")
        self.assertAlmostEqual(data["grand_total"], receivable, places=2)

    async def test_an_unapplied_payment_lowers_the_statement_total(self):
        Contact = get_model("Contact")
        customer = (await Contact.create(name="RF Statement Customer", is_customer=True))[0]
        await self._document("Customer Invoice", 100.0, self.income_account, contact=customer, tax=False)
        # Money received, not yet matched to the invoice.
        entry = (await get_model("JournalEntry").create(
            date=date.today(), journal=self.bank_journal.id, currency=self.usd.id, state="Draft",
        ))[0]
        Line = get_model("JournalEntryLine")
        await Line.create(entry=entry.id, account=self.bank_account.id, debit=30.0, credit=0.0, label="Receipt")
        await Line.create(
            entry=entry.id, account=self.receivable_account.id, debit=0.0, credit=30.0, label="Receipt",
            contact=customer.id,
        )
        await entry.post()

        wizard = await get_model("CustomerStatementWizard").new(
            {"contact": customer.id, "company": self.company_a.id, "statement_date": date.today()}
        )
        data = await wizard._get_statement_data()
        self.assertAlmostEqual(data["total_due"], 70.0, places=2)

    async def test_a_past_statement_shows_the_balance_on_its_date(self):
        """An invoice of 100 raised (and due) 20 days ago and paid 5 days ago. A statement as of 10
        days ago is the one the customer would have received then: the invoice open for 100
        and overdue against THAT date. The stored residual is today's (0), so the statement
        used to show nothing owed on any date."""
        Contact = get_model("Contact")
        customer = (await Contact.create(name="RF As-of Customer", is_customer=True))[0]
        today = date.today()
        invoice = await self._document(
            "Customer Invoice", 100.0, self.income_account, contact=customer, tax=False,
            on=today - timedelta(days=20),
        )
        # No payment terms: due on the invoice date.
        payment = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": invoice.total_due,
            "date": today - timedelta(days=5), "journal": self.bank_journal.id,
            "currency": self.usd.id, "invoice_number": invoice.number,
            "amount_due": invoice.total_due, "invoice_total": invoice.total_amount,
        })
        await payment.action_confirm()

        async def statement(on):
            wizard = await get_model("CustomerStatementWizard").new(
                {"contact": customer.id, "company": self.company_a.id, "statement_date": on}
            )
            return await wizard._get_full_statement_data()

        then = await statement(today - timedelta(days=10))
        self.assertAlmostEqual(then["total_due"], 100.0, places=2)
        self.assertEqual([line["amount_due"] for line in then["lines"]], [100.0])
        self.assertAlmostEqual(then["overdue_amount"], 100.0, places=2)
        self.assertAlmostEqual(then["aging_buckets"]["1-30 Days"], 100.0, places=2)

        before_invoice = await statement(today - timedelta(days=25))
        self.assertEqual(before_invoice["lines"], [])

        now = await statement(today)
        self.assertAlmostEqual(now["total_due"], 0.0, places=2)
        self.assertEqual(now["lines"], [])
