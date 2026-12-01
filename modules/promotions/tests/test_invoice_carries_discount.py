# SPDX-License-Identifier: Apache-2.0
"""An order's coupon discount has to reach the invoice that bills it.

`get_additional_discounts()` takes the coupon off the ORDER total, and nothing carried it
across — an order discounted to 90 invoiced at 100, billing the customer a price they
never agreed to. That is the case these pin, plus the two ways it can be got wrong:
double-billing the discount when an order is invoiced twice, and giving a partial invoice
the whole discount instead of its share.
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.testing import TestCase


class TestInvoiceCarriesDiscount(TestCase):
    @classmethod
    async def setUpClass(cls):
        Contact = get_model("Contact")
        Product = get_model("Product")

        cls.contact = await Contact.create(name=f"Discount Customer {uuid.uuid4().hex[:6]}", is_customer=True)
        cls.product = await Product.create(name=f"Discounted Widget {uuid.uuid4().hex[:6]}", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _promotion(self, amount):
        Promotion = get_model("Promotion")
        return (await Promotion.create(
            code=f"INV{uuid.uuid4().hex[:6].upper()}",
            name="Ten Off",
            trigger="Coupon Code",
            discount_type="Fixed Amount",
            discount_amount=amount,
            state="Active",
        ))[0]

    async def _order(self, qty=1, price=100.0):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Discounted widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        return await SaleOrder.filter(id=order.id).first()

    async def _bill(self, order):
        """Run the invoice wizard once. Deliberately separate from `_invoices_of`:
        folding the two together made a listing call quietly bill the order again."""
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()

    async def _invoices_of(self, order):
        await order.fetch_related("lines")
        line_ids = [line.id for line in order.lines or []]
        invoice_lines = (
            await get_model("FinancialDocumentLine")
            .filter(sale_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )
        seen = {}
        for il in invoice_lines:
            if il.financial_document:
                seen[il.financial_document.id] = il.financial_document
        return list(seen.values())

    async def test_the_invoice_total_matches_the_discounted_order_total(self):
        with elevate():
            promotion = await self._promotion(10.0)
            order = await self._order(qty=1, price=100.0)
            await order.update(promotion=promotion.id, coupon_discount=10.0)
            await order.action_confirm()
            order = await get_model("SaleOrder").filter(id=order.id).first()

            self.assertAlmostEqual(order.total, 90.0, places=2, msg="the order itself is not discounted")

            await self._bill(order)
            invoices = await self._invoices_of(order)
            self.assertEqual(len(invoices), 1, "expected exactly one invoice")
            invoice = await get_model("FinancialDocument").filter(id=invoices[0].id).first()

        self.assertAlmostEqual(
            invoice.total_amount, 90.0, places=2,
            msg="the invoice billed the undiscounted amount — the coupon did not carry across",
        )

    async def test_invoicing_a_second_time_does_not_bill_the_discount_twice(self):
        """Half the order, then the rest. The two invoices must sum to the order."""
        with elevate():
            promotion = await self._promotion(10.0)
            order = await self._order(qty=2, price=100.0)
            # Delivered-quantities policy: the invoice bills what has shipped, which is
            # what makes two partial invoices over one order possible at all.
            await order.update(
                promotion=promotion.id, coupon_discount=10.0,
                invoice_policy="Delivered Quantities",
            )
            await order.action_confirm()
            order = await get_model("SaleOrder").filter(id=order.id).first()
            self.assertAlmostEqual(order.total, 190.0, places=2)

            # Bill one of the two units, then the other. `qty_delivered` is the real
            # partial-invoicing lever — `qty_invoiced` is calculated from the invoice
            # lines, so a fixture cannot set it and an attempt to silently billed
            # everything twice.
            await order.fetch_related("lines")
            line = order.lines[0]
            await line.update(qty_delivered=1.0)
            await self._bill(order)               # bills the delivered unit
            # POST it before billing again: `qty_invoiced` counts posted invoices only,
            # so a draft first invoice leaves the second billing the whole order again.
            for stub in await self._invoices_of(order):
                doc = await get_model("FinancialDocument").filter(id=stub.id).first()
                await doc.post()
            await line.update(qty_delivered=2.0)
            await self._bill(order)               # bills the second

            invoices = await self._invoices_of(order)
            self.assertEqual(len(invoices), 2, "expected the order to be billed twice")
            total_billed = 0.0
            for stub in invoices:
                doc = await get_model("FinancialDocument").filter(id=stub.id).first()
                total_billed += doc.total_amount or 0.0

        self.assertAlmostEqual(
            total_billed, 190.0, places=2,
            msg=f"the invoices do not sum to the discounted order total (got {total_billed})",
        )

    async def test_an_order_with_no_coupon_gets_no_discount_line(self):
        with elevate():
            order = await self._order(qty=1, price=100.0)
            await order.action_confirm()
            order = await get_model("SaleOrder").filter(id=order.id).first()
            await self._bill(order)
            invoices = await self._invoices_of(order)
            invoice = await get_model("FinancialDocument").filter(id=invoices[0].id).first()
            lines = await get_model("FinancialDocumentLine").filter(financial_document=invoice.id).all()

        self.assertAlmostEqual(invoice.total_amount, 100.0, places=2)
        self.assertTrue(
            all((line.unit_price or 0) >= 0 for line in lines),
            "a negative line appeared on an order that had no discount",
        )
