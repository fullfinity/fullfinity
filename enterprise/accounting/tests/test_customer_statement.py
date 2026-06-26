"""
Tests for CustomerStatementData transient model.

Tests:
- action_get_customers returns structured data
- action_get_statement raises UserError without contact
- action_get_statement returns data with contact

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module accounting -k "test_customer_statement"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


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
