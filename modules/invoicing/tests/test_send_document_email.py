# SPDX-License-Identifier: Apache-2.0
"""The email that sends an invoice or a credit note reads as the customer expects.

Its subject used to print the internal document type ("Customer Invoice INV/2026/0001 from …")
untranslated, and a credit note's body claimed the credit "has been applied to your account" —
true only once it was matched against an invoice, which nothing checked.
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.invoicing.tests.test_invoicing_comprehensive import InvoicingTestBase


class TestSendDocumentEmail(InvoicingTestBase):
    async def _render(self, doc):
        EmailTemplate = get_model("EmailTemplate")
        template = await EmailTemplate.filter(identifier="financial_document_send_template").first()
        await doc.fetch_related("company")
        return await template.render_template(template, "FinancialDocument", doc.id), doc.company.name

    async def test_an_invoice_is_sent_as_an_invoice(self):
        doc = await self.create_invoice()
        await doc.post()
        rendered, company = await self._render(doc)
        self.assertEqual(rendered["subject"].strip(), f"Invoice {doc.number} from {company}")

    async def test_a_credit_note_says_what_it_is_and_claims_nothing_about_its_use(self):
        doc = await self.create_invoice(doc_type="Credit Note")
        await doc.post()
        rendered, company = await self._render(doc)
        self.assertEqual(rendered["subject"].strip(), f"Credit note {doc.number} from {company}")
        self.assertNotIn("has been applied", rendered["content"])
