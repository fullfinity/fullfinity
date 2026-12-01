# SPDX-License-Identifier: Apache-2.0
"""Bridge: coupons, gift cards and loyalty on the storefront cart.

Base ecommerce serializes no coupon data and exposes no coupon endpoints; this
bridge fills the `_cart_extra` seam so checkout can render a balance, and adds
the redemption paths that previously existed only at POS.

The controller is instantiated directly (not subclassed) so the route-registering
metaclass doesn't run — the same approach the storefront identity tests use. The
route bodies are thin wrappers; the logic worth pinning is the cart payload and
the loyalty balance it reports, because a wrong number here is money the shopper
either loses or gets for free.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce_promotions
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PromotionsCartTestBase(TestCase):
    def _controller(self):
        from fullfinity.modules.ecommerce_promotions.routes.cart_api_promotions import (
            EcommerceCartPromotionsController,
        )

        return EcommerceCartPromotionsController()

    async def setUp(self):
        self.SaleOrder = get_model("SaleOrder")
        self.Contact = get_model("Contact")
        self.Currency = get_model("Currency")
        self.Company = get_model("Company")
        self.LoyaltyCard = get_model("LoyaltyCard")
        self.LoyaltyProgram = get_model("LoyaltyProgram")

        self.company = await self.Company.filter().first()
        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.contact = (await self.Contact.create(name="Loyal Shopper"))[0]

    async def _cart(self, contact=None):
        order = (await self.SaleOrder.create(
            contact=(contact or self.contact).id,
            currency=self.currency.id, company=self.company.id,
        ))[0]
        return await self.SaleOrder.filter(id=order.id).first()

    async def _program(self, **vals):
        vals.setdefault("name", "Store Rewards")
        vals.setdefault("company", self.company.id)
        # A company runs at most ONE active loyalty programme, and this database ships one.
        # Stand down whatever is active before creating this test's own.
        for existing in await self.LoyaltyProgram.filter(company=vals["company"], active=True).all():
            await existing.update(active=False)
        return (await self.LoyaltyProgram.create(**vals))[0]

    async def _card(self, program, points=0.0, contact=None, active=True):
        """`points` is computed from the card's transactions, so a balance is
        earned rather than written."""
        card = (await self.LoyaltyCard.create(
            contact=(contact or self.contact).id, program=program.id, active=active,
        ))[0]
        if points:
            await card.earn(points, reference="test fixture")
        return await self.LoyaltyCard.filter(id=card.id).first()


class TestCartPayload(PromotionsCartTestBase):
    async def test_a_plain_cart_reports_empty_promotion_fields(self):
        """Checkout renders off these keys — a missing key is a broken page, and
        a wrong default silently shows a discount that does not exist."""
        cart = await self._cart()
        extra = await self._controller()._cart_extra(cart)

        self.assertIsNone(extra["coupon_code"])
        self.assertEqual(extra["coupon_discount"], 0.0)
        self.assertEqual(extra["gift_card_amount"], 0.0)
        self.assertEqual(extra["gift_cards"], [])
        self.assertIsNone(extra["loyalty"])

    async def test_the_payload_always_carries_every_key(self):
        cart = await self._cart()
        extra = await self._controller()._cart_extra(cart)
        for key in ("coupon_code", "coupon_discount", "gift_card_amount",
                    "amount_due", "gift_cards", "loyalty"):
            self.assertIn(key, extra)

    async def test_amounts_are_plain_numbers(self):
        """The payload is serialized straight to JSON, so a Decimal or a record
        here is a 500 on the checkout page."""
        cart = await self._cart()
        extra = await self._controller()._cart_extra(cart)
        self.assertIsInstance(extra["coupon_discount"], float)
        self.assertIsInstance(extra["gift_card_amount"], float)
        self.assertIsInstance(extra["amount_due"], float)

    async def test_a_guest_cart_reports_no_loyalty(self):
        """No contact, no card — and no crash resolving one."""
        order = (await self.SaleOrder.create(
            contact=self.contact.id, currency=self.currency.id, company=self.company.id,
        ))[0]
        cart = await self.SaleOrder.filter(id=order.id).first()
        extra = await self._controller()._cart_extra(cart)
        self.assertIsNone(extra["loyalty"])


class TestLoyaltyBalance(PromotionsCartTestBase):
    async def test_no_contact_has_no_balance(self):
        self.assertIsNone(await self._controller()._loyalty_for_contact(None))

    async def test_a_contact_without_a_card_has_no_balance(self):
        stranger = (await self.Contact.create(name="First Time Buyer"))[0]
        self.assertIsNone(await self._controller()._loyalty_for_contact(stranger))

    async def test_a_card_reports_points_and_their_cash_value(self):
        """Points are meaningless to a shopper; the converted value is what they
        decide on, so both have to come back."""
        program = await self._program(points_per_unit=1.0, currency_per_point=0.1)
        await self._card(program, points=250.0)

        loyalty = await self._controller()._loyalty_for_contact(self.contact, self.company.id)

        self.assertIsNotNone(loyalty)
        self.assertEqual(loyalty["points"], 250.0)
        self.assertEqual(loyalty["value"], 25.0, "250 points at 0.10 each")

    async def test_the_minimum_redemption_threshold_is_surfaced(self):
        """The storefront needs it to disable the button rather than let the
        shopper submit and be rejected."""
        program = await self._program(min_redeem_points=100.0)
        await self._card(program, points=50.0)

        loyalty = await self._controller()._loyalty_for_contact(self.contact, self.company.id)
        self.assertEqual(loyalty["min_redeem_points"], 100.0)

    async def test_an_inactive_card_is_not_reported(self):
        program = await self._program()
        await self._card(program, points=500.0, active=False)
        self.assertIsNone(await self._controller()._loyalty_for_contact(self.contact, self.company.id))

    async def test_a_zero_balance_card_still_reports(self):
        """Distinct from having no card at all — the shopper should see their
        balance is zero rather than no loyalty section."""
        program = await self._program()
        await self._card(program, points=0.0)

        loyalty = await self._controller()._loyalty_for_contact(self.contact, self.company.id)
        self.assertIsNotNone(loyalty)
        self.assertEqual(loyalty["points"], 0.0)

    async def test_another_contacts_card_is_not_reported(self):
        program = await self._program()
        other = (await self.Contact.create(name="Someone Else"))[0]
        await self._card(program, points=999.0, contact=other)

        self.assertIsNone(await self._controller()._loyalty_for_contact(self.contact, self.company.id))

    async def test_the_card_id_is_returned_for_redemption(self):
        program = await self._program()
        card = await self._card(program, points=100.0)

        loyalty = await self._controller()._loyalty_for_contact(self.contact, self.company.id)
        self.assertEqual(loyalty["card_id"], card.id)


class _JsonReq:
    def __init__(self, body):
        self._body = body

    async def json(self):
        return self._body


class TestLoyaltyRedemptionIsExact(PromotionsCartTestBase):
    """Redeeming points mints store credit, so the number debited and the number valued must be
    the same number, a non-number must never reach the ledger, and the card must be the one on
    this company's programme. Each was broken: NaN passed every check, 0.004 points debited 0
    and still credited, and the card was the contact's first card on ANY programme."""

    async def _redeem(self, cart, points):
        from unittest.mock import patch
        import json as _json

        ctrl = self._controller()

        async def _get_cart(request):
            return cart, None

        async def _cart_to_json(c):
            return {"ok": True}

        async def _apply(self_, code):
            return None

        ctrl._get_cart = _get_cart
        ctrl._cart_to_json = _cart_to_json
        with patch.object(self.SaleOrder, "action_apply_coupon", _apply):
            resp = await ctrl.cart_redeem_loyalty(_JsonReq({"points": points}))
        return resp.status_code, _json.loads(resp.body)

    async def _loyalty_credits(self):
        return await get_model("GiftCard").filter(recipient=self.contact.id, code__startswith="LOY-").all()

    async def _balance(self, card):
        return (await self.LoyaltyCard.filter(id=card.id).first()).points

    async def test_nan_points_are_refused_and_touch_nothing(self):
        program = await self._program(currency_per_point=1.0)
        card = await self._card(program, points=50.0)
        cart = await self._cart()
        for bad in ("nan", "NaN", "inf", "-inf"):
            status, _ = await self._redeem(cart, bad)
            self.assertEqual(status, 400, bad)
        self.assertEqual(await self._balance(card), 50.0)
        self.assertEqual(await self._loyalty_credits(), [])

    async def test_a_sub_step_amount_cannot_mint_credit_for_free(self):
        program = await self._program(currency_per_point=5.0)
        card = await self._card(program, points=50.0)
        cart = await self._cart()
        status, _ = await self._redeem(cart, 0.004)   # value_of(0.004) = 0.02, debit rounds to 0
        self.assertEqual(status, 400)
        self.assertEqual(await self._balance(card), 50.0)
        self.assertEqual(await self._loyalty_credits(), [])

    async def test_the_credit_is_the_value_of_exactly_what_was_debited(self):
        program = await self._program(currency_per_point=3.0)
        card = await self._card(program, points=50.0)
        cart = await self._cart()
        status, _ = await self._redeem(cart, 1.234)
        self.assertEqual(status, 200)
        debited = 50.0 - await self._balance(card)
        credits = await self._loyalty_credits()
        self.assertEqual(len(credits), 1)
        self.assertAlmostEqual(debited, 1.23, places=6)
        self.assertAlmostEqual(credits[0].initial_balance, program.value_of(debited), places=6)

    async def test_the_card_is_the_one_on_this_companys_programme(self):
        # An archived predecessor programme holds a fat card; the live programme's card is empty.
        old = await self._program(name="Last Season", currency_per_point=1.0)
        await self._card(old, points=1000.0)
        live = await self._program(name="This Season", currency_per_point=1.0)
        await self._card(live, points=0.0)
        cart = await self._cart()
        status, _ = await self._redeem(cart, 100)
        self.assertEqual(status, 400)
        self.assertEqual(await self._loyalty_credits(), [])
