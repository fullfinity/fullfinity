# SPDX-License-Identifier: Apache-2.0
"""
A link button's count and the list it opens must describe the same records.

They are two separate queries written in two separate methods, so they drift: the
count is computed one way and the action collects ids another, or the action reuses a
WindowAction whose own `global_filter` is ANDed on top and quietly strips rows back
out. Either way the user sees a number and clicks into a list that disagrees with it.

Run with:
    ./fullfinity-server -c config.yaml test --module sales -k "test_link_button_counts"
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class LinkButtonCountTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Contact = get_model("Contact")
        Currency = get_model("Currency")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        cls.currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.contact = await Contact.create(name="Link Button Test Customer")
        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default", currency=cls.currency)

        cls.product = await Product.create(name="Link Button Test Product", track_inventory=False)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_order(self, qty=5, price=100.0):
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
            description="Widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()

    async def _invoice_and_post(self, order):
        CreateInvoiceWizard = get_model("CreateInvoiceWizard")
        wizard = await CreateInvoiceWizard.new({"order": order.id, "invoice_type": "Regular"})
        await wizard.action_create_invoice()
        await order.fetch_related("lines")
        for line in order.lines:
            if line.display_type == "Product":
                await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
                for il in line.invoice_lines or []:
                    doc = il.financial_document
                    if doc and doc.state == "Draft":
                        await doc.post()

    async def _rows_behind(self, action, model_name):
        """Records the action's list would actually show, filter and all."""
        from fullfinity.engine.Q import D, Q
        from fullfinity.engine.q_expression_utils import eval_q

        if action.get("record_id"):
            return [action["record_id"]]
        expr = action.get("global_filter")
        if not expr:
            return None  # unfiltered — every record of the model
        # The same evaluator the list endpoint uses, so the rows counted here are the
        # rows the user would actually see.
        q = eval_q(expr, {"__builtins__": {}, "Q": Q, "D": D}) if isinstance(expr, str) else expr
        return await get_model(model_name).filter(q).values_list("id", flat=True).all()


class TestSaleOrderInvoicesButton(LinkButtonCountTestBase):
    async def test_invoices_button_lists_every_document_it_counted(self):
        """A return's credit note is counted by the Invoices button, so it has to be
        listed by it too — the customer-invoice action's own type filter used to strip
        it back out, leaving a count of 2 opening a list of 1."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        SaleOrder = get_model("SaleOrder")
        SaleReturn = get_model("SaleReturn")

        order = await self._confirmed_order(qty=5, price=100.0)
        await self._invoice_and_post(order)

        # A partial return credits the customer: a Credit Note linked to the order lines.
        await order._create_return_draft()
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()
        ret_line = [l for l in ret.lines if l.quantity][0]
        await ret_line.update(quantity=2)
        await ret.action_confirm()

        order = await SaleOrder.filter(id=order.id).first()
        self.assertEqual(order.invoices_count, 2, "the invoice and its credit note")

        action = await order.action_view_invoices()
        rows = await self._rows_behind(action, "FinancialDocument")
        self.assertEqual(
            len(rows),
            order.invoices_count,
            "the Invoices list must show every document the button counted",
        )


class TestProductSalesButton(LinkButtonCountTestBase):
    async def test_sales_button_lists_exactly_what_it_counted(self):
        """The count is confirmed/done orders only; the list used to ignore state and
        show quotations and cancelled orders too."""
        if not self.variant:
            self.skipTest("product variant fixture not found")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")

        await self._confirmed_order(qty=1, price=10.0)

        # A quotation for the same product — never confirmed, so it is not a sale.
        quote = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        await SaleOrderLine.create(
            order=quote.id,
            display_type="Product",
            description="Widget",
            product_variant=self.variant.id,
            quantity=1,
            unit_price=10.0,
        )

        variant = await ProductVariant.filter(id=self.variant.id).first()
        action = await ProductVariant.action_view_sales([variant])
        rows = await self._rows_behind(action, "SaleOrder")
        self.assertEqual(
            len(rows),
            variant.sales_count,
            "the Sales list must show exactly the orders the button counted",
        )
        self.assertNotIn(quote.id, rows, "an unconfirmed quotation is not a sale")
