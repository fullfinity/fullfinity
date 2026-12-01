# SPDX-License-Identifier: Apache-2.0
"""The records a posted booking names outlive it.

Bookkeeping records are retained for years, unchanged. Deleting a tax, a contact or a company
the books name would blank or drop that link on posted bookings (or, for a company, delete the
books outright) — so it is refused: a contact or company is archived instead, and a tax
(which has no archive) is taken off what applies it.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_books_retention
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import UserError
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TestBooksRetention(InvoicingGapsTestBase):
    async def test_a_tax_on_a_posted_invoice_cannot_be_deleted(self):
        await self._create_posted_invoice(amount=100.0)
        with self.assertRaises(UserError) as caught:
            await self.tax_10.delete()
        self.assertIn("Take it off the products", str(caught.exception))
        self.assertIsNotNone(await get_model("Tax").filter(id=self.tax_10.id).first())

    async def test_an_unused_tax_can_still_be_deleted(self):
        tax = (await get_model("Tax").create(name="Unused 3%", rate=3.0, applies_on="Sale"))[0]
        await tax.delete()
        self.assertIsNone(await get_model("Tax").filter(id=tax.id).include_archived().first())

    async def test_a_contact_on_posted_bookings_cannot_be_deleted(self):
        contact = (await get_model("Contact").create(name="Booked Customer", is_customer=True))[0]
        await self._create_posted_invoice(amount=50.0, contact=contact)
        with self.assertRaises(UserError):
            await contact.delete()
        self.assertIsNotNone(await get_model("Contact").filter(id=contact.id).first())

    async def test_an_unused_contact_can_still_be_deleted(self):
        contact = (await get_model("Contact").create(name="Never Booked"))[0]
        await contact.delete()
        self.assertIsNone(await get_model("Contact").filter(id=contact.id).include_archived().first())

    async def test_a_company_with_books_cannot_be_deleted(self):
        await self._create_posted_invoice(amount=10.0, company=self.company_b, journal=self.sale_journal_b)
        with self.assertRaises(UserError) as caught:
            await self.company_b.delete()
        self.assertIn(self.company_b.name, str(caught.exception))
