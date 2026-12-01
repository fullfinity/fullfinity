# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Portuguese statutory statements install and hang together.

A report definition is data, so a broken formula or a line pointing at a group that does not
exist installs cleanly and only fails when an accountant opens it. These assert the structure
the SNC presentation requires — most importantly the identity the Balanço closes on, which is
the first thing anyone checks.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_pt_reports
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PortugueseStatutoryReportTests(TestCase):
    async def _report(self, identifier):
        return await get_model("FinancialReport").filter(identifier=identifier).first()

    async def _lines(self, report):
        return await get_model("FinancialReportLine").filter(report=report.id).order_by("sequence ASC").all()

    async def test_both_statements_install(self):
        for identifier, kind in (("pt_report_profit_loss", "Profit & Loss"),
                                 ("pt_report_balance_sheet", "Balance Sheet")):
            report = await self._report(identifier)
            self.assertIsNotNone(report, identifier)
            self.assertEqual(report.report_kind, kind)
            # `localization` is a relation to the module, so the curated Reports menu can
            # resolve the statutory variant for a Portuguese company.
            await report.fetch_related("localization")
            self.assertEqual(report.localization.identifier, "l10n_pt")

    async def test_every_formula_only_references_lines_of_its_own_report(self):
        """A formula naming a code that is not in the report computes as blank rather than
        raising — the failure mode that reaches an accountant instead of a test."""
        import re

        for identifier in ("pt_report_profit_loss", "pt_report_balance_sheet"):
            report = await self._report(identifier)
            lines = await self._lines(report)
            codes = {line.code for line in lines}
            for line in lines:
                if line.engine != "Formula":
                    continue
                for name in re.findall(r"[a-z_][a-z0-9_]*", line.formula or ""):
                    self.assertIn(name, codes, f"{line.identifier}: {name} is not a line of {identifier}")

    async def test_every_group_line_points_at_a_real_group(self):
        AccountGroup = get_model("AccountGroup")
        for identifier in ("pt_report_profit_loss", "pt_report_balance_sheet"):
            for line in await self._lines(await self._report(identifier)):
                if line.engine != "Group":
                    continue
                self.assertTrue(
                    await AccountGroup.filter(id=line.group_id).first(),
                    f"{line.identifier} points at a group that does not exist",
                )

    async def test_the_balance_sheet_closes_on_the_accounting_identity(self):
        """Total do ativo = Total do capital próprio e do passivo. Both sides have to be
        present and be subtotals, or the statement cannot be checked at a glance."""
        lines = {l.code: l for l in await self._lines(await self._report("pt_report_balance_sheet"))}
        self.assertIn("total_ativo", lines)
        self.assertIn("total_capital_passivo", lines)
        self.assertEqual(lines["total_ativo"].style, "Subtotal")
        self.assertEqual(lines["total_capital_passivo"].style, "Subtotal")

    async def test_the_income_statement_reaches_a_result(self):
        lines = {l.code: l for l in await self._lines(await self._report("pt_report_profit_loss"))}
        for code in ("vendas", "cmvmc", "margem", "operacional", "resultado"):
            self.assertIn(code, lines, code)
        self.assertEqual(lines["resultado"].style, "Subtotal")

    async def test_neither_statement_creates_its_own_menu(self):
        """Both are reached through the curated Reports menu, which resolves to the statutory
        variant for a Portuguese company. A self-generated menu produced a confusing duplicate
        when the UK pack did it."""
        for identifier in ("pt_report_profit_loss", "pt_report_balance_sheet"):
            self.assertFalse((await self._report(identifier)).show_in_menu, identifier)
