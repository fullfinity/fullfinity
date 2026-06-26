"""
Tests for vendor returns / debit notes (PurchaseReturn).

Covers:
- PurchaseOrder.action_create_return pre-fills a draft return from the order's
  product lines.
- PurchaseReturn.action_confirm issues a Debit Note for the returned lines and
  marks the return Done.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module purchase -k test_purchase_return
"""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class PurchaseReturnTestBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        Contact = get_model("Contact")
        Product = get_model("Product")

        cls.currency = await Currency.filter(name__eq="USD").first() or await Currency.filter().first()
        cls.vendor = await Contact.create(name="Return Test Vendor", is_vendor=True)
        cls.product = await Product.create(name="Return Test Purchased Product", product_type="Service")
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()

    async def _confirmed_po(self, qty=5, price=50.0):
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        po = await PurchaseOrder.create(
            vendor=self.vendor.id,
            currency=self.currency.id,
            date=date.today(),
        )
        await PurchaseOrderLine.create(
            order=po.id,
            display_type="Product",
            description="Returnable widget",
            product_variant=self.variant.id,
            quantity=qty,
            unit_price=price,
        )
        await po.action_confirm()
        return await PurchaseOrder.filter(id=po.id).first()


class TestPurchaseReturn(PurchaseReturnTestBase):
    async def test_create_return_prefills_from_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        po = await self._confirmed_po(qty=5, price=50.0)

        await po.action_create_return()

        PurchaseReturn = get_model("PurchaseReturn")
        returns = await PurchaseReturn.filter(purchase_order=po).prefetch_related("lines").all()
        self.assertEqual(len(returns), 1)
        ret = returns[0]
        self.assertEqual(ret.state, "Draft")
        self.assertTrue(ret.name.startswith("PRET/"))

        product_lines = [l for l in ret.lines if l.quantity]
        self.assertEqual(len(product_lines), 1)
        self.assertEqual(product_lines[0].quantity, 5)
        self.assertEqual(product_lines[0].unit_price, 50.0)

    async def test_confirm_issues_debit_note(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Purchase").first():
            self.skipTest("no purchase journal seeded")

        po = await self._confirmed_po(qty=5, price=50.0)
        await po.action_create_return()

        PurchaseReturn = get_model("PurchaseReturn")
        ret = await PurchaseReturn.filter(purchase_order=po).prefetch_related("lines").first()

        # Partial return: only 2 of the 5 units.
        line = [l for l in ret.lines if l.quantity][0]
        await line.update(quantity=2)

        await ret.action_confirm()

        ret = await PurchaseReturn.filter(id=ret.id).first()
        self.assertEqual(ret.state, "Done")
        self.assertIsNotNone(ret.debit_note_id)

        FinancialDocument = get_model("FinancialDocument")
        debit_note = await FinancialDocument.filter(id=ret.debit_note_id).prefetch_related("lines").first()
        self.assertEqual(debit_note.type, "Debit Note")
        dn_product_lines = [l for l in debit_note.lines if l.display_type == "Product"]
        self.assertEqual(len(dn_product_lines), 1)
        self.assertEqual(dn_product_lines[0].quantity, 2)
        self.assertEqual(dn_product_lines[0].unit_price, 50.0)

    async def test_cannot_return_unconfirmed_order(self):
        if not self.variant:
            self.skipTest("product variant fixture not found")
        PurchaseOrder = get_model("PurchaseOrder")
        po = await PurchaseOrder.create(vendor=self.vendor.id, currency=self.currency.id, date=date.today())
        with self.assertRaises(UserError):
            await po.action_create_return()
