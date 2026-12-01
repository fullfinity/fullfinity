# SPDX-License-Identifier: Apache-2.0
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
from fullfinity.engine.utils import serialize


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
            # Currencies ship inactive, so look past the active filter to find EUR.
            eur = await Currency.filter(name="EUR").include_archived().first()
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

    async def test_out_of_company_m2o_shows_restricted_marker(self):
        """A relation pointing at a record in a non-active company surfaces as typed access
        state — {id, restricted, restricted_company} — instead of a silent blank.

        The marker is NOT a string in `display_name`: as a label it was undetectable by a widget
        (which had to sniff for an emoji), unstylable, and leaked into sort/search/export. The
        payload carries no name at all, so the hidden record's name cannot leak; the client
        renders the lock from the flag."""
        Contact = get_model("Contact")

        # Built the way this state actually arises in production, rather than by writing a
        # cross-company reference directly: create both records in one company, then move
        # the parent to the other. A record's own references are checked when it is
        # written; nothing re-checks the records POINTING AT it, so re-companying a record
        # leaves every referrer pointing across companies without any write to them. That
        # is precisely why the restricted marker still has a job — and why this fixture
        # needs no way around the same-company check.
        parent_b = await Contact.create(name="Parent In B Test", company=self.company_a)
        parent_b = parent_b[0] if hasattr(parent_b, "__getitem__") else parent_b
        child_a = await Contact.create(
            name="Child In A Test", company=self.company_a, parent=parent_b
        )
        await parent_b.update(company=self.company_b)

        env = env_ctx.get()
        original_company_ids = env.active_company_ids
        try:
            # Evict the just-created records from the session identity map so hydration
            # goes to the DB (where the company filter applies), as a fresh request would.
            env.invalidate_cached("Contact", parent_b.id)
            env.invalidate_cached("Contact", child_a.id)

            # Only Company A active — the B parent is out of scope.
            env.active_company_ids = [self.company_a.id]
            loaded = await Contact.filter(id=child_a.id).prefetch_related("parent").first()
            self.assertIsNotNone(loaded)
            # Assert on the SERIALIZED payload — the actual contract the frontend receives,
            # which reads the hydrated relation, not the lazy instance getter.
            data = await serialize(loaded, ["parent"])
            self.assertIsNotNone(data.get("parent"), "parent should surface as a restricted marker, not blank")
            # Typed flag, for a widget to act on the STATE (refuse to open it, style it)...
            self.assertTrue(data["parent"]["restricted"], "out-of-company parent must be flagged restricted")
            self.assertEqual(data["parent"]["restricted_company"], "Test Company B")
            # ...AND the label, because every consumer speaks {id, display_name} — the combos,
            # but also server-rendered reports, portal pages and exports, which never pass
            # through the app's client code.
            self.assertTrue(data["parent"]["display_name"].startswith("🔒"))
            self.assertIn("Test Company B", data["parent"]["display_name"])
            # The record's REAL name and data stay on the far side of the boundary.
            self.assertEqual(data["parent"]["display_name"], data["parent"]["name"])
            self.assertNotIn("Parent In B Test", data["parent"]["display_name"])
            self.assertEqual(
                set(data["parent"]) - {"id", "display_name", "name", "restricted", "restricted_company"},
                set(),
                "a restricted record must expose nothing beyond id + label + access state",
            )

            # With BOTH companies active, the same parent serializes as a normal record.
            env.invalidate_cached("Contact", parent_b.id)
            env.invalidate_cached("Contact", child_a.id)
            env.active_company_ids = [self.company_a.id, self.company_b.id]
            loaded2 = await Contact.filter(id=child_a.id).prefetch_related("parent").first()
            data2 = await serialize(loaded2, ["parent"])
            self.assertNotIn("restricted", data2["parent"])
            self.assertEqual(data2["parent"]["display_name"], "Parent In B Test")
        finally:
            env.active_company_ids = original_company_ids
