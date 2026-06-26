"""
Tests for customer returns / RMA (SaleReturn).

Covers:
- SaleOrder.action_create_return pre-fills a draft return from the order's
  product lines.
- SaleReturn.action_confirm issues a Credit Note for the returned lines and
  marks the return Done.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module sales -k test_sale_return
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class SaleReturnTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Product = get_model("Product")

        cls.currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.contact = await Contact.create(name="Return Test Customer")
        cls.pricelist = await Pricelist.filter(active=True).first()
        if not cls.pricelist:
            cls.pricelist = await Pricelist.create(name="Default", currency=cls.currency)

        cls.product = await Product.create(name="Return Test Product", product_type="Service")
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
            description="Returnable widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await order.action_confirm()
        return await SaleOrder.filter(id=order.id).first()


class TestSaleReturn(SaleReturnTestBase):
    async def test_create_return_prefills_from_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        order = await self._confirmed_order(qty=5, price=100.0)

        await order.action_create_return()

        SaleReturn = get_model("SaleReturn")
        returns = await SaleReturn.filter(sale_order=order).prefetch_related("lines").all()
        self.assertEqual(len(returns), 1)
        ret = returns[0]
        self.assertEqual(ret.state, "Draft")
        self.assertTrue(ret.name.startswith("RMA/"))

        product_lines = [l for l in ret.lines if l.quantity]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].quantity, 5)
        self.assertEqual(product_lines[0].unit_price, 100.0)

    async def test_confirm_issues_credit_note(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal seeded")

        order = await self._confirmed_order(qty=5, price=100.0)
        await order.action_create_return()

        SaleReturn = get_model("SaleReturn")
        ret = await SaleReturn.filter(sale_order=order).prefetch_related("lines").first()

        # Partial return: only 2 of the 5 units.
        line = [l for l in ret.lines if l.quantity][0]
        await line.update(quantity=2)

        await ret.action_confirm()

        ret = await SaleReturn.filter(id=ret.id).first()
        self.assertEqual(ret.state, "Done")
        self.assertIsNotNone(ret.credit_note_id)

        FinancialDocument = get_model("FinancialDocument")
        credit_note = await FinancialDocument.filter(id=ret.credit_note_id).prefetch_related("lines").first()
        self.assertEqual(credit_note.type, "Credit Note")
        cn_product_lines = [l for l in credit_note.lines if l.display_type == "Product"]
        self.assertEqual(len(cn_product_lines), 1)
        self.assertEqual(cn_product_lines[0].quantity, 2)
        self.assertEqual(cn_product_lines[0].unit_price, 100.0)

    async def test_cannot_return_unconfirmed_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=self.contact.id, pricelist=self.pricelist.id)
        with self.assertRaises(UserError):
            await order.action_create_return()
