# SPDX-License-Identifier: Apache-2.0
"""The freeze on an issued gift card and a cancelled promotion (`_controlled_edits`).

Run as a REAL role — the harness's ambient elevate() bypasses the freeze — so each check
fires the way it does for a user on the form. Each model gets both halves: a genuine edit of
a frozen field is refused, and every workflow step that writes on an already-frozen record
still goes through.
"""

import uuid

from fullfinity.engine.base import UserError, get_model

from fullfinity.modules.sales.tests.test_sales import SalesTestBase


class TestGiftCardControlledEdits(SalesTestBase):
    async def _card(self, balance=50.0):
        return (await get_model("GiftCard").create(
            code=f"GCL-{uuid.uuid4().hex[:8]}",
            initial_balance=balance,
            currency=self.usd.id,
            state="Active",
            company=self.company_a,
        ))[0]

    async def _deplete(self, card):
        await get_model("GiftCardTransaction").create(
            gift_card=card.id, transaction_type="Usage", amount=-card.initial_balance,
            company=self.company_a.id,
        )
        card = await get_model("GiftCard").filter(id=card.id).first()
        self.assertEqual(card.state, "Depleted")
        return card

    async def test_value_of_an_issued_card_is_refused(self):
        card = await self._card()
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            with self.assertRaises(UserError):
                await get_model("GiftCard").update([card], initial_balance=500.0)
            with self.assertRaises(UserError):
                await get_model("GiftCard").update([card], code="FREE-MONEY")
            with self.assertRaises(UserError):
                await card.delete()

    async def test_holder_and_expiry_stay_editable(self):
        card = await self._card()
        recipient = (await get_model("Contact").create(name="Gift Recipient"))[0]
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            await get_model("GiftCard").update(
                [card], recipient=recipient.id, recipient_email="gift@example.com",
                recipient_message="Enjoy", name="Birthday card",
            )
        card = await get_model("GiftCard").filter(id=card.id).first()
        self.assertEqual(card.recipient_id, recipient.id)

    async def test_spend_reload_and_void_still_work_on_a_live_card(self):
        GiftCard = get_model("GiftCard")
        card = await self._card(balance=20.0)
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            # Spending it all moves Active -> Depleted on a frozen card.
            await card.use_balance(20.0)
            card = await GiftCard.filter(id=card.id).first()
            self.assertEqual(card.state, "Depleted")
            # A refund puts it back to Active.
            await card.restore_balance(5.0)
            card = await GiftCard.filter(id=card.id).first()
            self.assertEqual(card.state, "Active")
        card = await self._deplete(await self._card(balance=10.0))
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            await GiftCard.reload_balance([card], amount=25.0)
            card = await GiftCard.filter(id=card.id).first()
            self.assertEqual(card.state, "Active")
            await GiftCard.action_cancel([card])
        card = await GiftCard.filter(id=card.id).first()
        self.assertEqual(card.state, "Cancelled")

    async def test_draft_card_is_not_frozen(self):
        card = (await get_model("GiftCard").create(
            code=f"GCD-{uuid.uuid4().hex[:8]}", initial_balance=10.0, currency=self.usd.id,
            state="Draft", company=self.company_a,
        ))[0]
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            await get_model("GiftCard").update([card], initial_balance=15.0)
            await get_model("GiftCard").action_activate([card])
        card = await get_model("GiftCard").filter(id=card.id).first()
        self.assertEqual(card.state, "Active")
        self.assertAlmostEqual(card.initial_balance, 15.0, places=2)


class TestPromotionControlledEdits(SalesTestBase):
    async def _promotion(self, state="Active"):
        return (await get_model("Promotion").create(
            code=f"PL-{uuid.uuid4().hex[:8]}",
            discount_type="Percentage",
            discount_percentage=10.0,
            state=state,
            company=self.company_a,
        ))[0]

    async def test_cancelled_promotion_is_frozen(self):
        Promotion = get_model("Promotion")
        promotion = await self._promotion()
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            await Promotion.action_cancel([promotion])
            promotion = await Promotion.filter(id=promotion.id).first()
            with self.assertRaises(UserError):
                await Promotion.update([promotion], discount_percentage=50.0)
            with self.assertRaises(UserError):
                await promotion.delete()
            # Archiving a cancelled promotion is still allowed.
            await Promotion.update([promotion], active=False)
        promotion = await Promotion.filter(id=promotion.id).include_archived().first()
        self.assertFalse(promotion.active)
        self.assertEqual(promotion.state, "Cancelled")

    async def test_live_and_expired_promotions_stay_editable(self):
        Promotion = get_model("Promotion")
        promotion = await self._promotion()
        async with self.act_as_role("sales_manager_group"):
            type(self).env.active_company_ids = frozenset({self.company_a.id})
            await Promotion.update([promotion], discount_percentage=15.0)
            await Promotion.update([promotion], state="Expired")
            # An expired offer is revived with new figures in one save.
            await Promotion.update([promotion], state="Active", discount_percentage=12.0)
        promotion = await Promotion.filter(id=promotion.id).first()
        self.assertAlmostEqual(promotion.discount_percentage, 12.0, places=2)
