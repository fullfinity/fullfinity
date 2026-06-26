"""Loyalty points primitive — earn, redeem, balance, and conversions."""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestLoyalty(TestCase):
    async def _program(self, points_per_unit=1.0, currency_per_point=0.01):
        u = uuid.uuid4().hex[:6]
        return await get_model("LoyaltyProgram").create(
            name=f"Rewards {u}",
            points_per_unit=points_per_unit,
            currency_per_point=currency_per_point,
        )

    async def test_earn_redeem_balance(self):
        program = await self._program()
        contact = await get_model("Contact").create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(contact, program)
        self.assertIsNotNone(card.code)

        await card.earn(100.0, reference="sale-1")
        card = await LoyaltyCard.filter(id=card.id).first()
        self.assertAlmostEqual(float(card.points), 100.0, places=2)

        await card.redeem(30.0, reference="sale-2")
        card = await LoyaltyCard.filter(id=card.id).first()
        self.assertAlmostEqual(float(card.points), 70.0, places=2)

    async def test_redeem_beyond_balance_raises(self):
        program = await self._program()
        contact = await get_model("Contact").create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        card = await get_model("LoyaltyCard").for_contact(contact, program)
        await card.earn(20.0)
        with self.assertRaises(UserError):
            await card.redeem(50.0)

    async def test_conversions(self):
        program = await self._program(points_per_unit=2.0, currency_per_point=0.05)
        self.assertAlmostEqual(program.earned_for(100.0), 200.0, places=2)  # 100 * 2
        self.assertAlmostEqual(program.value_of(200.0), 10.0, places=2)  # 200 * 0.05
        self.assertAlmostEqual(program.points_for_value(10.0), 200.0, places=2)

    async def test_for_contact_is_idempotent(self):
        program = await self._program()
        contact = await get_model("Contact").create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        c1 = await LoyaltyCard.for_contact(contact, program)
        c2 = await LoyaltyCard.for_contact(contact, program)
        self.assertEqual(c1.id, c2.id)
