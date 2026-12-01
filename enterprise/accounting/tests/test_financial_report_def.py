# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for the FinancialReport / FinancialReportLine definition models (data model
only; the report engine that computes values is tested separately).
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError, UserError


class TestFinancialReportDef(TestCase):
    async def test_report_with_lines(self):
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        AccountGroup = get_model("AccountGroup")

        sfx = str(uuid.uuid4())[:6]
        rev_group = await AccountGroup.create(name=f"Revenue {sfx}", types=["Income"])

        report = await FinancialReport.create(
            name=f"P&L {sfx}",
            code=f"pl_{sfx}",
            report_kind="Profit & Loss",
            date_mode="Date Range",
        )
        rev = await FinancialReportLine.create(
            report=report.id,
            code="revenue",
            label="Revenue",
            engine="Group",
            group=rev_group.id,
            sign="Credit - Debit",
            sequence=10,
        )
        await FinancialReportLine.create(
            report=report.id,
            code="net",
            label="Net Profit",
            engine="Formula",
            formula="revenue",
            style="Total",
            sequence=20,
        )

        lines = await FinancialReportLine.filter(report=report.id).order_by("sequence ASC").all()
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0].engine, "Group")
        self.assertEqual(lines[1].engine, "Formula")

    async def test_formula_line_requires_formula(self):
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        sfx = str(uuid.uuid4())[:6]
        report = await FinancialReport.create(name=f"R {sfx}", code=f"r_{sfx}", report_kind="Custom")
        with self.assertRaises(ValidationError):
            await FinancialReportLine.create(
                report=report.id,
                label="Bad",
                engine="Formula",
                formula="",
            )

    async def test_system_report_cannot_be_deleted(self):
        FinancialReport = get_model("FinancialReport")
        sfx = str(uuid.uuid4())[:6]
        report = await FinancialReport.create(
            name=f"Std {sfx}", code=f"std_{sfx}", report_kind="Balance Sheet", is_system=True
        )
        with self.assertRaises(UserError):
            await report.delete()
        await report.with_ctx(allow_system_delete=True).delete()


class TestReportFormulaAndMenu(TestCase):
    async def _report_with_codes(self):
        FinancialReport = get_model("FinancialReport")
        FinancialReportLine = get_model("FinancialReportLine")
        sfx = str(uuid.uuid4())[:6]
        rep = await FinancialReport.create(name=f"VF {sfx}", code=f"vf_{sfx}", report_kind="Custom")
        await FinancialReportLine.create(report=rep.id, code="a", label="A", engine="Group", sequence=10)
        await FinancialReportLine.create(report=rep.id, code="b", label="B", engine="Group", sequence=20)
        return rep

    async def test_validate_formula(self):
        rep = await self._report_with_codes()
        self.assertTrue((await rep.validate_formula("a + b"))["ok"])
        self.assertFalse((await rep.validate_formula("a + missing"))["ok"])   # unknown code
        self.assertFalse((await rep.validate_formula("a +"))["ok"])           # syntax
        self.assertFalse((await rep.validate_formula("__import__('os')"))["ok"])  # injection

    async def test_seeded_standard_reports_exist_without_duplicate_menu(self):
        """Both shipped reports (P&L + Balance Sheet) install, are engine-backed, and are
        surfaced via the curated Reports menus — so they must NOT also auto-generate a
        menu (that was the duplicate-menu regression). Their curated menu must exist."""
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        curated = {"profit_loss": "profit_loss_report_menu", "balance_sheet": "balance_sheet_report_menu"}
        for code, menu_identifier in curated.items():
            rep = await FinancialReport.filter(code=code).first()
            self.assertIsNotNone(rep, f"standard report '{code}' should be seeded")
            self.assertTrue(rep.is_system, f"'{code}' should be a standard (is_system) report")
            self.assertFalse(rep.show_in_menu, f"'{code}' is curated-menu only, not auto-menu'd")
            dup = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
            self.assertIsNone(dup, f"standard report '{code}' must NOT have a duplicate auto-menu")
            curated_menu = await UiMenu.filter(identifier=menu_identifier).first()
            self.assertIsNotNone(curated_menu, f"curated menu '{menu_identifier}' should exist")

    async def test_report_menu_generated_and_removed(self):
        FinancialReport = get_model("FinancialReport")
        UiMenu = get_model("UiMenu")
        WindowAction = get_model("WindowAction")
        sfx = str(uuid.uuid4())[:6]
        rep = await FinancialReport.create(
            name=f"Menu Rep {sfx}", code=f"menurep_{sfx}", report_kind="Custom", show_in_menu=True
        )
        menu = await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first()
        action = await WindowAction.filter(identifier=f"financial_report_action_{rep.id}").first()
        self.assertIsNotNone(menu, "report should generate a Reports-menu entry")
        self.assertIsNotNone(action)
        self.assertEqual(action.action_ctx.get("financial_report"), rep.id)
        self.assertEqual(action.client_action, "FinancialReport")
        # Deleting the report removes its menu + action
        await rep.delete()
        self.assertIsNone(await UiMenu.filter(identifier=f"financial_report_menu_{rep.id}").first())
        self.assertIsNone(await WindowAction.filter(identifier=f"financial_report_action_{rep.id}").first())
