# SPDX-License-Identifier: Apache-2.0
"""Account-level defaults a customer carries onto their orders.

Covers the two settings that live on the contact — the negotiated pricelist and the rep
who owns the account — and the resolution rules around them: the related company wins over
the individual, another company's pricelist is never applied, and an explicitly-named
salesperson is never overwritten by the account's owner.
"""

import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class ContactSalesDefaultsTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        User = get_model("User")

        cls.usd = await Currency.filter(name="USD").first()
        cls.company_a = await Company.create(name="Acct Test Co A", currency=cls.usd.id)
        cls.company_b = await Company.create(name="Acct Test Co B", currency=cls.usd.id)

        # Shared (company-less) — what master data should be, and the case that makes a
        # per-company pricelist on a contact ambiguous.
        cls.shared_pricelist = await Pricelist.create(
            name="Shared List", currency=cls.usd.id, sequence=50
        )
        cls.a_pricelist = await Pricelist.create(
            name="Co A Negotiated", currency=cls.usd.id, company=cls.company_a.id, sequence=10
        )
        cls.b_pricelist = await Pricelist.create(
            name="Co B Negotiated", currency=cls.usd.id, company=cls.company_b.id, sequence=10
        )

        cls.rep = (
            await User.create(
                name="Rep Owner",
                email=f"rep_{uuid.uuid4().hex[:8]}@test.com",
                default_company=cls.company_a.id,
            )
        )[0]
        cls.other_rep = (
            await User.create(
                name="Other Rep",
                email=f"other_{uuid.uuid4().hex[:8]}@test.com",
                default_company=cls.company_a.id,
            )
        )[0]

        cls.parent_customer = await Contact.create(
            name="Parent Co", entity_type="Company", is_customer=True
        )
        cls.child_customer = await Contact.create(
            name="Child Person",
            entity_type="Person",
            is_customer=True,
            parent=cls.parent_customer.id,
        )

    async def _contact(self, **vals):
        Contact = get_model("Contact")
        return await Contact.create(
            name=f"Cust {uuid.uuid4().hex[:6]}", entity_type="Company", is_customer=True, **vals
        )

    # --- Salesperson resolution -------------------------------------------------

    async def test_salesperson_resolves_from_own_field(self):
        contact = await self._contact(salesperson=self.rep.id)
        self.assertEqual(await contact.get_customer_salesperson_id(), self.rep.id)

    async def test_salesperson_none_when_unowned(self):
        contact = await self._contact()
        self.assertIsNone(await contact.get_customer_salesperson_id())

    async def test_salesperson_prefers_the_related_company(self):
        """A person at a company is served by whoever owns the company."""
        await self.parent_customer.update(salesperson=self.rep.id)
        await self.child_customer.update(salesperson=self.other_rep.id)
        self.assertEqual(await self.child_customer.get_customer_salesperson_id(), self.rep.id)

    # --- Pricelist resolution ---------------------------------------------------

    async def test_shared_pricelist_is_usable_by_any_company(self):
        contact = await self._contact(pricelist=self.shared_pricelist.id)
        with as_company(self.company_b.id):
            resolved = await contact.get_customer_pricelist()
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, self.shared_pricelist.id)

    async def test_own_company_pricelist_resolves(self):
        contact = await self._contact(pricelist=self.a_pricelist.id)
        with as_company(self.company_a.id):
            resolved = await contact.get_customer_pricelist()
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, self.a_pricelist.id)

    async def test_another_companys_pricelist_is_skipped(self):
        """A shared contact may hold a private pricelist — selling from the other entity
        must fall back to its own default rather than price on a list it cannot read."""
        contact = await self._contact(pricelist=self.a_pricelist.id)
        with as_company(self.company_b.id):
            resolved = await contact.get_customer_pricelist()
        self.assertIsNone(resolved)

    # --- What the order inherits ------------------------------------------------

    async def test_create_fills_salesperson_from_the_account_owner(self):
        SaleOrder = get_model("SaleOrder")
        contact = await self._contact(salesperson=self.rep.id)
        order = (await SaleOrder.create(state="Quote", contact=contact.id))[0]
        self.assertEqual(order.user_id, self.rep.id)

    async def test_explicit_salesperson_is_not_overridden(self):
        """The lead's owner on conversion, or an import naming a rep, is an answer — not a
        gap to be filled."""
        SaleOrder = get_model("SaleOrder")
        contact = await self._contact(salesperson=self.rep.id)
        order = (
            await SaleOrder.create(state="Quote", contact=contact.id, user=self.other_rep.id)
        )[0]
        self.assertEqual(order.user_id, self.other_rep.id)

    async def test_unowned_account_keeps_the_current_user_default(self):
        SaleOrder = get_model("SaleOrder")
        contact = await self._contact()
        order = (await SaleOrder.create(state="Quote", contact=contact.id))[0]
        self.assertIsNotNone(order.user_id)
