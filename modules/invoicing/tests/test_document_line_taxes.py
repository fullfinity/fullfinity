# SPDX-License-Identifier: Apache-2.0
"""A document line STORES the taxes it charges, and a document's due date follows its terms.

Both used to be the form's alone. Invoice lines stored the product's taxes and had the
document's rule applied on every total — so a reverse-charge invoice printed "VAT 20%" on
lines charging none, and lines the form had already mapped were mapped twice. And the due
date followed the payment terms through a form effect, so a document raised any other way
(a wizard, the till, a helpdesk ticket, a schedule) was due the day it was issued unless
its caller re-derived it by hand — nine did, one did not.
"""

import uuid
from datetime import date, timedelta

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.testing import TestCase


class DocumentTaxesTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        unique = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        Tax = get_model("Tax")
        cls.standard = await Tax.create(name=f"Doc Std {unique}", rate=20.0, applies_on="Both")
        cls.zero = await Tax.create(name=f"Doc Zero {unique}", rate=0.0, applies_on="Both")
        account = await get_model("Account").create(
            name=f"Doc Line Tax {unique}", code=f"2230-{unique}", type="Current Liability"
        )
        for tax in (cls.standard, cls.zero):
            await get_model("TaxDistribution").create(
                tax=tax.id, account=account.id, refund_account=account.id, percentage=100.0
            )
        cls.rule = await get_model("TaxRule").create(
            name=f"Doc Reverse Charge {unique}", company=cls.company.id
        )
        await get_model("TaxRuleTaxMapping").create(
            tax_rule=cls.rule.id, tax_src=cls.standard.id, tax_dest=cls.zero.id
        )
        PaymentTerm = get_model("PaymentTerm")
        cls.net30 = await PaymentTerm.create(name=f"Doc Net 30 {unique}")
        await get_model("PaymentTermLine").create(payment_term=cls.net30.id, days=30, percentage=100.0)
        cls.net10 = await PaymentTerm.create(name=f"Doc Net 10 {unique}")
        await get_model("PaymentTermLine").create(payment_term=cls.net10.id, days=10, percentage=100.0)
        Contact = get_model("Contact")
        cls.exporter = await Contact.create(
            name=f"Doc Export Co {unique}", entity_type="Company", tax_rule=cls.rule.id,
            customer_payment_terms=cls.net30.id,
        )
        cls.domestic = await Contact.create(name=f"Doc Domestic {unique}", entity_type="Company")
        product = await get_model("Product").create(
            name=f"Doc Widget {unique}", sale_price=100.0, sale_allowed=True, track_inventory=False,
        )
        await product.update(sale_taxes=[["link", [cls.standard.id]]])
        cls.product = product
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        cls.journal = await get_model("Journal").resolve_default(cls.company.id, "Sale")

    async def _invoice(self, contact, **extra):
        return (
            await get_model("FinancialDocument").create(
                type="Customer Invoice", contact=contact.id, company=self.company.id,
                journal=self.journal.id, date=extra.pop("date", date.today()), **extra,
            )
        )[0]

    async def _line(self, document, **extra):
        return (
            await get_model("FinancialDocumentLine").create(
                financial_document=document.id, product=self.variant.id, description="Widget",
                quantity=1, unit_price=100.0, **extra,
            )
        )[0]

    @staticmethod
    async def tax_ids(line):
        reread = (
            await get_model("FinancialDocumentLine").filter(id=line.id).prefetch_related("taxes").first()
        )
        return sorted(tax.id for tax in reread.taxes or [])


