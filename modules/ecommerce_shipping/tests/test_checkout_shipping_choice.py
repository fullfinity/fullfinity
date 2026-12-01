# SPDX-License-Identifier: Apache-2.0
"""The delivery method belongs to the CART, not to a radio button.

Two failures shipped together here, and they compound: choosing a method only changed
component state, so the order summary kept quoting the previous method's price; and the
form always opened on the first method in the list, so a buyer who had chosen Standard
Shipping came back to a page claiming Store Pickup while the summary beside it still
charged for Standard. What the buyer reads and what the server charges must be one thing.

Run: ./fullfinity-server -c config.yaml test --module ecommerce_shipping
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestCheckoutShippingChoice(TestCase):
    async def setUp(self):
        Currency = get_model("Currency")
        Website = get_model("Website")
        self.currency = await Currency.filter(name="USD").first()
        self.website = await Website.filter().order_by("id ASC").first()

    async def _cart(self, session_id):
        SaleOrder = get_model("SaleOrder")
        return await SaleOrder.get_or_create_cart(session_id=session_id, website=self.website)

    async def _method(self, name, price):
        """A shipping method needs a product — the charge lands on the order as a line."""
        ShippingMethod = get_model("ShippingMethod")
        Product = get_model("Product")
        product = (await Product.create(
            name=f"{name} Delivery", track_inventory=False, sale_allowed=True,
        ))[0]
        method = await ShippingMethod.create(
            name=name, product=product.id, delivery_type="Fixed Price",
            fixed_price=price, active=True,
        )
        return method[0]

    async def test_a_cart_reports_the_method_it_carries(self):
        SaleOrder = get_model("SaleOrder")
        ShippingMethod = get_model("ShippingMethod")

        cart = await self._cart("ship-choice-001")
        self.assertIsNone(
            await cart.ecom_selected_shipping_id(),
            "a fresh cart carries no method — checkout must not claim one",
        )

        method = await ShippingMethod.filter(active=True).order_by("id ASC").first()
        if not method:
            method = await self._method("Test Courier", 7.5)

        await cart.ecom_apply_shipping(method.id)
        cart = await SaleOrder.filter(id=cart.id).first()

        self.assertEqual(
            await cart.ecom_selected_shipping_id(),
            method.id,
            "checkout would open on the first method in the list instead of the buyer's own",
        )

    async def test_applying_a_method_reprices_the_cart(self):
        """The summary is rendered from the cart the server returns, so applying has to
        change the cart itself — that is what makes the totals live."""
        SaleOrder = get_model("SaleOrder")
        ShippingMethod = get_model("ShippingMethod")

        cart = await self._cart("ship-choice-002")
        method = await self._method("Priced Courier", 12.0)

        price = await cart.ecom_apply_shipping(method.id)
        self.assertAlmostEqual(float(price or 0), 12.0, places=2)

        cart = await SaleOrder.filter(id=cart.id).prefetch_related("lines").first()
        shipping_lines = [l for l in (cart.lines or []) if l.is_shipping_line]
        self.assertEqual(len(shipping_lines), 1)
        self.assertAlmostEqual(float(shipping_lines[0].unit_price), 12.0, places=2)

    async def test_switching_method_replaces_the_line_rather_than_adding_one(self):
        SaleOrder = get_model("SaleOrder")
        ShippingMethod = get_model("ShippingMethod")

        cart = await self._cart("ship-choice-003")
        cheap = await self._method("Cheap Post", 5.0)
        express = await self._method("Express Post", 30.0)

        await cart.ecom_apply_shipping(cheap.id)
        await cart.ecom_apply_shipping(express.id)

        cart = await SaleOrder.filter(id=cart.id).prefetch_related("lines").first()
        shipping_lines = [l for l in (cart.lines or []) if l.is_shipping_line]
        self.assertEqual(len(shipping_lines), 1, "switching method left the old charge on the order")
        self.assertAlmostEqual(float(shipping_lines[0].unit_price), 30.0, places=2)
        self.assertEqual(await cart.ecom_selected_shipping_id(), express.id)

    async def test_an_unknown_method_is_refused(self):
        cart = await self._cart("ship-choice-004")
        self.assertIsNone(await cart.ecom_apply_shipping(99999))
