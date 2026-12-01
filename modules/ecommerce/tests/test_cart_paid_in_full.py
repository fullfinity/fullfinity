# SPDX-License-Identifier: Apache-2.0
"""A webshop cart is confirmed only by payment of its CURRENT total.

A cart has no other way to be accepted — no signature, no salesperson — so the payment is
the acceptance. Capture used to confirm whatever order the transaction named, so:
- a guest started checkout at 10, grew the basket to 1,000 through the cart API (the cart
  stays an open Quote), paid the 10, and had the 1,000 order confirmed — delivery and
  procurement included;
- a signed-in shopper paid one cent against their own cart through the generic payment
  route and had it confirmed.

`SaleOrder.amount_payment_must_cover` is the one answer: 0 for a quote (it may be accepted
by signature, or part-paid), the current total for a cart. Capture compares every captured
payment on the order against it, and starting a part payment on a cart is refused.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k test_cart_paid_in_full
"""
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestCartPaidInFull(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").filter().first()
        cls.usd = (await get_model("Currency").filter(name="USD").first()
                   or await get_model("Currency").filter().first())
        cls.customer = (await get_model("Contact").create(
            name="Cart Payer", is_customer=True, company=cls.company.id))[0]
        product = (await get_model("Product").create(name="Cart Widget", sale_price=10.0))[0]
        await product.fetch_related("variants")
        cls.variant = product.variants[0]
        cls.gateway = (await get_model("Integration").create(
            name="Cart Test Gateway",
            integration_category="Online Payment",
            provides=await get_model("Integration").provides_commands("payments"),
            enabled=True,
        ))[0]
        await cls.gateway.update(
            integration_mode="Test", payment_integration_type="Redirect",
            payment_display_name="Cart Test Gateway",
        )

    async def _order(self, *, is_cart, quantity=1):
        SaleOrder = get_model("SaleOrder")
        vals = dict(contact=self.customer.id, company=self.company.id, currency=self.usd.id,
                    date=date.today())
        if is_cart:
            vals.update(origin="Ecommerce", is_cart=True)
        order = (await SaleOrder.create([vals]))[0]
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Cart line",
            product_variant=self.variant.id, quantity=quantity, unit_price=10.0,
        )
        return await SaleOrder.filter(id=order.id).first()

    async def _capture(self, order, amount):
        txn = (await get_model("PaymentTransaction").create(
            integration=self.gateway.id, document_model="SaleOrder", document_id=order.id,
            amount=amount, currency=self.usd.id, contact=self.customer.id,
            company=self.company.id, state="Captured",
        ))[0]
        await txn._confirm_sale_order()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def test_a_cart_paid_in_full_is_confirmed(self):
        cart = await self._order(is_cart=True)
        cart = await self._capture(cart, float(cart.total))
        self.assertEqual(cart.state, "Confirmed")

    async def test_a_cart_that_grew_after_checkout_is_not_confirmed_by_the_old_amount(self):
        cart = await self._order(is_cart=True)
        paid_at_checkout = float(cart.total)
        # The basket grows after the transaction was created.
        await get_model("SaleOrderLine").create(
            order=cart.id, display_type="Product", description="Added later",
            product_variant=self.variant.id, quantity=99, unit_price=10.0,
        )
        cart = await self._capture(cart, paid_at_checkout)

        self.assertIn(
            cart.state, ("Quote", "Sent"),
            "a 1,000 cart was confirmed for the 10 paid when checkout started",
        )
        notes = await get_model("Message").filter(
            model="SaleOrder", document=cart.id, message_type="Note").all()
        self.assertTrue(
            any("not confirmed" in (n.content or "") for n in notes),
            "the short payment must be visible on the order, not just withheld",
        )

    async def test_a_part_payment_cannot_be_started_on_a_cart(self):
        from fullfinity.modules.online_payment.routes.payment import OnlinePaymentController

        cart = await self._order(is_cart=True, quantity=10)
        with self.assertRaises(UserError):
            await OnlinePaymentController()._initiate_document_payment(
                "SaleOrder", cart, {"integration_id": self.gateway.id, "amount": "0.01"})

    async def test_a_quote_is_still_confirmed_by_a_part_payment(self):
        quote = await self._order(is_cart=False, quantity=10)
        quote = await self._capture(quote, 10.0)
        self.assertEqual(quote.state, "Confirmed", "Accept & Pay of part of a quote stopped confirming it")
