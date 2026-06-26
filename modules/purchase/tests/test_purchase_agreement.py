"""Blanket purchase agreements generate POs at the agreed prices."""

from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPurchaseAgreement(TestCase):
    async def _setup(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        vendor = await Contact.create(name="Agreement Vendor", is_vendor=True)
        product = await Product.create(name="Agreement Widget", product_type="Service")
        variant = await ProductVariant.filter(product=product.id).first()
        return vendor, variant

    async def test_create_order_uses_agreed_price(self):
        PurchaseAgreement = get_model("PurchaseAgreement")
        PurchaseAgreementLine = get_model("PurchaseAgreementLine")
        PurchaseOrder = get_model("PurchaseOrder")

        vendor, variant = await self._setup()
        agreement = await PurchaseAgreement.create(
            name="BO-2026-STEEL",
            vendor=vendor,
            date_start=date.today(),
        )
        await PurchaseAgreementLine.create(
            agreement=agreement,
            product_variant=variant,
            quantity=100,
            unit_price=7.5,
        )

        # Must be confirmed before generating orders.
        with self.assertRaises(UserError):
            await agreement.action_create_order()

        await agreement.action_confirm()
        order = await agreement.action_create_order()

        self.assertIsNotNone(order.id)
        await order.fetch_related("lines", "agreement")
        self.assertEqual(order.agreement.id, agreement.id)
        self.assertEqual(len(order.lines), 1)
        self.assertEqual(order.lines[0].quantity, 100)
        self.assertEqual(order.lines[0].unit_price, 7.5)  # agreed price carried over

        # order_count reflects the generated order
        agreement = await PurchaseAgreement.filter(id=agreement.id).first()
        await agreement.compute_order_count()
        self.assertEqual(agreement.order_count, 1)

    async def test_create_order_requires_lines(self):
        PurchaseAgreement = get_model("PurchaseAgreement")
        vendor, _ = await self._setup()
        agreement = await PurchaseAgreement.create(name="BO-EMPTY", vendor=vendor)
        await agreement.action_confirm()
        with self.assertRaises(UserError):
            await agreement.action_create_order()
