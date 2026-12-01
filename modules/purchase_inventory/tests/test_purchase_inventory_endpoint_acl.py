# SPDX-License-Identifier: Apache-2.0
"""
Endpoint access-control test for purchase_inventory — the confirm->receive flow through the
REAL /api/execute endpoint as a PURCHASE user.

A purchasing user has no inventory ACL, yet confirming a PO must still create the inbound
receipt Transfer. Proves (a) run-as-user didn't break PO confirmation, and (b) the receipt
cascade's elevate() (in action_confirm) works — without it, this confirm would 403.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import execute_method


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestPurchaseConfirmReceiptEndpointACL(TestCase):
    async def test_purchase_user_confirm_creates_receipt(self):
        Product = get_model("Product")
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Contact = get_model("Contact")
        Transfer = get_model("Transfer")

        product = await Product.create(name="ACL Recv Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")
        vendor = await Contact.create(name="ACL Vendor")

        # Materialize the purchase-user role, then stage a PO OWNED by them (own-orders rule).
        async with self.act_as_role("purchase_user_group") as pu:
            uid = pu.id
        order = await PurchaseOrder.create(vendor=vendor.id, user=uid)
        await PurchaseOrderLine.create(
            order=order.id, display_type="Product", description="L",
            product_variant=variant.id, quantity=5, unit_price=10.0,
        )
        order_name = order.name

        # The purchaser confirms their own PO through the real endpoint. No inventory ACL, but
        # the receipt cascade elevates — so confirm must create the inbound Transfer.
        async with self.act_as_role("purchase_user_group"):
            await execute_method(
                "PurchaseOrder", "action_confirm", request=_Req({"ids": [order.id], "request_body": {}})
            )

        transfers = await Transfer.filter(origin=order_name).all()
        self.assertGreaterEqual(len(transfers), 1, "confirming as a purchase user must still create the receipt")
