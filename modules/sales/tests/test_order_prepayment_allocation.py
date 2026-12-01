# SPDX-License-Identifier: Apache-2.0
"""A payment taken against an ORDER must settle the invoice raised from that order.

A customer can pay before any invoice exists — Accept & Pay on a portal quote, or a webshop
checkout. The Payment posts with a contact and a journal and nothing tying it to the order,
so invoicing the order later produced an invoice reading **fully unpaid** sitting next to an
unallocated credit on the customer's account: right in total, wrong on both documents, and
only reconcilable by someone remembering to open the apply-credit wizard.

`Payment.sale_order` carries the link and `FinancialDocument.post` allocates on it.
"""

from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class OrderPrepaymentAllocationTest(TestCase):
    @classmethod
    async def setUpClass(cls):
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")
        Pricelist = get_model("Pricelist")

        cls.currency = await Currency.filter(name="USD").first()
        if not cls.currency:
            cls.currency = await Currency.create(name="USD", symbol="$", rounding=0.01, active=True)
        # Deliberately NOT a fresh company: an order takes the acting user's company, and a
        # payment referencing it must belong to the same one — the cross-company guard
        # rejects anything else, which is correct and is what this fixture respects.
        cls.contact = await Contact.create(name="Prepaying Customer", is_customer=True)
        cls.pricelist = await Pricelist.create(name="Prepay Pricelist", currency=cls.currency.id)
        cls.product = await Product.create(name="Prepaid Widget", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_order(self, qty=2, price=250.0):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(
            contact=self.contact.id,
            pricelist=self.pricelist.id,
            invoice_policy="Ordered Quantities",
        )
        await SaleOrderLine.create(
            order=order.id,
            display_type="Product",
            description="Prepaid widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _pay_the_order(self, order, amount):
        """What Accept & Pay / a webshop checkout produce: a posted customer payment
        against the ORDER, with no invoice in existence yet."""
        Payment = get_model("Payment")
        journal = await get_model("Journal").resolve_default(order.company_id, ["Bank", "Cash"])
        payment = await Payment.create(
            date=date.today(),
            contact=self.contact.id,
            journal=journal.id,
            company=order.company_id,
            currency=self.currency.id,
            total_amount=amount,
            type="Receive",
            sale_order=order.id,
            memo=f"Online payment for {order.name}",
        )
        await payment.post()
        return await Payment.filter(id=payment.id).first()

    async def _invoice_of(self, order):
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        line_ids = [line.id for line in order.lines or []]
        invoice_lines = (
            await get_model("FinancialDocumentLine")
            .filter(sale_lines__id__in=line_ids)
            .prefetch_related("financial_document")
            .all()
        )
        for il in invoice_lines:
            if il.financial_document:
                return il.financial_document
        return None

    async def test_prepayment_settles_the_invoice_on_post(self):
        FinancialDocument = get_model("FinancialDocument")
        order = await self._confirmed_order()
        await self._pay_the_order(order, float(order.total or 0))

        invoice = await self._invoice_of(order)
        self.assertIsNotNone(invoice)
        if invoice.state == "Draft":
            await invoice.post()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(
            invoice.payment_status,
            "Paid",
            "a customer who already paid the order must not be shown an unpaid invoice",
        )
        self.assertAlmostEqual(float(invoice.total_due or 0), 0.0, places=2)

    async def test_partial_prepayment_leaves_the_balance_due(self):
        """Allocation applies what fits — it must not overstate what was paid."""
        FinancialDocument = get_model("FinancialDocument")
        order = await self._confirmed_order()
        total = float(order.total or 0)
        await self._pay_the_order(order, round(total / 2, 2))

        invoice = await self._invoice_of(order)
        if invoice.state == "Draft":
            await invoice.post()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertEqual(invoice.payment_status, "Partially Paid")
        self.assertAlmostEqual(float(invoice.total_due or 0), round(total / 2, 2), places=2)

    async def test_an_unrelated_payment_is_not_touched(self):
        """Only payments taken against THIS order are allocated. A credit the customer
        holds for another reason stays where the merchant put it."""
        FinancialDocument = get_model("FinancialDocument")
        Payment = get_model("Payment")

        order = await self._confirmed_order()
        journal = await get_model("Journal").resolve_default(order.company_id, ["Bank", "Cash"])
        loose = await Payment.create(
            date=date.today(),
            contact=self.contact.id,
            journal=journal.id,
            company=order.company_id,
            currency=self.currency.id,
            total_amount=5000.0,
            type="Receive",
            memo="On-account credit, not for any order",
        )
        await loose.post()

        invoice = await self._invoice_of(order)
        if invoice.state == "Draft":
            await invoice.post()

        invoice = await FinancialDocument.filter(id=invoice.id).first()
        self.assertNotEqual(
            invoice.payment_status,
            "Paid",
            "an unrelated on-account credit must not be auto-applied",
        )
        loose = await Payment.filter(id=loose.id).first()
        self.assertAlmostEqual(await loose.unallocated_amount(), 5000.0, places=2)
