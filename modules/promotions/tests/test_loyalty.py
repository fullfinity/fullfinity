# SPDX-License-Identifier: Apache-2.0
"""Loyalty points primitive — earn, redeem, balance, and conversions."""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError, ValidationError


async def clear_active_programmes(env):
    """Free the company's single programme slot, and return its company id.

    A company runs at most ONE active loyalty programme, and this database ships one
    ('Rewards Club'). A test that needs specific points rates has to create its own, so it
    first stands the shipped one down. Reads the company WITHOUT creating a programme —
    creating one to discover the id would hit the very guard this respects.
    """
    from fullfinity.engine.base import get_user_company

    company = await get_user_company(env.user)
    for existing in await get_model("LoyaltyProgram").filter(company=company.id, active=True).all():
        await existing.update(active=False)
    return company.id


class TestLoyalty(TestCase):
    async def _program(self, points_per_unit=1.0, currency_per_point=0.01):
        u = uuid.uuid4().hex[:6]
        company_id = await clear_active_programmes(self.env)
        return await get_model("LoyaltyProgram").create(
            name=f"Rewards {u}",
            company=company_id,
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


class TestLoyaltyProgramResolution(TestCase):
    """One programme per company, and one resolver every channel calls.

    Loyalty is a relationship between a customer and a BUSINESS. It used to be resolved per
    channel — the register read its own `loyalty_program`, the storefront took
    `LoyaltyCard.filter(contact=…, active=True).first()` — so with a second programme a
    customer could earn in store and be shown a different balance online, or none. Both now
    go through `resolve_for_company`, and the constraint below is what gives that phrase a
    meaning instead of a race with row order.
    """

    async def _program(self, **vals):
        u = uuid.uuid4().hex[:6]
        return await get_model("LoyaltyProgram").create(name=f"Rewards {u}", **vals)

    async def _company_id(self):
        return await clear_active_programmes(self.env)

    async def test_resolves_the_companys_active_programme(self):
        cid = await self._company_id()
        program = await self._program(company=cid)
        resolved = await get_model("LoyaltyProgram").resolve_for_company(program.company_id)
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, program.id)

    async def test_resolves_to_nothing_when_the_company_runs_none(self):
        """Every caller treats None as 'loyalty is not offered' — it must not raise."""
        cid = await self._company_id()
        self.assertIsNone(await get_model("LoyaltyProgram").resolve_for_company(cid))
        self.assertIsNone(await get_model("LoyaltyProgram").resolve_for_company(None))

    async def test_a_second_active_programme_is_refused(self):
        """Without this, 'the company's programme' is whichever row sorts first."""
        first = await self._program(company=await self._company_id())
        with self.assertRaises(ValidationError):
            await self._program(company=first.company_id)

    async def test_an_archived_predecessor_is_allowed(self):
        """History is kept, and old cards keep resolving through their own `program` FK."""
        first = await self._program(company=await self._company_id())
        await first.update(active=False)
        second = await self._program(company=first.company_id)
        resolved = await get_model("LoyaltyProgram").resolve_for_company(first.company_id)
        self.assertEqual(resolved.id, second.id)

    async def test_editing_the_active_programme_does_not_trip_on_itself(self):
        """The guard excludes the record being written — otherwise a company could never
        change its own points rate again."""
        program = await self._program(company=await self._company_id(), points_per_unit=1.0)
        await program.update(points_per_unit=2.0)
        await program.update(active=True)          # re-asserting active is not a clash
        reread = await get_model("LoyaltyProgram").filter(id=program.id).first()
        self.assertAlmostEqual(float(reread.points_per_unit), 2.0, places=2)

    async def test_reactivating_a_predecessor_while_one_runs_is_refused(self):
        """The path that would otherwise reintroduce two active programmes quietly."""
        first = await self._program(company=await self._company_id())
        await first.update(active=False)
        await self._program(company=first.company_id)
        with self.assertRaises(ValidationError):
            await first.update(active=True)


class TestLoyaltyOnSalesOrders(TestCase):
    """Sales orders — keyed in the back office or placed online — earn and spend points.

    Points used to be earned only at the POS: a customer buying the same goods on a sales
    order or in the online store earned nothing, though the program was presented as
    running across every channel.
    """

    async def _setup(self, points_per_unit=1.0, currency_per_point=0.5):
        company_id = await clear_active_programmes(self.env)
        program = await get_model("LoyaltyProgram").create(
            name=f"Orders {uuid.uuid4().hex[:6]}",
            company=company_id,
            points_per_unit=points_per_unit,
            currency_per_point=currency_per_point,
        )
        customer = await get_model("Contact").create(
            name=f"Loyal Buyer {uuid.uuid4().hex[:6]}", is_customer=True
        )
        product = await get_model("Product").create(
            name=f"Loyalty Widget {uuid.uuid4().hex[:6]}", track_inventory=False, sale_price=100.0
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return program, customer, variant

    async def _order(self, customer, variant, qty=2):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=customer.id)
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Widget",
            product_variant=variant.id, quantity=qty, unit_price=100.0, taxes=[],
        )
        return await SaleOrder.filter(id=order.id).first()

    async def _balance(self, customer, program):
        card = await get_model("LoyaltyCard").filter(contact=customer.id, program=program.id).first()
        return float(card.points) if card else 0.0

    async def test_confirming_earns_once_and_cancelling_takes_it_back(self):
        program, customer, variant = await self._setup()
        order = await self._order(customer, variant)
        await order.action_confirm()
        self.assertAlmostEqual(await self._balance(customer, program), 200.0, places=2)

        # Confirming the same order's points again (the seam re-run) earns nothing more.
        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order._settle_loyalty_points()
        self.assertAlmostEqual(await self._balance(customer, program), 200.0, places=2)

        order = await get_model("SaleOrder").filter(id=order.id).first()
        await order.action_cancel()
        self.assertAlmostEqual(await self._balance(customer, program), 0.0, places=2)

    async def test_points_are_spent_on_a_quote(self):
        program, customer, variant = await self._setup(currency_per_point=0.5)
        card = await get_model("LoyaltyCard").for_contact(customer, program)
        await card.earn(40.0)
        order = await self._order(customer, variant, qty=1)

        wizard = await get_model("RedeemLoyaltyWizard").new({"order": order.id, "points": 30.0})
        self.assertAlmostEqual(wizard.available_points, 40.0, places=2)
        await wizard.action_confirm()

        self.assertAlmostEqual(await self._balance(customer, program), 10.0, places=2)
        order = await get_model("SaleOrder").filter(id=order.id).first()
        self.assertAlmostEqual(order.gift_card_amount, 15.0, places=2)
        self.assertAlmostEqual(order.amount_due, order.total - 15.0, places=2)

    async def test_redeeming_more_than_the_balance_is_refused(self):
        program, customer, variant = await self._setup()
        card = await get_model("LoyaltyCard").for_contact(customer, program)
        await card.earn(5.0)
        order = await self._order(customer, variant, qty=1)
        with self.assertRaises(UserError):
            await order.redeem_loyalty_points(50)
        self.assertAlmostEqual(await self._balance(customer, program), 5.0, places=2)
