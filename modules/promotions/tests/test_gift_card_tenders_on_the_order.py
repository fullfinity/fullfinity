# SPDX-License-Identifier: Apache-2.0
"""What paid part of an order is named by what it is.

Redeeming loyalty points mints a store-credit card and applies it like a gift card, so a
customer who only spent points read "Gift Cards −16.00" on their quote, under a table of
applied cards that looked like a second set of order lines. A card now says where it came
from (`GiftCard.source`), and the order's totals list each tender by name: "Gift Card
<code>", "Loyalty Points (30 pts)". Also the fixture for `migrations.backfill_gift_card_origin`
(ledger `data` id=26).

Run: ./fullfinity-server -c config.yaml test --module promotions -k gift_card_tenders
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

from fullfinity.modules.promotions.migrations import backfill_gift_card_origin
from fullfinity.modules.promotions.tests.test_loyalty import TestLoyaltyOnSalesOrders


class TestGiftCardTendersOnTheOrder(TestCase):
    # The loyalty-on-orders fixtures, borrowed rather than inherited (inheriting would run
    # that class's tests a second time).
    _setup = TestLoyaltyOnSalesOrders._setup
    _order = TestLoyaltyOnSalesOrders._order

    async def _card(self, amount=20.0, **vals):
        GiftCard = get_model("GiftCard")
        return await GiftCard.create(
            code=await GiftCard.generate_unique_code(prefix="GIFT-"),
            initial_balance=amount, state="Active", active=True, **vals,
        )

    async def test_a_card_made_by_hand_is_issued(self):
        card = await self._card()
        self.assertEqual(card.source, "Issued")

    async def test_points_spent_are_named_as_points_not_as_a_gift_card(self):
        program, customer, variant = await self._setup(currency_per_point=0.5)
        card = await get_model("LoyaltyCard").for_contact(customer, program)
        await card.earn(40.0)
        order = await self._order(customer, variant, qty=1)
        credit = await order.redeem_loyalty_points(30)
        self.assertEqual(credit.source, "Loyalty Redemption")
        self.assertEqual(credit.redeemed_points, 30.0)

        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(
            [(row["name"], row["amount"]) for row in order.tender_breakdown],
            [("Loyalty Points (30 pts)", -15.0)],
        )

    async def test_each_card_is_its_own_row_and_can_be_taken_off(self):
        _program, customer, variant = await self._setup()
        order = await self._order(customer, variant, qty=1)
        gift = await self._card(amount=20.0, currency=order.currency_id)
        await order.action_apply_coupon(gift.code)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(
            [(row["name"], row["amount"]) for row in order.tender_breakdown],
            [(f"Gift Card {gift.code}", -20.0)],
        )

        result = await order.action_remove_gift_card_wizard()
        self.assertEqual(result["model"], "RemoveGiftCardWizard")
        self.assertEqual(result["ctx"]["default_gift_card"], gift.id)
        wizard = await get_model("RemoveGiftCardWizard").new({"order": order.id, "gift_card": gift.id})
        await wizard.action_confirm()
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertEqual(order.tender_breakdown, [])
        self.assertEqual(order.gift_card_amount, 0.0)

    async def test_the_backfill_names_cards_made_before_the_origin_existed(self):
        GiftCard = get_model("GiftCard")
        minted = await GiftCard.create(
            code=f"LOY-{uuid.uuid4().hex[:8].upper()}", initial_balance=5.0, state="Active", active=True,
        )
        hand = await self._card(amount=5.0)
        await GiftCard.flush("GiftCard")
        await self.env.conn.execute(
            "UPDATE giftcard SET source = 'Issued' WHERE id = ANY($1::int[])", [minted.id, hand.id]
        )
        await backfill_gift_card_origin(self.env)
        await backfill_gift_card_origin(self.env)  # idempotent
        rows = {r["id"]: r["source"] for r in await self.env.conn.fetch(
            "SELECT id, source FROM giftcard WHERE id = ANY($1::int[])", [minted.id, hand.id])}
        self.assertEqual(rows, {minted.id: "Loyalty Redemption", hand.id: "Issued"})
