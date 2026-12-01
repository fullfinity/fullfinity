# SPDX-License-Identifier: Apache-2.0
"""A business customer's loyalty points belong to the business.

A person under a company earns on, and spends from, the company's one card (the commercial
entity — Contact.commercial_entity); a customer with no company holds their own. Points used
to accrue per person, so three Acme employees built three balances and none of them Acme's.
Also the fixture for the `data` ledger entry id=28, which moves existing cards over.
"""

import uuid

from fullfinity.engine.base import as_company, get_model, get_user_company, ValidationError
from fullfinity.engine.testing import TestCase

from fullfinity.modules.promotions.migrations import move_loyalty_cards_to_commercial_entity


class TestLoyaltyHeldByTheCommercialEntity(TestCase):
    async def setUp(self):
        company = await get_user_company(self.env.user)
        self.company_id = company.id
        for existing in await get_model("LoyaltyProgram").filter(company=company.id, active=True).all():
            await existing.update(active=False)
        u = uuid.uuid4().hex[:6]
        self.program = await get_model("LoyaltyProgram").create(
            name=f"Rewards {u}", company=company.id, points_per_unit=1.0, currency_per_point=0.5,
        )
        Contact = get_model("Contact")
        self.acme = await Contact.create(name=f"Acme {u}", entity_type="Company", is_customer=True)
        self.jane = await Contact.create(name="Jane", entity_type="Person", parent=self.acme.id)
        self.raj = await Contact.create(name="Raj", entity_type="Person", parent=self.acme.id)
        # Two levels down: a person under a person under the company still trades as it.
        self.intern = await Contact.create(name="Intern", entity_type="Person", parent=self.raj.id)
        self.solo = await Contact.create(name=f"Solo {u}", entity_type="Person", is_customer=True)
        product = await get_model("Product").create(
            name=f"Loyalty Widget {u}", track_inventory=False, sale_price=100.0
        )
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _order(self, contact, qty=1):
        SaleOrder = get_model("SaleOrder")
        order = await SaleOrder.create(contact=contact.id)
        await get_model("SaleOrderLine").create(
            order=order.id, display_type="Product", description="Widget",
            product_variant=self.variant.id, quantity=qty, unit_price=100.0, taxes=[],
        )
        return await SaleOrder.filter(id=order.id).first()

    async def _cards(self, contact):
        return await get_model("LoyaltyCard").filter(contact=contact.id, program=self.program.id).all()

    async def test_commercial_entity_is_the_top_of_the_tree(self):
        tops = await get_model("Contact").commercial_entity_ids(
            [self.acme.id, self.jane.id, self.intern.id, self.solo.id]
        )
        self.assertEqual(
            tops,
            {self.acme.id: self.acme.id, self.jane.id: self.acme.id,
             self.intern.id: self.acme.id, self.solo.id: self.solo.id},
        )

    async def test_colleagues_earn_on_the_company_card_and_any_of_them_spends_it(self):
        for person, qty in ((self.jane, 1), (self.raj, 2), (self.intern, 1)):
            await (await self._order(person, qty=qty)).action_confirm()

        self.assertEqual(await self._cards(self.jane), [])
        self.assertEqual(await self._cards(self.raj), [])
        [card] = await self._cards(self.acme)
        self.assertAlmostEqual(float(card.points), 400.0, places=2)
        # Who earned each movement is kept, so the company can see where the points came from.
        rows = await get_model("LoyaltyTransaction").filter(card=card.id).all()
        self.assertEqual(sorted(r.contact_id for r in rows), sorted([self.jane.id, self.raj.id, self.intern.id]))

        # Raj spends points Jane earned.
        quote = await self._order(self.raj)
        program, found = await quote.loyalty_balance()
        self.assertEqual(found.id, card.id)
        await quote.redeem_loyalty_points(100)
        card = await get_model("LoyaltyCard").filter(id=card.id).first()
        self.assertAlmostEqual(float(card.points), 300.0, places=2)
        spent = await get_model("LoyaltyTransaction").filter(card=card.id, type="Redeem").first()
        self.assertEqual(spent.contact_id, self.raj.id)

    async def test_a_customer_with_no_company_keeps_their_own_card(self):
        await (await self._order(self.solo)).action_confirm()
        [card] = await self._cards(self.solo)
        self.assertAlmostEqual(float(card.points), 100.0, places=2)

    async def test_a_card_cannot_be_given_to_a_person_under_a_company(self):
        LoyaltyCard = get_model("LoyaltyCard")
        with self.assertRaises(ValidationError):
            await LoyaltyCard.create(contact=self.jane.id, program=self.program.id)
        card = await LoyaltyCard.create(contact=self.solo.id, program=self.program.id)
        with self.assertRaises(ValidationError):
            await card.update(contact=self.jane.id)

    async def test_the_contact_shows_the_balance_it_can_spend(self):
        await (await self._order(self.jane, qty=3)).action_confirm()
        Contact = get_model("Contact")
        # The balance is on the programme of the company being acted for.
        with as_company(self.company_id):
            rows = await Contact.filter(id__in=[self.acme.id, self.raj.id, self.solo.id]).all()
            by_id = {row.id: row.loyalty_points for row in rows}
            action = await (await Contact.filter(id=self.raj.id).first()).action_view_loyalty_card()
        self.assertAlmostEqual(by_id[self.acme.id], 300.0, places=2)
        self.assertAlmostEqual(by_id[self.raj.id], 300.0, places=2)
        # No card is blank, not 0 — the chip is hidden rather than showing a zero balance.
        self.assertIsNone(by_id[self.solo.id])

        [card] = await self._cards(self.acme)
        self.assertEqual(action["record_id"], card.id)

    async def test_the_contact_counts_the_gift_cards_it_can_spend(self):
        GiftCard = get_model("GiftCard")
        u = uuid.uuid4().hex[:6].upper()
        await GiftCard.create(code=f"GC-A-{u}", initial_balance=50.0, recipient=self.solo.id, state="Active")
        await GiftCard.create(code=f"GC-B-{u}", initial_balance=20.0, recipient=self.solo.id, state="Cancelled")
        solo = await get_model("Contact").filter(id=self.solo.id).first()
        self.assertEqual(solo.held_gift_card_count, 1)

    async def test_ledger_moves_existing_cards_to_the_company(self):
        """`data` id=28: cards held per person before the rule move to the company — onto its
        own card when it has one, else the card itself moves — and keep who earned what."""
        LoyaltyCard = get_model("LoyaltyCard")
        Contact = get_model("Contact")
        # The state a database is in before the rule: people holding their own cards. Built
        # by giving a card to a parentless person and then placing them under the company,
        # since a card can no longer be given to a person under one.
        u = uuid.uuid4().hex[:6]
        ann = await Contact.create(name=f"Ann {u}", entity_type="Person", is_customer=True)
        bob = await Contact.create(name=f"Bob {u}", entity_type="Person", is_customer=True)
        beta = await Contact.create(name=f"Beta {u}", entity_type="Company", is_customer=True)
        bea = await Contact.create(name=f"Bea {u}", entity_type="Person", is_customer=True)
        ann_card = await LoyaltyCard.create(contact=ann.id, program=self.program.id)
        bob_card = await LoyaltyCard.create(contact=bob.id, program=self.program.id)
        acme_card = await LoyaltyCard.create(contact=self.acme.id, program=self.program.id)
        bea_card = await LoyaltyCard.create(contact=bea.id, program=self.program.id)
        await ann_card.earn(10.0)
        await bob_card.earn(25.0)
        await acme_card.earn(5.0)
        await bea_card.earn(7.0)
        Transaction = get_model("LoyaltyTransaction")
        # A movement from before the `contact` column existed records nobody.
        await Transaction.update(await Transaction.filter(card__in=[ann_card.id, bob_card.id, bea_card.id]).all(), contact=None)
        await Contact.update([ann, bob], parent=self.acme.id)
        await bea.update(parent=beta.id)

        await move_loyalty_cards_to_commercial_entity(self.env)
        await move_loyalty_cards_to_commercial_entity(self.env)  # idempotent

        acme_card = await LoyaltyCard.filter(id=acme_card.id).first()
        self.assertAlmostEqual(float(acme_card.points), 40.0, places=2)
        movers = await Transaction.filter(card=acme_card.id).all()
        self.assertEqual(sorted(t.contact_id for t in movers), sorted([ann.id, bob.id, self.acme.id]))
        for emptied in (ann_card, bob_card):
            emptied = await LoyaltyCard.filter(id=emptied.id).include_archived().first()
            self.assertFalse(emptied.active)
            self.assertAlmostEqual(float(emptied.points), 0.0, places=2)
        # Beta had no card of its own, so Bea's card simply became Beta's.
        bea_card = await LoyaltyCard.filter(id=bea_card.id).first()
        self.assertEqual(bea_card.contact_id, beta.id)
        self.assertAlmostEqual(float(bea_card.points), 7.0, places=2)
        [bea_row] = await Transaction.filter(card=bea_card.id).all()
        self.assertEqual(bea_row.contact_id, bea.id)

