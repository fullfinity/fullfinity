# SPDX-License-Identifier: Apache-2.0
"""Guard: a draft financial document has a readable name, not a blank one and not its row id.

`number` is deliberately empty until the document is posted — a placeholder would be the same
string on every draft in a company, which is why numbering had no uniqueness before. That
leaves `display_name` with nothing to read, and both available answers are wrong:

* return the empty number, and the breadcrumb, the record header and every relation picker
  render BLANK — the bug this test was written for, visible on the invoice form;
* fall through to the base `get_display_name`, which labels a nameless record `str(record.id)`
  — a bare integer that reads exactly like an invoice number and is not one. On the document
  where the number is legally load-bearing, that is worse than blank.

So a draft names its own kind. Nothing raises in either failure mode, which is why it is
pinned here rather than left to review.
"""
from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoicing_gaps import InvoicingGapsTestBase


class TestDraftDisplayName(InvoicingGapsTestBase):
    """Rides the shared invoicing fixture — a document needs a journal, company and currency."""

    async def _draft(self, doc_type="Customer Invoice"):
        journal = (
            self.purchase_journal
            if doc_type in ("Vendor Bill", "Debit Note")
            else self.sale_journal
        )
        contact = await get_model("Contact").create(name=f"Draft Label {doc_type}")
        return await get_model("FinancialDocument").create(
            type=doc_type,
            contact=contact.id,
            journal=journal.id,
            company=self.company_a.id,
            currency=self.usd.id,
        )

    async def test_a_draft_is_named_for_its_kind(self):
        doc = await self._draft("Customer Invoice")
        await doc.get_display_name()
        self.assertEqual(doc.display_name, "Draft Customer Invoice")

    async def test_a_draft_bill_says_bill(self):
        doc = await self._draft("Vendor Bill")
        await doc.get_display_name()
        self.assertEqual(doc.display_name, "Draft Vendor Bill")

    async def test_a_draft_name_is_never_blank(self):
        """The reported bug: an empty title bar on the invoice form."""
        doc = await self._draft()
        await doc.get_display_name()
        self.assertTrue(
            (doc.display_name or "").strip(),
            "a draft rendered with no name at all — this is the blank breadcrumb and blank "
            "record header on the invoice form",
        )

    async def test_a_draft_is_never_labelled_with_its_row_id(self):
        """The base implementation's fallback, which must not be inherited here."""
        doc = await self._draft()
        await doc.get_display_name()
        self.assertNotEqual(
            doc.display_name, str(doc.id),
            "a draft was labelled with its database id, which reads like an invoice number",
        )

    async def test_a_posted_document_shows_its_number(self):
        """The label must still be the real number once one exists."""
        doc = await self._draft()
        await doc.update(number="INV/2026/0042")
        await doc.get_display_name()
        self.assertEqual(doc.display_name, "INV/2026/0042")
