# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the report engine — computing a FinancialReport definition into the
server-driven report tree (group/accounts/formula engines, signs, drill-down,
formula cycle detection).
"""

import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FormulaError


class TestReportEngine(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")

        sfx = str(uuid.uuid4())[:6]
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Eng Co {sfx}", currency=cls.usd.id)

        cls.income = await Account.create(name="Sales", code=f"4000-{sfx}", type="Income")
        cls.cogs = await Account.create(name="COGS", code=f"5000-{sfx}", type="Cost of Revenue")
        cls.bank = await Account.create(name="Bank", code=f"1000-{sfx}", type="Bank and Cash")

        seq = await Sequence.create(identifier=f"eng_misc_{sfx}", prefix="ENG-", size=4, next_number=1)
        cls.journal = await Journal.create(
            name=f"Misc {sfx}",
            type="Miscellaneous",
            default_account=cls.bank.id,
            company=cls.company.id,
            currency=cls.usd.id,
            numbering_sequence=seq.id,
        )

        async def post(lines, on=date(2025, 6, 1)):
            entry = await JournalEntry.create(date=on, journal=cls.journal.id, state="Draft", company=cls.company.id)
            for ln in lines:
                ln["entry"] = entry.id
            await JournalEntryLine.create(lines)
            await entry.post()

        # Revenue 1000 (credit income), COGS 400 (debit cogs)
        await post(
            [
                {"account": cls.bank.id, "debit": 1000.0, "credit": 0.0, "label": "Sale"},
                {"account": cls.income.id, "debit": 0.0, "credit": 1000.0, "label": "Sale"},
            ]
        )
        await post(
            [
                {"account": cls.cogs.id, "debit": 400.0, "credit": 0.0, "label": "Cost"},
                {"account": cls.bank.id, "debit": 0.0, "credit": 400.0, "label": "Cost"},
            ]
        )

        # Type-backed groups
        AccountGroup = get_model("AccountGroup")
        cls.rev_group = await AccountGroup.create(name=f"Revenue {sfx}", types=["Income"])
        cls.cogs_group = await AccountGroup.create(name=f"Cost of Sales {sfx}", types=["Cost of Revenue"])

        # P&L report: Revenue (group, credit-positive), Cost of Sales (group),
        # Gross Profit (formula = revenue - cost_of_sales)
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        cls.report = await FinancialReport.create(
            name=f"P&L {sfx}",
            code=f"pl_{sfx}",
            report_kind="Profit & Loss",
            date_mode="Date Range",
        )
        await FinancialReportLine.create(
            report=cls.report.id,
            code="revenue",
            label="Revenue",
            engine="Group",
            group=cls.rev_group.id,
            sign="Credit - Debit",
            style="Line",
            sequence=10,
        )
        await FinancialReportLine.create(
            report=cls.report.id,
            code="cost_of_sales",
            label="Cost of Sales",
            engine="Group",
            group=cls.cogs_group.id,
            sign="Debit - Credit",
            style="Line",
            sequence=20,
        )
        await FinancialReportLine.create(
            report=cls.report.id,
            code="gross_profit",
            label="Gross Profit",
            engine="Formula",
            formula="revenue - cost_of_sales",
            style="Total",
            sequence=30,
        )

    async def test_engine_computes_pl(self):
        result = await self.report.run(
            date_from=date(2025, 1, 1), date_to=date(2025, 12, 31), company_id=self.company.id
        )
        by_label = {s["label"]: s for s in result["sections"]}
        self.assertAlmostEqual(by_label["Revenue"]["amount"], 1000.0, places=2)
        self.assertAlmostEqual(by_label["Cost of Sales"]["amount"], 400.0, places=2)
        self.assertAlmostEqual(by_label["Gross Profit"]["amount"], 600.0, places=2)
        # group section emits a drill-down account child
        self.assertEqual(by_label["Revenue"]["type"], "section")
        self.assertTrue(by_label["Revenue"]["children"])
        self.assertTrue(by_label["Revenue"]["children"][0]["drill_down"])
        # formula line is a summary node, no children
        self.assertEqual(by_label["Gross Profit"]["type"], "summary")
        # currency tail
        self.assertEqual(result["company_name"], self.company.name)

    async def test_header_excludes_nested_subtotal_from_its_total(self):
        """A header totals its DETAIL children only; a nested Subtotal/Total is an
        aggregate of its siblings, so it's rendered but NOT re-summed — otherwise the
        section double-counts (regression guard for nested-subtotal balance sheets)."""
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        sfx = str(uuid.uuid4())[:6]
        rep = await FinancialReport.create(
            name=f"Hdr {sfx}", code=f"hdr_{sfx}", report_kind="Custom", date_mode="Date Range"
        )
        header = await FinancialReportLine.create(
            report=rep.id, code="section", label="Section", engine="Header", style="Header", sequence=10
        )
        await FinancialReportLine.create(
            report=rep.id, parent=header.id, code="sec_rev", label="Rev", engine="Group",
            group=self.rev_group.id, sign="Credit - Debit", style="Line", sequence=10,
        )
        await FinancialReportLine.create(
            report=rep.id, parent=header.id, code="sec_cost", label="Cost", engine="Group",
            group=self.cogs_group.id, sign="Debit - Credit", style="Line", sequence=20,
        )
        await FinancialReportLine.create(
            report=rep.id, parent=header.id, code="sec_sub", label="Section subtotal",
            engine="Formula", formula="sec_rev + sec_cost", style="Subtotal", sequence=30,
        )
        result = await rep.run(
            date_from=date(2025, 1, 1), date_to=date(2025, 12, 31), company_id=self.company.id
        )
        section = next(s for s in result["sections"] if s["label"] == "Section")
        # detail children only: 1000 + 400 = 1400; the nested 1400 Subtotal must NOT be re-added
        self.assertAlmostEqual(section["amount"], 1400.0, places=2)
        sub = next(c for c in section["children"] if c["label"] == "Section subtotal")
        self.assertAlmostEqual(sub["amount"], 1400.0, places=2)  # still rendered

    async def test_formula_cycle_detected(self):
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        sfx = str(uuid.uuid4())[:6]
        rep = await FinancialReport.create(
            name=f"Cyc {sfx}", code=f"cyc_{sfx}", report_kind="Custom", date_mode="Date Range"
        )
        await FinancialReportLine.create(report=rep.id, code="a", label="A", engine="Formula", formula="b", sequence=10)
        await FinancialReportLine.create(report=rep.id, code="b", label="B", engine="Formula", formula="a", sequence=20)
        with self.assertRaises(FormulaError):
            await rep.run(date_from=date(2025, 1, 1), date_to=date(2025, 12, 31), company_id=self.company.id)
