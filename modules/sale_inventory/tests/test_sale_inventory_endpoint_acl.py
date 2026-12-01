# SPDX-License-Identifier: Apache-2.0
"""
Endpoint access-control test for sale_inventory — the core confirm->deliver flow through the
REAL /api/execute endpoint as a SALES user.

A salesperson has no inventory ACL, yet confirming an order must still create the outbound
delivery Transfer. This proves (a) the run-as-user cutover didn't break the flagship flow, and
(b) the delivery-creation cascade's narrow elevate() (in action_confirm) is doing its job —
without it, this confirm would 403 for a real sales_user.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.api.api import execute_method


class _Req:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestSaleConfirmDeliveryEndpointACL(TestCase):
    async def test_sales_user_confirm_creates_delivery(self):
        Product = get_model("Product")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")
        Transfer = get_model("Transfer")

        # Fixtures staged elevated (creating a full order touches config models like Warehouse
        # that are a /api/create concern, not the /api/execute action under test here).
        product = await Product.create(name="ACL Widget", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not variant:
            self.skipTest("product variant not found")
        currency = await Currency.filter().first()
        pricelist = await Pricelist.filter(active=True).first()
        if not pricelist:
            pricelist = await Pricelist.create(name="Default", currency=currency)
        contact = await Contact.create(name="ACL Delivery Customer")

        # Materialize the sales-user role, then stage an order OWNED by them so the own-orders
        # record rule (Q(user=uid)) lets them read it at confirm time.
        async with self.act_as_role("sales_user_group") as sales_user:
            uid = sales_user.id
        order = await SaleOrder.create(contact=contact.id, pricelist=pricelist.id, user=uid)
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="L",
            product_variant=variant.id, quantity=5, unit_price=10.0,
        )
        order_name = order.name

        # The salesperson confirms their own order through the real endpoint. No inventory ACL,
        # but the delivery cascade elevates — so confirm must create the outbound Transfer.
        async with self.act_as_role("sales_user_group"):
            await execute_method(
                "SaleOrder", "action_confirm", request=_Req({"ids": [order.id], "request_body": {}})
            )

        transfers = await Transfer.filter(origin=order_name).all()
        self.assertGreaterEqual(len(transfers), 1, "confirming as a sales user must still create the delivery")
