# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Tests for CustomerStatementData transient model.

Tests:
- action_get_customers returns structured data
- action_get_statement raises UserError without contact
- action_get_statement returns data with contact

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module accounting -k "test_customer_statement"
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TestCustomerStatementData(TestCase):
    """Test CustomerStatementData transient model actions."""

    async def test_get_customers_returns_dict(self):
        """Test that action_get_customers returns a dict with expected keys."""
        CustomerStatementData = get_model("CustomerStatementData")

        stmt = await CustomerStatementData.new(
            {
                "statement_date": "2026-01-31",
            }
        )
        result = await stmt.action_get_customers()
        self.assertIsInstance(result, dict)
        self.assertIn("customers", result)
        self.assertIn("currency_symbol", result)
        self.assertIn("currency_position", result)
        self.assertIsInstance(result["customers"], list)

    async def test_get_customers_overdue_only_filter(self):
        """Test that overdue_only filters customers."""
        CustomerStatementData = get_model("CustomerStatementData")

        stmt = await CustomerStatementData.new(
            {
                "statement_date": "2026-01-31",
                "overdue_only": True,
            }
        )
        result = await stmt.action_get_customers()
        self.assertIsInstance(result, dict)
        # All returned customers should have overdue amounts > 0
        for customer in result["customers"]:
            self.assertGreater(customer["overdue_amount"], 0)

    async def test_get_customers_with_company(self):
        """Test that company filter scopes results."""
        CustomerStatementData = get_model("CustomerStatementData")
        Company = get_model("Company")

        company = await Company.filter().first()
        if not company:
            self.skipTest("no company fixture")

        stmt = await CustomerStatementData.new(
            {
                "statement_date": "2026-01-31",
                "company": company.id,
            }
        )
        result = await stmt.action_get_customers()
        self.assertIsInstance(result, dict)
        self.assertIn("customers", result)

    async def test_get_statement_requires_contact(self):
        """Test that action_get_statement raises UserError without contact."""
        CustomerStatementData = get_model("CustomerStatementData")

        stmt = await CustomerStatementData.new(
            {
                "statement_date": "2026-01-31",
            }
        )
        with self.assertRaises(UserError):
            await stmt.action_get_statement()

    async def test_get_statement_with_contact(self):
        """Test that action_get_statement returns data when contact provided."""
        CustomerStatementData = get_model("CustomerStatementData")
        Contact = get_model("Contact")

        contact = await Contact.create(name="Statement Test Customer")

        stmt = await CustomerStatementData.new(
            {
                "contact": contact.id,
                "statement_date": "2026-01-31",
            }
        )
        result = await stmt.action_get_statement()
        self.assertIsNotNone(result)
        self.assertIsInstance(result, dict)

    async def test_customer_entry_structure(self):
        """Test that customer entries have expected fields."""
        CustomerStatementData = get_model("CustomerStatementData")

        stmt = await CustomerStatementData.new(
            {
                "statement_date": "2026-01-31",
            }
        )
        result = await stmt.action_get_customers()

        # If there are any customers, check structure
        for customer in result["customers"]:
            self.assertIn("id", customer)
            self.assertIn("name", customer)
            self.assertIn("total_due", customer)
            self.assertIn("overdue_amount", customer)


class TestCustomerStatementAsOf(InvoicingGapsTestBase):
    """The customer list as of a past date lists who owed money THEN, from that day's
    residuals — not today's, which a payment made since has already closed."""

    async def test_a_customer_paid_since_is_listed_on_a_past_date(self):
        Contact = get_model("Contact")
        customer = (await Contact.create(name="As-of List Customer", is_customer=True))[0]
        FD = get_model("FinancialDocument")
        invoice = (await FD.create(
            type="Customer Invoice", contact=customer.id, journal=self.sale_journal.id,
            company=self.company_a.id, currency=self.usd.id, date=date.today() - timedelta(days=20),
        ))[0]
        await invoice.update(lines=[["create", {
            "description": "As-of line", "quantity": 1.0, "unit_price": 200.0,
            "account": self.income_account.id,
        }]])
        await invoice.post()
        invoice = await FD.filter(id=invoice.id).first()
        wizard = await get_model("RecordPaymentWizard").new({
            "financial_document": invoice.id, "amount": invoice.total_due,
            "date": date.today() - timedelta(days=5), "journal": self.bank_journal.id,
            "currency": self.usd.id, "invoice_number": invoice.number,
            "amount_due": invoice.total_due, "invoice_total": invoice.total_amount,
        })
        await wizard.action_confirm()

        async def owed(on):
            stmt = await get_model("CustomerStatementData").new(
                {"statement_date": on, "company": self.company_a.id}
            )
            result = await stmt.action_get_customers()
            return {c["id"]: c["total_due"] for c in result["customers"]}

        then = await owed(date.today() - timedelta(days=10))
        self.assertAlmostEqual(then.get(customer.id), 200.0, places=2)
        self.assertNotIn(customer.id, await owed(date.today()))
