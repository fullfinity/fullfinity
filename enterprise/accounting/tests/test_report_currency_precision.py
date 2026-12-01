# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A financial report states money to the company currency's own precision.

The report engine rounded every line and total to two decimals. A Bahraini dinar has three
(fils), so a balanced set of books could print a balance sheet whose two sides differ: cash
1.005 against a payable of 0.505 and capital of 0.500 rounds to 1.00 = 0.51 + 0.50. Found on
the simulated Bahraini company, whose Liabilities + Equity sat 0.01 off its Assets while
every journal entry balanced.

Run:
    ./fullfinity-server -c config.yaml test --module accounting -k test_report_currency_precision
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestReportCurrencyPrecision(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        sfx = uuid.uuid4().hex[:6]
        cls.bhd = await Currency.filter(name="BHD").include_archived().first()
        if not cls.bhd.active:
            await cls.bhd.update(active=True)
        cls.company = await Company.create(name=f"Gulf Precision {sfx}", currency=cls.bhd.id)

        cls.cash = await Account.create(name="Cash", code=f"BH10-{sfx}", type="Bank and Cash")
        cls.payable = await Account.create(name="Accrued", code=f"BH20-{sfx}", type="Current Liability")
        cls.capital = await Account.create(name="Capital", code=f"BH30-{sfx}", type="Equity")

        cls.journal = await Journal.create(
            name=f"Misc {sfx}", type="Miscellaneous", default_account=cls.cash.id,
            company=cls.company.id, currency=cls.bhd.id,
            numbering_sequence=(await Sequence.create(
                identifier=f"bh_prec_{sfx}", prefix=f"BH-{sfx}-", size=4, next_number=1
            )).id,
        )
        entry = await JournalEntry.create(
            date=date(2025, 6, 1), journal=cls.journal.id, state="Draft", company=cls.company.id
        )
        await JournalEntryLine.create([
            {"entry": entry.id, "account": cls.cash.id, "debit": 1.005, "credit": 0.0, "label": "In"},
            {"entry": entry.id, "account": cls.payable.id, "debit": 0.0, "credit": 0.505, "label": "In"},
            {"entry": entry.id, "account": cls.capital.id, "debit": 0.0, "credit": 0.5, "label": "In"},
        ])
        await entry.post()

    async def test_balance_sheet_keeps_fils_and_balances(self):
        self.assertAlmostEqual(self.bhd.rounding, 0.001, places=9)
        report = await get_model("FinancialReport").filter(code="balance_sheet").first()
        self.assertIsNotNone(report, "the shipped Balance Sheet report should be seeded")
        result = await report.run(as_of_date=date(2025, 12, 31), company_id=self.company.id)
        by_label = {s["label"]: s["amount"] for s in result["sections"]}

        self.assertEqual(by_label["Assets"], 1.005)
        self.assertEqual(by_label["Liabilities"], 0.505)
        self.assertEqual(by_label["Equity"], 0.5)
        self.assertEqual(round(by_label["Assets"] - by_label["Liabilities"] - by_label["Equity"], 9), 0.0)

        # The account rows carry the fils too, not just the totals.
        accounts = {}

        def walk(nodes):
            for n in nodes:
                if n.get("type") == "account":
                    accounts[n["label"]] = n["amount"]
                walk(n.get("children") or [])

        walk(result["sections"])
        self.assertEqual(accounts[f"{self.cash.code} Cash"], 1.005)
        self.assertEqual(accounts[f"{self.payable.code} Accrued"], 0.505)
