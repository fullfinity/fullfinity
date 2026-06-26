"""Internal purchase requisitions convert to a PO.

The approval step itself is delegated to the generic approvals module (an
ApprovalRule with blocking_actions=['action_create_order']), so it isn't tested
here — this covers the requisition document + PO conversion.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPurchaseRequisition(TestCase):
    async def _setup(self):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        vendor = await Contact.create(name="Requisition Vendor", is_vendor=True)
        product = await Product.create(name="Requisition Widget", product_type="Service")
        variant = await ProductVariant.filter(product=product.id).first()
        return vendor, variant

    async def test_create_order_from_requisition(self):
        PurchaseRequisition = get_model("PurchaseRequisition")
        PurchaseRequisitionLine = get_model("PurchaseRequisitionLine")

        vendor, variant = await self._setup()
        req = await PurchaseRequisition.create(name="REQ-001", vendor=vendor)
        await PurchaseRequisitionLine.create(
            requisition=req,
            product_variant=variant,
            quantity=12,
            estimated_price=4.0,
        )

        order = await req.action_create_order()
        await order.fetch_related("lines")
        self.assertEqual(len(order.lines), 1)
        self.assertEqual(order.lines[0].quantity, 12)
        self.assertEqual(order.lines[0].unit_price, 4.0)

        req = await PurchaseRequisition.filter(id=req.id).first()
        self.assertEqual(req.state, "Done")
        await req.fetch_related("purchase_order")
        self.assertEqual(req.purchase_order.id, order.id)

    async def test_create_order_requires_vendor(self):
        PurchaseRequisition = get_model("PurchaseRequisition")
        PurchaseRequisitionLine = get_model("PurchaseRequisitionLine")
        _, variant = await self._setup()
        req = await PurchaseRequisition.create(name="REQ-NOVENDOR")
        await PurchaseRequisitionLine.create(
            requisition=req,
            product_variant=variant,
            quantity=1,
        )
        with self.assertRaises(UserError):
            await req.action_create_order()

    async def test_create_order_requires_lines(self):
        PurchaseRequisition = get_model("PurchaseRequisition")
        vendor, _ = await self._setup()
        req = await PurchaseRequisition.create(name="REQ-EMPTY", vendor=vendor)
        with self.assertRaises(UserError):
            await req.action_create_order()