class TestALineStoresTheTaxItCharges(DocumentTaxesTestBase):
    async def test_a_line_raised_without_the_form_is_taxed(self):
        line = await self._line(await self._invoice(self.domestic))
        self.assertEqual(await self.tax_ids(line), [self.standard.id])

    async def test_it_stores_the_rules_answer_and_charges_exactly_that(self):
        document = await self._invoice(self.exporter)
        line = await self._line(document)
        self.assertEqual(await self.tax_ids(line), [self.zero.id])
        reread = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertAlmostEqual(reread.total_tax, 0.0, places=2)
        self.assertAlmostEqual(reread.total_amount, 100.0, places=2)

    async def test_a_new_contact_retaxes_a_draft(self):
        document = await self._invoice(self.domestic)
        line = await self._line(document)
        await document.update(contact=self.exporter.id)
        self.assertEqual(await self.tax_ids(line), [self.zero.id])
        reread = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertAlmostEqual(reread.total_tax, 0.0, places=2)

    async def test_taxes_given_by_the_caller_are_not_mapped_again(self):
        """An order's lines arrive already mapped; the invoice charges them as given."""
        document = await self._invoice(self.exporter)
        line = await self._line(document, taxes=[["set", [self.standard.id]]])
        self.assertEqual(await self.tax_ids(line), [self.standard.id])
        reread = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertAlmostEqual(reread.total_tax, 20.0, places=2)


class TestTheDueDateFollowsTheTerms(DocumentTaxesTestBase):
    async def test_a_document_raised_without_the_form_is_due_on_its_terms(self):
        document = await self._invoice(self.exporter, date=date(2026, 3, 1))
        self.assertEqual(document.payment_terms_id, self.net30.id)
        self.assertEqual(document.due_date, date(2026, 3, 31))

    async def test_a_chosen_due_date_stands(self):
        document = await self._invoice(self.exporter, date=date(2026, 3, 1), due_date=date(2026, 3, 5))
        self.assertEqual(document.due_date, date(2026, 3, 5))

    async def test_new_terms_or_a_new_date_move_it(self):
        document = await self._invoice(self.exporter, date=date(2026, 3, 1))
        await document.update(payment_terms=self.net10.id)
        reread = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertEqual(reread.due_date, date(2026, 3, 11))
        await document.update(date=date(2026, 4, 1))
        reread = await get_model("FinancialDocument").filter(id=document.id).first()
        self.assertEqual(reread.due_date, date(2026, 4, 11))

    async def test_no_terms_means_due_on_issue(self):
        document = await self._invoice(self.domestic, date=date(2026, 3, 1), payment_terms=None)
        self.assertEqual(document.due_date, date(2026, 3, 1))

    async def test_the_companys_default_terms_reach_any_document(self):
        """The configured default reached only a new invoice opened in the form."""
        await get_model("CompanyConfig").set_value(
            "default_customer_payment_terms", self.net10.id, self.company.id
        )
        document = await self._invoice(self.domestic, date=date(2026, 3, 1))
        self.assertEqual(document.payment_terms_id, self.net10.id)
        self.assertEqual(document.due_date, date(2026, 3, 1) + timedelta(days=10))


class TestARecurringScheduleRaisesWhatItShows(DocumentTaxesTestBase):
    async def test_the_schedules_taxes_are_charged_through_the_contacts_rule(self):
        income = await get_model("Account").resolve_role("default_income", company_id=self.company.id)
        entry = (
            await get_model("RecurringEntry").create(
                name="Doc Schedule", contact=self.exporter.id, company=self.company.id,
                type="Customer Invoice", next_date=date(2026, 3, 1),
            )
        )[0]
        self.assertEqual(entry.tax_rule_id, self.rule.id)
        await get_model("RecurringEntryLine").create(
            recurring_entry=entry.id, product=self.product.id, description="Widget",
            quantity=1, unit_price=100.0, account=income.id,
            taxes=[["set", [self.standard.id]]],
        )
        entry = await get_model("RecurringEntry").filter(id=entry.id).first()
        document = await entry._generate_financial_document()
        await document.fetch_related("lines")
        line = document.lines[0]
        self.assertEqual(line.product_id, self.variant.id)
        self.assertEqual(await self.tax_ids(line), [self.zero.id])
        self.assertEqual((document.tax_rule_id, document.due_date), (self.rule.id, date(2026, 3, 31)))
