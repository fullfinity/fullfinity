# SPDX-License-Identifier: Apache-2.0
"""Cost and margin on customer invoices and credit notes.

An invoice line reports its margin against a unit `cost`: the product's cost on the invoice
date when nothing more specific speaks for it, the caller's when given (an invoice billed
from an order passes the order's). A bill has no margin. The figures are restricted to the
Costs & Margins group at every layer, and a pivot declaring a margin measure drops it for
everyone else instead of failing.

Run with:
    ./fullfinity-server -c config.yaml test --module invoicing -k test_invoice_margin
"""

import uuid

from fullfinity.engine.base import get_model, get_user_company
from fullfinity.engine.exceptions import AccessError
from fullfinity.engine.testing import TestCase


class InvoiceMarginBase(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.tag = uuid.uuid4().hex[:6]
        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.product = (await get_model("Product").create(
            name=f"Margin Widget {cls.tag}", sale_price=40.0, cost_price=25.0,
            track_inventory=False, currency=cls.company.currency.id,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()
        await cls.product.fetch_related("uom")
        cls.dozen = await get_model("UoM").filter(
            category=cls.product.uom.category_id, factor=12.0
        ).first()
        cls.customer = (await get_model("Contact").create(name=f"Margin Customer {cls.tag}"))[0]

    async def _document(self, doc_type="Customer Invoice"):
        return (await get_model("FinancialDocument").create(
            type=doc_type, contact=self.customer.id,
        ))[0]

    async def _line(self, document, **vals):
        Line = get_model("FinancialDocumentLine")
        vals.setdefault("product", self.variant.id)
        line = (await Line.create(financial_document=document.id, **vals))[0]
        return await Line.filter(id=line.id).first()

    async def _reload(self, document):
        return await get_model("FinancialDocument").filter(id=document.id).first()


class InvoiceMarginTest(InvoiceMarginBase):

    async def test_a_line_without_an_order_costs_what_the_product_costs(self):
        invoice = await self._document()
        line = await self._line(invoice, quantity=3, unit_price=40.0)
        self.assertEqual(line.cost, 25.0)
        self.assertEqual(line.margin, 45.0)
        self.assertEqual(line.margin_percent, 37.5)

        invoice = await self._reload(invoice)
        self.assertEqual(invoice.total_cost, 75.0)
        self.assertEqual(invoice.margin, 45.0)
        self.assertEqual(invoice.margin_percent, 37.5)

    async def test_the_cost_is_per_the_lines_own_unit(self):
        if not self.dozen:
            self.skipTest("no dozen unit in the product's unit category")
        invoice = await self._document()
        line = await self._line(invoice, quantity=1, uom=self.dozen.id, unit_price=480.0)
        self.assertEqual(line.cost, 300.0, "a dozen costs twelve of the product's unit")
        self.assertEqual(line.margin, 180.0)

    async def test_a_line_created_with_its_taxes_reports_its_cost_of_sales(self):
        # A relation in the same create takes the engine's post-insert recompute, where the
        # cost of sales used to be worked out from a blank cost and a blank document type —
        # and stored as 0 (an invoice billed from an order, its lines linked to the order's).
        tax = (await get_model("Tax").create(name=f"Margin Tax {self.tag}", rate=10.0, applies_on="Sale"))[0]
        invoice = await self._document()
        line = await self._line(invoice, quantity=2, unit_price=40.0, cost=30.0,
                                taxes=[["link", [tax.id]]])
        self.assertEqual(line.doc_type, "Customer Invoice")
        self.assertEqual(line.cost, 30.0)
        self.assertEqual(line.cost_of_sales, 60.0)
        self.assertEqual(line.gross_margin, 20.0)

    async def test_a_cost_the_caller_gives_stands(self):
        invoice = await self._document()
        line = await self._line(invoice, quantity=2, unit_price=40.0, cost=30.0)
        self.assertEqual(line.cost, 30.0)
        self.assertEqual(line.margin, 20.0)

    async def test_an_invoice_wide_discount_lowers_the_margin(self):
        invoice = await self._document()
        await self._line(invoice, quantity=3, unit_price=40.0)
        await self._line(
            invoice, product=None, description="Loyalty discount", quantity=1,
            unit_price=-20.0, adjustment="Discount",
        )
        invoice = await self._reload(invoice)
        self.assertEqual(invoice.total_cost, 75.0, "the discount line costs nothing")
        self.assertEqual(invoice.margin, 25.0, "120 - 20 revenue, less 75 cost")

    async def test_a_bill_has_no_margin(self):
        bill = await self._document("Vendor Bill")
        line = await self._line(bill, quantity=3, unit_price=25.0)
        self.assertEqual(line.cost, 0.0)
        bill = await self._reload(bill)
        self.assertEqual((bill.total_cost, bill.margin, bill.margin_percent), (0.0, 0.0, 0.0))

    async def test_a_copy_carries_the_cost_of_what_it_copies(self):
        """A credit note made by reversal is a clone, so it reverses at the invoice's cost —
        not at whatever the product costs on the day of the refund."""
        invoice = await self._document()
        await self._line(invoice, quantity=2, unit_price=40.0, cost=31.0)
        await self.product.update(cost_price=99.0)
        copy = await invoice.clone()
        await copy.fetch_related("lines")
        product_lines = [line for line in copy.lines if line.display_type == "Product"]
        self.assertEqual([line.cost for line in product_lines], [31.0])

    async def test_cost_and_margin_are_withheld_outside_the_group(self):
        from fullfinity.engine.api.api import fetch_model_data

        invoice = await self._document()
        await self._line(invoice, quantity=3, unit_price=40.0)
        fields = ["id", "subtotal", "cost", "margin"]
        flt = f"Q(financial_document__id={invoice.id})"

        async with self.act_as_role("invoicing_user"):
            rows, _ = await fetch_model_data("FinancialDocumentLine", filter_str=flt, fields=fields)
            self.assertTrue(rows)
            for row in rows:
                self.assertNotIn("cost", row)
                self.assertNotIn("margin", row)
            with self.assertRaises(AccessError):
                await fetch_model_data(
                    "FinancialDocumentLine", filter_str="Q(cost__gt=10)", counter=True
                )

        async with self.act_as_role("invoicing_bookkeeper"):
            rows, _ = await fetch_model_data("FinancialDocumentLine", filter_str=flt, fields=fields)
            self.assertEqual([row["cost"] for row in rows], [25.0])

    async def test_a_pivot_drops_a_measure_the_user_may_not_read(self):
        from fullfinity.engine.action_builder import apply_view_gating

        def arch():
            return [{"row_fields": [{"field": "product"}],
                     "measures": ["Sum_of_subtotal", "Sum_of_margin", "Count"]}]

        async with self.act_as_role("invoicing_user"):
            gated = await apply_view_gating(arch(), "FinancialDocumentLine")
            self.assertEqual(gated[0]["measures"], ["Sum_of_subtotal", "Count"])

            only_margin = [{"measures": ["Sum_of_margin"]}]
            await apply_view_gating(only_margin, "FinancialDocumentLine")
            self.assertEqual(only_margin[0]["measures"], ["Count"])

        async with self.act_as_role("invoicing_bookkeeper"):
            gated = await apply_view_gating(arch(), "FinancialDocumentLine")
            self.assertEqual(gated[0]["measures"], ["Sum_of_subtotal", "Sum_of_margin", "Count"])


class InvoiceReportingAmountsTest(InvoiceMarginBase):
    """Cost of Sales and Gross Margin: company currency, the document's rate, signed."""

    async def test_an_invoice_reports_its_cost_and_margin(self):
        invoice = await self._document()
        line = await self._line(invoice, quantity=3, unit_price=40.0)
        self.assertEqual(line.cost_of_sales, 75.0)
        self.assertEqual(line.gross_margin, 45.0)

    async def test_a_credit_note_counts_against_them(self):
        credit = await self._document("Credit Note")
        line = await self._line(credit, quantity=3, unit_price=40.0)
        self.assertEqual(line.cost_of_sales, -75.0)
        self.assertEqual(line.gross_margin, -45.0)

    async def test_a_bill_reports_nothing(self):
        bill = await self._document("Vendor Bill")
        line = await self._line(bill, quantity=3, unit_price=25.0)
        self.assertEqual((line.cost_of_sales, line.gross_margin), (0.0, 0.0))

    async def test_a_foreign_document_reports_at_its_own_rate(self):
        Currency = get_model("Currency")
        foreign = await Currency.filter(name="EUR").include_archived().first()
        if not foreign or foreign.id == self.company.currency_id:
            self.skipTest("no second currency")
        from datetime import date, timedelta
        await get_model("CurrencyRate").create(
            currency=foreign.id, company=self.company.id,
            date=date.today() - timedelta(days=1), rate=2.0,
        )
        invoice = (await get_model("FinancialDocument").create(
            type="Customer Invoice", contact=self.customer.id,
            currency=foreign.id, exchange_rate=2.0,
        ))[0]
        line = await self._line(invoice, quantity=1, unit_price=100.0, cost=30.0)
        self.assertEqual(line.cost_of_sales, 60.0, "30 in the document's currency at 2.0")
        self.assertEqual(line.gross_margin, 140.0)

    async def test_the_pivot_sums_them_with_a_refund_subtracting(self):
        from fullfinity.engine.api.api import fetch_model_data
        from fullfinity.engine.middleware import get_registry

        invoice = await self._document()
        await self._line(invoice, quantity=3, unit_price=40.0)
        credit = await self._document("Credit Note")
        await self._line(credit, quantity=1, unit_price=40.0)
        measure = "Sum_of_cost_of_sales,Sum_of_gross_margin"
        async with self.act_as_role("invoicing_bookkeeper"):
            tree, _ = await fetch_model_data(
                "FinancialDocumentLine",
                filter_str=f"Q(financial_document__id__in={[invoice.id, credit.id]})",
                group_fields=[{"field": "product"}],
                measure=measure,
                mode="pivot",
                model_registry=get_registry("FinancialDocumentLine"),
                row_field_count=1,
            )
        (row,) = tree["rows"]
        self.assertEqual(row["values"]["_total_Sum_of_cost_of_sales"], 50.0, "75 billed, 25 refunded")
        self.assertEqual(row["values"]["_total_Sum_of_gross_margin"], 30.0)
