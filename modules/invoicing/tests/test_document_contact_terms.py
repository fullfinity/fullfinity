# SPDX-License-Identifier: Apache-2.0
"""A document raised without the form carries the contact's payment terms and tax rule.

A helpdesk ticket's invoice, an AI-read bill or an API import used to carry neither —
only the form's contact effect filled them in. They are editable computes now: the
customer's terms on an invoice, the vendor's on a bill, and a value the caller passes
(an order's own terms) stands.
"""

from datetime import date

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class TestDocumentCarriesTheContactsTerms(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        PaymentTerm = get_model("PaymentTerm")
        cls.company = await get_user_company(None)
        cls.customer_terms = await PaymentTerm.create(name="Doc Customer Terms")
        cls.vendor_terms = await PaymentTerm.create(name="Doc Vendor Terms")
        cls.rule = await get_model("TaxRule").create(name="Doc Contact Rule", company=cls.company.id)
        account = await get_model("Contact").create(
            name="Doc Account Ltd",
            entity_type="Company",
            customer_payment_terms=cls.customer_terms.id,
            vendor_payment_terms=cls.vendor_terms.id,
            tax_rule=cls.rule.id,
        )
        cls.person = await get_model("Contact").create(
            name="Doc Person", entity_type="Person", parent=account.id
        )

    async def _document(self, doc_type, journal_type, **extra):
        Journal = get_model("Journal")
        journal = await Journal.resolve_default(self.company.id, journal_type)
        return (
            await get_model("FinancialDocument").create(
                type=doc_type,
                contact=self.person.id,
                company=self.company.id,
                journal=journal.id,
                date=date.today(),
                **extra,
            )
        )[0]

    async def test_an_invoice_gets_the_customers_terms(self):
        doc = await self._document("Customer Invoice", "Sale")
        self.assertEqual(
            (doc.payment_terms_id, doc.tax_rule_id), (self.customer_terms.id, self.rule.id)
        )

    async def test_a_bill_gets_the_vendors_terms(self):
        doc = await self._document("Vendor Bill", "Purchase")
        self.assertEqual(
            (doc.payment_terms_id, doc.tax_rule_id), (self.vendor_terms.id, self.rule.id)
        )

    async def test_the_source_orders_terms_stand(self):
        """An invoice raised from an order passes the order's own — including no rule."""
        doc = await self._document(
            "Customer Invoice", "Sale", payment_terms=self.vendor_terms.id, tax_rule=None
        )
        self.assertEqual((doc.payment_terms_id, doc.tax_rule_id), (self.vendor_terms.id, None))

    async def test_a_chosen_rule_reads_back_from_a_fresh_query(self):
        """Reading a document recomputed its stored rule to feed a sibling compute, and
        handed back the contact's rule in place of the one chosen."""
        doc = await self._document("Customer Invoice", "Sale", tax_rule=None)
        reread = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertIsNone(reread.tax_rule_id)
        other = await get_model("TaxRule").create(name="Doc Chosen Rule", company=self.company.id)
        await doc.update(tax_rule=other.id)
        reread = await get_model("FinancialDocument").filter(id=doc.id).first()
        self.assertEqual(reread.tax_rule_id, other.id)

