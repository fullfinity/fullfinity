"""
Tests for multi-company isolation and company-scoped fields.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module core -k test_multicompany

Note: Product company-scoped pricing tests now live in the product module
(fullfinity/modules/product/tests/test_company_scoped.py), since Product is
owned by the product module since the catalog extraction.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.context import env_ctx


class TestCompanyIsolation(TestCase):
    """Test that records are isolated between companies via active_company_ids."""

    async def setUp(self):
        Company = get_model("Company")
        Currency = get_model("Currency")

        self.company_a = await Company.filter(identifier="test_company_a").first()
        if not self.company_a:
            usd = await Currency.filter(name="USD").first()
            self.company_a = await Company.create(
                name="Test Company A",
                identifier="test_company_a",
                currency=usd,
            )

        self.company_b = await Company.filter(identifier="test_company_b").first()
        if not self.company_b:
            eur = await Currency.filter(name="EUR").first()
            if not eur:
                eur = await Currency.create(name="EUR", symbol="€", rounding=0.01)
            self.company_b = await Company.create(
                name="Test Company B",
                identifier="test_company_b",
                currency=eur,
            )

    async def test_contact_from_company_a_not_visible_to_company_b_user(self):
        """Test that a contact created in Company A is not visible when filtering for Company B only."""
        Contact = get_model("Contact")

        # Create a contact explicitly for Company A
        contact_a = await Contact.create(
            name="Company A Only Contact Test",
            company=self.company_a,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Switch to Company B only
            env.active_company_ids = [self.company_b.id]

            # Should not find Company A's contact (company filter enforced)
            found = await Contact.filter(id=contact_a.id).first()
            self.assertIsNone(found)
        finally:
            env.active_company_ids = original_company_ids

    async def test_user_active_company_ids_scopes_queries(self):
        """Test that switching active_company_ids changes which records are visible."""
        Contact = get_model("Contact")

        contact_a = await Contact.create(
            name="Scoped Contact A Test",
            company=self.company_a,
        )
        contact_b = await Contact.create(
            name="Scoped Contact B Test",
            company=self.company_b,
        )

        env = env_ctx.get()
        original_company_ids = env.active_company_ids

        try:
            # Only Company A (company filter always enforced)
            env.active_company_ids = [self.company_a.id]
            results_a = await Contact.filter(name__icontains="Scoped Contact").all()
            result_ids_a = [r.id for r in results_a]
            self.assertIn(contact_a.id, result_ids_a)
            self.assertNotIn(contact_b.id, result_ids_a)

            # Only Company B (company filter always enforced)
            env.active_company_ids = [self.company_b.id]
            results_b = await Contact.filter(name__icontains="Scoped Contact").all()
            result_ids_b = [r.id for r in results_b]
            self.assertNotIn(contact_a.id, result_ids_b)
            self.assertIn(contact_b.id, result_ids_b)
        finally:
            env.active_company_ids = original_company_ids
