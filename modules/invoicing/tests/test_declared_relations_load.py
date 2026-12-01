# SPDX-License-Identifier: Apache-2.0
"""A calculated field reads the relations it declares without fetching them itself.

`@Model.calculate("lines", "lines__taxes")` is the list of what the compute reads, so the
engine loads exactly that before the body runs: one query per level for the whole page,
reloaded when the rows were written since, and never re-read where the record already holds
an answer it must keep (a value assigned in memory, or a relation a form pinned). A
collection that was never loaded on a saved row refuses to read as empty — it used to, and
a compute that forgot its fetch silently totalled nothing.

The invoice is the subject because it has each shape: lines and their taxes (a two-hop
collection path) and payment terms (a STORED calculated relation — it has a column, so it
loads like any other).
"""

from datetime import date, timedelta

from fullfinity.engine.Q import Q
from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.records import RelationshipError
from fullfinity.engine.testing import TestCase


class TestDeclaredRelationsAreLoaded(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_user_company(None)
        Tax = get_model("Tax")
        # A shipped sale tax: posting-ready (it carries distribution lines), and the expected
        # amount is asked of the one tax answer rather than assumed from its rate.
        cls.tax = await Tax.filter(
            Q(applies_on="Sale") | Q(applies_on="Both"), computation_method="Exclusive", rate__gt=0
        ).first()
        cls.expected_tax = (await Tax.compute_line([cls.tax], 1.0, 100.0))["tax"]
        PaymentTerm = get_model("PaymentTerm")
        PaymentTermLine = get_model("PaymentTermLine")
        cls.net30 = (await PaymentTerm.create(name="Declared Load Net 30"))[0]
        await PaymentTermLine.create(payment_term=cls.net30.id, percentage=100.0, days=30, sequence=10)
        cls.net60 = (await PaymentTerm.create(name="Declared Load Net 60"))[0]
        await PaymentTermLine.create(payment_term=cls.net60.id, percentage=100.0, days=60, sequence=10)
        cls.customer = (await get_model("Contact").create(name="Declared Load Customer"))[0]
        cls.income = await get_model("Account").resolve_role("default_income", company_id=cls.company.id)
        cls.journal = await get_model("Journal").resolve_default(cls.company.id, "Sale")

    async def _invoice(self):
        FinancialDocument = get_model("FinancialDocument")
        doc = await FinancialDocument.create(
            type="Customer Invoice",
            contact=self.customer.id,
            company=self.company.id,
            journal=self.journal.id,
            date=date(2026, 3, 1),
            payment_terms=self.net30.id,
        )
        await doc.update(
            lines=[
                [
                    "create",
                    {
                        "display_type": "Product",
                        "description": "Declared load",
                        "quantity": 1.0,
                        "unit_price": 100.0,
                        "account": self.income.id,
                        "taxes": [["link", [self.tax.id]]],
                    },
                ]
            ]
        )
        return doc[0].id

    async def _fresh(self, doc_id):
        """The invoice as a new query returns it: nothing loaded."""
        return await get_model("FinancialDocument").filter(id=doc_id).first()

    async def _fresh_line(self, doc_id):
        return await get_model("FinancialDocumentLine").filter(financial_document=doc_id).first()

    @staticmethod
    def _tax_in(breakdown):
        return round(sum(entry["amount"] for entry in breakdown or []), 2)

    async def test_a_compute_reads_its_declared_path_unfetched(self):
        doc = await self._fresh(await self._invoice())
        await doc.compute_tax_breakdown()
        self.assertEqual(self._tax_in(doc.tax_breakdown), self.expected_tax)

    async def test_a_stale_relation_is_reloaded(self):
        doc_id = await self._invoice()
        doc = await self._fresh(doc_id)
        await doc.fetch_related("lines", "lines__taxes")
        line = await self._fresh_line(doc_id)
        await line.update(taxes=[["clear"]])
        await doc.compute_tax_breakdown()
        self.assertGreater(self.expected_tax, 0.0)
        self.assertEqual(self._tax_in(doc.tax_breakdown), 0.0)

    async def test_a_stored_calculated_relation_is_loaded(self):
        doc = await self._fresh(await self._invoice())
        await doc.compute_due_date()
        self.assertEqual(doc.due_date, date(2026, 3, 1) + timedelta(days=30))

    async def test_an_assigned_relation_is_not_reread(self):
        doc = await self._fresh(await self._invoice())
        net60 = await get_model("PaymentTerm").filter(id=self.net60.id).first()
        doc.payment_terms = net60
        await doc.compute_due_date()
        self.assertEqual(doc.due_date, date(2026, 3, 1) + timedelta(days=60))

    async def test_assigned_lines_get_their_declared_taxes(self):
        doc_id = await self._invoice()
        doc = await self._fresh(doc_id)
        doc.lines = [await self._fresh_line(doc_id)]  # taxes not loaded on it
        await doc.compute_tax_breakdown()
        self.assertEqual(self._tax_in(doc.tax_breakdown), self.expected_tax)

    async def test_pinned_lines_still_get_their_declared_taxes(self):
        """A form effect pins the lines it was sent so they are not re-read — the next
        hop is still loaded on them (a line edit on an order once raised here)."""
        doc_id = await self._invoice()
        doc = await self._fresh(doc_id)
        doc.lines = [await self._fresh_line(doc_id)]
        doc._set.pin_relation("lines")
        try:
            await doc.compute_tax_breakdown()
        finally:
            doc._set.unpin_relation("lines")
        self.assertEqual(self._tax_in(doc.tax_breakdown), self.expected_tax)

    async def test_an_unloaded_collection_on_a_saved_row_refuses_to_read_as_empty(self):
        line = await self._fresh_line(await self._invoice())
        with self.assertRaises(RelationshipError):
            bool(line.taxes)
        with self.assertRaises(RelationshipError):
            list(line.taxes)

    async def test_an_unsaved_row_has_an_empty_collection(self):
        line = await get_model("FinancialDocumentLine").new({"quantity": 1.0}, init_mode=False)
        self.assertEqual(list(line.taxes), [])
