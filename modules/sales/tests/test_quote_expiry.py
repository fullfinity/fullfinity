# SPDX-License-Identifier: Apache-2.0
"""An expired quote can no longer be accepted online.

Nothing checked the Expiration date: a customer could open a quote in the portal months
after it lapsed and accept it at the old prices. The portal's signing route offers exactly
what the quote's portal view offers, so the view's Accept & Sign condition is the gate.
Staff can still confirm an expired quote from the back office.
"""

from datetime import date, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import elevate, get_model
from fullfinity.modules.portal.routes.portal import PortalController


class TestQuoteExpiry(TestCase):
    async def _quote(self, validity_date, state="Sent"):
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        customer = await Contact.create(name="Expiry Customer", is_customer=True)
        product = await Product.create(name="Expiry Widget", track_inventory=False, sale_price=10.0)
        variant = await ProductVariant.filter(product=product.id).first()
        order = await SaleOrder.create(contact=customer, validity_date=validity_date)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Widget",
            product_variant=variant, quantity=1, unit_price=10.0,
        )
        if state != "Quote":
            await order.update(state=state)
        return await SaleOrder.filter(id=order.id).first()

    async def _doc_config(self):
        # The sales module's OWN declaration of the quote page (uncomposed), so this pins
        # what sales offers whatever else is installed.
        with elevate():
            view = await get_model("UiView").filter(identifier="sale_order_portal_detail").first()
        return {"model": "SaleOrder", "detail_view": view}

    async def test_is_expired(self):
        lapsed = await self._quote(date.today() - timedelta(days=1))
        current = await self._quote(date.today())
        self.assertTrue(lapsed.is_expired)
        self.assertFalse(current.is_expired)

        await lapsed.update(state="Confirmed")
        lapsed = await get_model("SaleOrder").filter(id=lapsed.id).first()
        self.assertFalse(lapsed.is_expired, "a confirmed order is not an expired quote")

    async def test_portal_refuses_signing_an_expired_quote(self):
        controller = PortalController()
        doc_config = await self._doc_config()

        current = await self._quote(date.today() + timedelta(days=5))
        self.assertTrue(controller._signature_action_offered(doc_config, current, "action_confirm"))

        lapsed = await self._quote(date.today() - timedelta(days=1))
        self.assertFalse(
            controller._signature_action_offered(doc_config, lapsed, "action_confirm"),
            "the portal would let a customer accept a quote after its Expiration date",
        )

        # And the page as composed with whatever else is installed (the online-payment
        # bridge re-declares these buttons): no signing method is offered on it.
        documents = await controller._get_portal_documents()
        for config in documents.values():
            if config["model"] != "SaleOrder":
                continue
            for method in ("action_confirm", "action_accept_and_pay"):
                self.assertFalse(
                    controller._signature_action_offered(config, lapsed, method),
                    f"{method} is offered on an expired quote",
                )

    async def test_staff_can_still_confirm_an_expired_quote(self):
        lapsed = await self._quote(date.today() - timedelta(days=3))
        await lapsed.action_confirm()
        lapsed = await get_model("SaleOrder").filter(id=lapsed.id).first()
        self.assertEqual(lapsed.state, "Confirmed")
