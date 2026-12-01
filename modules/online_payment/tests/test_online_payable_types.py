# SPDX-License-Identifier: Apache-2.0
"""Guard: online collection is offered on customer invoices only.

Collect Online and Payment Link showed on a Debit Note — the vendor-side document (a
supplier's refund of a bill) — and Collect Online did not check the type at all, so staff
could open a customer payment page for money a SUPPLIER owes. A credit note is money we owe
the customer, so it is not collected either.

Run: ./fullfinity-server -c config.yaml test --module online_payment -k test_online_payable_types
"""

from pathlib import Path

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.testing import TestCase

_MODULE = Path(__file__).resolve().parent.parent


class OnlinePayableTypesTest(TestCase):
    async def _posted(self, doc_type):
        return await get_model("FinancialDocument").new(
            {"type": doc_type, "state": "Posted", "payment_status": "Unpaid"}
        )

    async def test_collect_online_refuses_non_customer_documents(self):
        for doc_type in ("Debit Note", "Credit Note", "Vendor Bill"):
            doc = await self._posted(doc_type)
            with self.assertRaises(UserError):
                await doc.action_collect_payment()

    async def test_payment_link_refuses_a_debit_note(self):
        doc = await self._posted("Debit Note")
        with self.assertRaises(UserError):
            await doc.action_create_payment_link()

    async def test_the_form_offers_them_on_customer_invoices_only(self):
        text = (_MODULE / "views" / "financial_document_inherit.yaml").read_text()
        self.assertNotIn("Debit Note", text)
