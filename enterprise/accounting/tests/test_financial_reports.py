# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Financial Report Tests

Tests for:
- Report type options (Balance Sheet, P&L, Trial Balance, etc.)
- Report data generation
- Comparison mode (previous period, previous year)
- Date range handling
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from datetime import date


class TestFinancialReportCreation(TestCase):
    """Test financial report wizard creation."""

    async def test_create_balance_sheet_report(self):
        """Test creating a balance sheet report wizard."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Balance Sheet",
                "as_of_date": date.today(),
            }
        )
        self.assertIsNotNone(report)
        self.assertEqual(report.report_type, "Balance Sheet")

    async def test_create_profit_loss_report(self):
        """Test creating a P&L report wizard."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Profit & Loss",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
            }
        )
        self.assertEqual(report.report_type, "Profit & Loss")

    async def test_create_trial_balance_report(self):
        """Test creating a trial balance report."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Trial Balance",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
            }
        )
        self.assertEqual(report.report_type, "Trial Balance")

    async def test_all_report_types(self):
        """Test that all report types can be created."""
        FinancialReportData = get_model("FinancialReportData")

        report_types = [
            "Balance Sheet",
            "Profit & Loss",
            "Trial Balance",
            "General Ledger",
            "Aged Receivables",
            "Aged Payables",
            "Cash Flow",
        ]
        for rt in report_types:
            report = await FinancialReportData.new({"report_type": rt})
            self.assertEqual(report.report_type, rt)


class TestFinancialReportDataGeneration(TestCase):
    """Test report data generation."""

    async def test_balance_sheet_data(self):
        """Test generating balance sheet data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Balance Sheet",
                "as_of_date": date.today(),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_profit_loss_data(self):
        """Test generating P&L data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Profit & Loss",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_trial_balance_data(self):
        """Test generating trial balance data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Trial Balance",
                "date_from": date(2026, 1, 1),
                "date_to": date.today(),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_aged_receivables_data(self):
        """Test generating aged receivables data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Aged Receivables",
                "as_of_date": date.today(),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_aged_payables_data(self):
        """Test generating aged payables data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Aged Payables",
                "as_of_date": date.today(),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_cash_flow_data(self):
        """Test generating cash flow statement data."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Cash Flow",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)


class TestFinancialReportComparison(TestCase):
    """Test report comparison modes."""

    async def test_previous_period_comparison(self):
        """Test P&L with previous period comparison."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Profit & Loss",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
                "comparison": "Previous Period",
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_previous_year_comparison(self):
        """Test balance sheet with previous year comparison."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Balance Sheet",
                "as_of_date": date.today(),
                "comparison": "Previous Year",
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_no_comparison(self):
        """Test report without comparison."""
        FinancialReportData = get_model("FinancialReportData")

        report = await FinancialReportData.new(
            {
                "report_type": "Profit & Loss",
                "date_from": date(2026, 1, 1),
                "date_to": date(2026, 1, 31),
                "comparison": "None",
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)


class TestFinancialReportFilters(TestCase):
    """Test report filtering by account and contact."""

    async def test_general_ledger_with_account_filter(self):
        """Test general ledger filtered by specific account."""
        FinancialReportData = get_model("FinancialReportData")
        Account = get_model("Account")

        account = await Account.filter().first()
        if not account:
            self.skipTest("no account fixture")

        report = await FinancialReportData.new(
            {
                "report_type": "General Ledger",
                "date_from": date(2026, 1, 1),
                "date_to": date.today(),
                "account": account.id,
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)

    async def test_ledger_with_contact_filter(self):
        """Test ledger report filtered by contact."""
        FinancialReportData = get_model("FinancialReportData")
        Contact = get_model("Contact")

        contact = await Contact.filter(is_customer__eq=True).first()
        if not contact:
            self.skipTest("no customer contact fixture")

        report = await FinancialReportData.new(
            {
                "report_type": "Ledger",
                "date_from": date(2026, 1, 1),
                "date_to": date.today(),
                "contact": contact.id,
            }
        )
        result = await report.action_get_data()
        self.assertIsNotNone(result)
