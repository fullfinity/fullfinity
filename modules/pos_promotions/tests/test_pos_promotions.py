# SPDX-License-Identifier: Apache-2.0
"""POS coupon, gift-card and loyalty tests — the pos_promotions bridge.

Moved out of the base POS suite (which must stay green without promotions). The
bridge re-adds the PosSale.gift_card/gift-card fields, the loyalty program on the
register, and finalize-time settlement.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module pos_promotions
"""

import uuid

from fullfinity.engine.base import get_model, UserError

from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class PosPromotionsTestBase(PosTestBase):
    """POS fixtures plus a loyalty program and a gift-card helper."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # A company runs at most ONE active loyalty programme, and this database ships one.
        # Stand it down before creating the fixture this suite needs.
        for existing in await get_model("LoyaltyProgram").filter(company=cls.company.id, active=True).all():
            await existing.update(active=False)
        u = uuid.uuid4().hex[:6]
        cls.loyalty_program = await get_model("LoyaltyProgram").create(
            name=f"Rewards {u}",
            points_per_unit=1.0,
            currency_per_point=0.05,
            company=cls.company.id,
        )

    async def _make_gift_card(self, balance):
        GiftCard = get_model("GiftCard")
        u = uuid.uuid4().hex[:6]
        return await GiftCard.create(
            code=f"GC{u}",
                        initial_balance=balance,
            state="Active",
            currency=self.currency.id,
            company=self.company.id,
        )


class TestPosRealDiscounts(PosPromotionsTestBase):
    """The register uses the one discount engine, so every rule type works there."""

    async def _sale_of(self, unit_price):
        product, variant = await self._make_product(unit_price)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=unit_price)
        # Price it, the way the register's quote does. The discount is a RECORDED figure
        # now, not one re-derived whenever a line moves — so a sale nobody priced carries
        # none, and a test that skipped this step would be asserting against a sale the
        # till would never have shown.
        sale = await self.PosSale.filter(id=sale.id).first()
        await sale.apply_document_discounts()
        return product, await self.PosSale.filter(id=sale.id).first()

    async def _automatic(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"POS-{uuid.uuid4().hex[:6]}",
            name="POS promotion",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def test_an_automatic_promotion_applies_at_the_register(self):
        """No code typed — the till discounts it the way the web store would."""
        await self._automatic(discount_percentage=10.0)
        _, sale = await self._sale_of(100.0)
        self.assertAlmostEqual(float(sale.promotion_discount), 10.0, places=2)
        self.assertAlmostEqual(float(sale.total), 90.0, places=2)

    async def test_a_fixed_amount_is_exact_not_a_percentage_of_the_sale(self):
        """The old path turned a fixed amount into a percentage, which drifts."""
        await self._automatic(discount_type="Fixed Amount", discount_amount=7.77)
        _, sale = await self._sale_of(33.33)
        self.assertAlmostEqual(float(sale.promotion_discount), 7.77, places=2)

    async def test_a_scoped_promotion_only_discounts_products_in_scope(self):
        """A percentage of the whole sale could never express this."""
        Promotion = get_model("Promotion")
        FkPromotionProduct = get_model("FkPromotionProduct")
        product, _ = await self._make_product(50.0)
        promotion = await Promotion.create(
            code=f"POSSCOPE-{uuid.uuid4().hex[:6]}",
            name="Scoped elsewhere",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=50.0,
            applies_to="Specific Products",
            products=[["link", [product.id]]],
            state="Active",
            active=True,
        )
        # The sale is of a DIFFERENT product, so a scoped promotion must take nothing.
        _, sale = await self._sale_of(100.0)
        self.assertAlmostEqual(float(sale.promotion_discount), 0.0, places=2)


class TestPosDiscountIsVisible(PosPromotionsTestBase):
    """A total the figures do not add up to is not an answer anyone can give."""

    async def test_the_register_and_receipt_name_the_promotion(self):
        Promotion = get_model("Promotion")
        await Promotion.create(
            code=f"POSVIS-{uuid.uuid4().hex[:6]}",
            name="Visible discount",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        # Through `quote` — what the register actually calls before it shows an amount
        # due. Building the sale by hand and reading `_totals()` would report a figure no
        # till ever produced, since pricing is now an explicit step rather than something
        # a stored calculated field did behind the scenes.
        sale_uuid = str(uuid.uuid4())
        totals = await self.PosSale.quote(
            register_id=register.id,
            session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            sale_uuid=sale_uuid,
        )
        sale = await self.PosSale.filter(uuid=sale_uuid).first()

        self.assertAlmostEqual(totals["promotion_discount"], 10.0, places=2)
        # subtotal - discount + tax == total, with nothing unexplained
        self.assertAlmostEqual(
            totals["subtotal"] - totals["promotion_discount"] + totals["tax"],
            totals["total"], places=2,
        )

        receipt = await sale._receipt()
        self.assertAlmostEqual(receipt["promotion_discount"], 10.0, places=2)


class TestPosCouponDiscount(PosPromotionsTestBase):
    """Coupon applied as an order-level discount at POS."""

    async def test_coupon_percentage_discount(self):
        Promotion = get_model("Promotion")
        u = uuid.uuid4().hex[:6]
        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        coupon = await Promotion.create(
            code=f"SAVE10{u}",
                        discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=100.0)
        sale = await sale.apply_coupon(coupon.code)
        self.assertAlmostEqual(float(sale.total), 90.0, places=2)
        self.assertEqual(sale.promotion_id, coupon.id)

    async def test_a_code_with_a_minimum_is_refused_on_a_smaller_basket(self):
        """The till judged a code without the sale, so its minimum spend never applied."""
        Promotion = get_model("Promotion")
        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        coupon = await Promotion.create(
            code=f"MIN500{uuid.uuid4().hex[:6]}",
            discount_type="Percentage",
            discount_percentage=10.0,
            min_order_amount=500.0,
            state="Active",
            active=True,
        )
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=100.0)
        with self.assertRaises(UserError):
            await sale.apply_coupon(coupon.code)


class TestPosGiftCard(PosPromotionsTestBase):
    async def test_gift_card_tender_debits_balance_and_posts(self):
        product, variant = await self._make_product(40.0)  # no tax, isolate the tender
        await self._add_stock(variant, 10)
        gc = await self._make_gift_card(50.0)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=1, unit_price=40.0)
        await sale.add_tender(self.gc_tender, 40.0, gift_card=gc)
        await sale.action_finalize()

        await gc.fetch_related("transactions")
        balance = (gc.initial_balance or 0) + sum(tx.amount or 0 for tx in (gc.transactions or []))
        self.assertAlmostEqual(float(balance), 10.0, places=2)  # 50 - 40

        await session.action_close(counted_cash=0.0)
        await session.fetch_related("entry", "entry__lines")
        self.assertEqual(session.entry.state, "Posted")
        debit = sum(float(l.debit or 0) for l in session.entry.lines)
        credit = sum(float(l.credit or 0) for l in session.entry.lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 40.0, places=2)  # Dr gift-card liability = Cr sales


class TestPosSellGiftCardProduct(PosPromotionsTestBase):
    async def test_a_gift_card_product_rung_up_mints_one_card_per_unit(self):
        """Regression: a product flagged Gift Card sold at the register was an ordinary
        taxed line — the customer paid 2 x 25 and no card existed."""
        tax = await self._make_tax(10.0, "Exclusive")
        product, variant = await self._make_product(25.0, tax)
        await product.update(is_gift_card=True)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=2, unit_price=25.0)
        sale = await self.PosSale.filter(id=sale.id).first()
        self.assertAlmostEqual(float(sale.total), 50.0, places=2)   # tax defers to redemption
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()

        cards = await get_model("GiftCard").filter(pos_sale_line__sale=sale.id).all()
        self.assertEqual(sorted(float(c.initial_balance) for c in cards), [25.0, 25.0])
        codes = {b.get("text") for b in await sale._receipt_blocks()}
        self.assertTrue({c.code for c in cards} <= codes)            # printed for the buyer

        await session.action_close(counted_cash=50.0)
        await session.fetch_related("entry", "entry__lines")
        credited = {l.account_id for l in session.entry.lines if l.credit}
        self.assertIn(self.gc_account.id, credited)                   # a liability, not income
        self.assertNotIn(self.sales_account.id, credited)


class TestPosSellGiftCard(PosPromotionsTestBase):
    async def test_sell_gift_card_creates_coupon_and_liability(self):
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_gift_card_sale(50.0)
        await sale.fetch_related("lines")
        self.assertAlmostEqual(float(sale.total), 50.0, places=2)  # tax-free
        self.assertAlmostEqual(float(sale.tax_total), 0.0, places=2)
        await sale.add_tender(self.cash_tender, 50.0)
        await sale.action_finalize()

        line = await get_model("PosSaleLine").filter(sale=sale.id, creates_gift_card=True).first()
        await line.fetch_related("gift_card")
        self.assertIsNotNone(line.gift_card)
        self.assertAlmostEqual(float(line.gift_card.initial_balance), 50.0, places=2)

        await session.action_close(counted_cash=50.0)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(debit, 50.0, places=2)
        accts = [l.account.id for l in lines if l.account]
        self.assertIn(self.gc_account.id, accts)  # liability credited
        self.assertNotIn(self.sales_account.id, accts)  # no income recognized


class TestPosLoyalty(PosPromotionsTestBase):
    async def test_points_cannot_pay_for_a_sale_with_no_customer(self):
        """Regression: a points payment on a sale with no customer finalized and redeemed
        nothing — goods paid for with points nobody held. The register's button needs a
        customer; the offline queue and the API did not."""
        product, variant = await self._make_product(40.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        await register.update(default_customer=None)
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        self.assertIsNone(sale.customer_id)
        await sale.add_line(variant, qty=1, unit_price=40.0)
        await sale.add_tender(self.loyalty_tender, 40.0)
        with self.assertRaises(UserError):
            await sale.action_finalize()

    async def test_earn_and_redeem_points(self):
        """Pay part of a sale with points (redeem) and earn on the net; the loyalty
        points redeemed are booked as a sales discount and the close balances."""
        program = self.loyalty_program  # 1 pt / unit, 0.05 per point
        cust = await self.Contact.create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(cust, program)
        await card.earn(2000.0)  # preload

        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()   # the company's programme, resolved
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session, customer=cust)
        await sale.add_line(variant, qty=1, unit_price=100.0)
        await sale.add_tender(self.cash_tender, 30.0)
        await sale.add_tender(self.loyalty_tender, 70.0)  # 70 / 0.05 = 1400 points
        await sale.action_finalize()

        card = await LoyaltyCard.filter(id=card.id).first()
        # 2000 - 1400 redeemed + 100 earned (net 100 * 1) = 700
        self.assertAlmostEqual(float(card.points), 700.0, places=2)

        await session.action_close(counted_cash=30.0)  # only cash counts to the drawer
        self.assertAlmostEqual(float(session.cash_difference), 0.0, places=2)
        await session.fetch_related("entry", "entry__lines", "entry__lines__account")
        lines = session.entry.lines
        debit = sum(float(l.debit or 0) for l in lines)
        credit = sum(float(l.credit or 0) for l in lines)
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertAlmostEqual(credit, 100.0, places=2)  # Cr sales 100 = Dr cash 30 + Dr loyalty 70
        # Points redeemed are a discount granted, whatever journal the tender names.
        discount = await get_model("Account").resolve_role(
            "sales_discount", company_id=self.company.id, required=True)
        accts = [l.account.id for l in lines if l.account]
        self.assertIn(discount.id, accts)


class TestPosTenderLookups(PosPromotionsTestBase):
    """The register BFF lookups + the UI's split-tender checkout path (the offline
    queue posts tenders, incl. gift-card coupon_id, straight to PosSale.checkout)."""

    async def test_lookup_gift_card(self):
        gc = await self._make_gift_card(75.0)
        info = await self.PosRegister.lookup_gift_card(gc.code)
        self.assertEqual(info["id"], gc.id)
        self.assertAlmostEqual(info["balance"], 75.0, places=2)

    async def test_lookup_gift_card_unknown_raises(self):
        with self.assertRaises(UserError):
            await self.PosRegister.lookup_gift_card("NOPE-NO-SUCH-CARD")

    async def test_checkout_cash_plus_giftcard_via_coupon_id(self):
        product, variant = await self._make_product(100.0)  # no tax, isolate tenders
        await self._add_stock(variant, 10)
        gc = await self._make_gift_card(40.0)
        register = await self._make_register()
        sess = await self.RegisterSession.open_for(register.id, opening_float=0.0)
        receipt = await self.PosSale.checkout(
            register.id, sess["id"],
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[
                {"tender_type_id": self.gc_tender.id, "amount": 40.0, "coupon_id": gc.id},
                {"tender_type_id": self.cash_tender.id, "amount": 60.0},
            ],
            sale_uuid="split-gc-1",
        )
        self.assertEqual(receipt["state"], "Done")
        self.assertAlmostEqual(receipt["paid"], 100.0, places=2)
        # The gift card was drawn down by 40.
        gc = await get_model("GiftCard").filter(id=gc.id).first()
        await gc.fetch_related("transactions")
        bal = (gc.initial_balance or 0) + sum(tx.amount or 0 for tx in (gc.transactions or []))
        self.assertAlmostEqual(float(bal), 0.0, places=2)

    async def test_lookup_loyalty(self):
        program = self.loyalty_program  # 0.05 per point
        cust = await self.Contact.create(name=f"Loyal {uuid.uuid4().hex[:6]}", is_customer=True)
        LoyaltyCard = get_model("LoyaltyCard")
        card = await LoyaltyCard.for_contact(cust, program)
        await card.earn(1000.0)
        register = await self._make_register()   # the company's programme, resolved
        info = await self.PosRegister.lookup_loyalty(register.id, cust.id)
        self.assertAlmostEqual(info["points"], 1000.0, places=2)
        self.assertAlmostEqual(info["value"], 50.0, places=2)  # 1000 * 0.05

    async def test_lookup_loyalty_no_program_is_empty(self):
        register = await self._make_register()  # no loyalty program on this register
        info = await self.PosRegister.lookup_loyalty(register.id, None)
        self.assertAlmostEqual(info["value"], 0.0, places=2)


class TestPosDiscountIsWhatTheTillGranted(PosPromotionsTestBase):
    """A finished sale records what the drawer was balanced against.

    The discount used to be a stored CALCULATED field, re-derived from whatever
    promotions were live at the moment anything touched the sale. Two consequences, both
    money:

    * A sale rung offline at list price was silently discounted when it forwarded, so the
      books said 90 while the till had taken 100 and the tenders exceeded the sale.
    * A sale from last Tuesday changed its own total when a promotion expired today.
    """

    async def _automatic(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"TILL-{uuid.uuid4().hex[:6]}",
            name="Till promotion",
            trigger="Automatic",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def _priced_register(self, unit_price=100.0):
        product, variant = await self._make_product(unit_price)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        return variant, register, session

    async def test_an_offline_sale_keeps_the_price_the_till_charged(self):
        """The register was offline, so it applied nothing and took 100. A live promotion
        must not rewrite that to 90 when the sale forwards."""
        await self._automatic(discount_percentage=10.0)
        variant, register, session = await self._priced_register(100.0)

        receipt = await self.PosSale.checkout(
            register.id,
            session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 100.0}],
            sale_uuid=f"offline-{uuid.uuid4().hex[:8]}",
            document_discount=0.0,      # what the till granted: nothing
        )

        self.assertAlmostEqual(receipt["total"], 100.0, places=2)
        self.assertAlmostEqual(receipt["promotion_discount"], 0.0, places=2)

    async def test_a_till_that_granted_a_discount_has_it_honoured(self):
        await self._automatic(discount_percentage=10.0)
        variant, register, session = await self._priced_register(100.0)

        receipt = await self.PosSale.checkout(
            register.id,
            session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 90.0}],
            sale_uuid=f"online-{uuid.uuid4().hex[:8]}",
            document_discount=10.0,
        )

        self.assertAlmostEqual(receipt["promotion_discount"], 10.0, places=2)
        self.assertAlmostEqual(receipt["total"], 90.0, places=2)

    async def test_a_client_that_cannot_say_still_gets_priced(self):
        """An older register sends no figure at all — price it here rather than charge
        the customer list price for a promotion that was running."""
        await self._automatic(discount_percentage=10.0)
        variant, register, session = await self._priced_register(100.0)

        receipt = await self.PosSale.checkout(
            register.id,
            session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 90.0}],
            sale_uuid=f"legacy-{uuid.uuid4().hex[:8]}",
        )

        self.assertAlmostEqual(receipt["promotion_discount"], 10.0, places=2)

    async def test_a_finished_sale_does_not_change_when_the_promotion_ends(self):
        promotion = await self._automatic(discount_percentage=10.0)
        variant, register, session = await self._priced_register(100.0)

        sale_uuid = f"history-{uuid.uuid4().hex[:8]}"
        await self.PosSale.checkout(
            register.id,
            session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 90.0}],
            sale_uuid=sale_uuid,
            document_discount=10.0,
        )

        # The promotion ends. Yesterday's takings are not up for revision.
        await promotion.update(state="Cancelled", active=False)
        sale = await self.PosSale.filter(uuid=sale_uuid).first()

        self.assertAlmostEqual(float(sale.promotion_discount), 10.0, places=2)
        self.assertAlmostEqual(float(sale.total), 90.0, places=2)


class TestPromotionPerformanceCountsTheTill(PosPromotionsTestBase):
    """A promotion's reported performance has to include shop sales.

    `PromotionUsage.order` was required, so only a sales order could log a redemption —
    a promotion running in shops reported as never used, and the figure a merchant would
    decide to keep or kill it on was blind to half the business.
    """

    async def _coupon(self, **overrides):
        Promotion = get_model("Promotion")
        vals = dict(
            code=f"PERF-{uuid.uuid4().hex[:6]}",
            name="Measured promotion",
            trigger="Coupon Code",
            discount_type="Percentage",
            discount_percentage=10.0,
            state="Active",
            active=True,
        )
        vals.update(overrides)
        return await Promotion.create(**vals)

    async def test_a_till_redemption_is_logged_against_the_promotion(self):
        promotion = await self._coupon()
        product, variant = await self._make_product(100.0)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        sale_uuid = f"perf-{uuid.uuid4().hex[:8]}"
        await self.PosSale.quote(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            sale_uuid=sale_uuid,
        )
        totals = await self.PosSale.apply_coupon_by_uuid(sale_uuid, promotion.code)
        self.assertAlmostEqual(totals["promotion_discount"], 10.0, places=2)

        await self.PosSale.pay(
            sale_uuid, [{"tender_type_id": self.cash_tender.id, "amount": 90.0}]
        )

        PromotionUsage = get_model("PromotionUsage")
        usages = await PromotionUsage.filter(promotion=promotion.id).all()
        self.assertEqual(len(usages), 1, "the till sale was not logged as a redemption")
        self.assertAlmostEqual(float(usages[0].discount_amount), 10.0, places=2)

        promotion = await get_model("Promotion").filter(id=promotion.id).first()
        self.assertEqual(promotion.usage_count, 1)
        self.assertAlmostEqual(float(promotion.total_discount_given), 10.0, places=2)

    async def test_a_resynced_sale_does_not_log_the_redemption_twice(self):
        """Finalize is reachable twice on a retried sync; a doubled redemption would
        burn a customer's one allowed use of the code."""
        promotion = await self._coupon()
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)

        sale_uuid = f"perf2-{uuid.uuid4().hex[:8]}"
        await self.PosSale.quote(
            register_id=register.id, session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            sale_uuid=sale_uuid,
        )
        await self.PosSale.apply_coupon_by_uuid(sale_uuid, promotion.code)
        await self.PosSale.pay(sale_uuid, [{"tender_type_id": self.cash_tender.id, "amount": 90.0}])
        # Same call again — what a retried flush does.
        await self.PosSale.pay(sale_uuid, [{"tender_type_id": self.cash_tender.id, "amount": 90.0}])

        PromotionUsage = get_model("PromotionUsage")
        usages = await PromotionUsage.filter(promotion=promotion.id).all()
        self.assertEqual(len(usages), 1, "the redemption was logged twice")


class TestRegisterKnowsThePromotionsBridgeIsThere(PosPromotionsTestBase):
    """The register is ONE compiled bundle shipped to every customer.

    It cannot tell from its own code whether this install has the promotions bridge, so
    without the server saying so it offered a promotion-code button whose backing method
    does not exist, and quoted every cart against a discount nothing computes.
    """

    async def test_the_bootstrap_advertises_promotion_codes(self):
        register = await self._make_register()
        boot = await self.PosRegister.ui_bootstrap(register.id)

        self.assertIn("features", boot, "the bootstrap carries no capability channel")
        self.assertTrue(
            boot["features"].get("promotion_codes"),
            "the promotions bridge is installed but the register was not told",
        )


class TestReceiptPrintsEarnedCoupons(PosPromotionsTestBase):
    """A code the customer is never shown expires unused.

    The sales order prints the coupons it earned on the document and the web store says so
    on screen. The till minted them and told nobody — the shop customer was the only one
    who walked away without their reward.
    """

    async def _earning_rule(self, threshold=50.0):
        Promotion = get_model("Promotion")
        return (await Promotion.create(
            code=f"EARN-{uuid.uuid4().hex[:6]}",
            name="Spend 50, get 10% off next time",
            trigger="Earned by Ordering",
            earned_when_order_over=threshold,
            discount_type="Percentage",
            discount_percentage=10.0,
            issued_validity_days=30,
            state="Active",
            active=True,
        ))[0]

    async def _sold(self, unit_price=100.0):
        product, variant = await self._make_product(unit_price)  # no tax
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale_uuid = f"earn-{uuid.uuid4().hex[:8]}"
        receipt = await self.PosSale.checkout(
            register.id,
            session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": unit_price}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": unit_price}],
            sale_uuid=sale_uuid,
            document_discount=0.0,
        )
        return sale_uuid, receipt

    async def test_the_receipt_carries_the_code_it_just_minted(self):
        rule = await self._earning_rule(threshold=50.0)
        sale_uuid, receipt = await self._sold(100.0)

        IssuedCoupon = get_model("IssuedCoupon")
        sale = await self.PosSale.filter(uuid=sale_uuid).first()
        coupon = await IssuedCoupon.filter(source_pos_sale=sale.id).first()
        self.assertIsNotNone(coupon, "the sale earned no coupon — the fixture is wrong")

        text = " ".join(
            str(b.get("text") or "") for b in receipt["blocks"] if b.get("kind") == "text"
        )
        self.assertIn(coupon.code, text, "the code is nowhere on the receipt")
        self.assertIn(
            await rule.offer_summary(sale), text, "the receipt does not say what the code is worth"
        )

    async def test_a_sale_that_earned_nothing_adds_no_blocks(self):
        """No empty 'Your reward' heading on an ordinary sale."""
        await self._earning_rule(threshold=500.0)   # not reached
        _sale_uuid, receipt = await self._sold(100.0)

        text = " ".join(
            str(b.get("text") or "") for b in receipt["blocks"] if b.get("kind") == "text"
        )
        self.assertNotIn("reward", text.lower(), "an unearned reward heading was printed")

    async def test_a_reprint_shows_the_same_code(self):
        """Read from the issued rows, not recomputed — a reprint on a later day must not
        mint a different code or drop it because the rule has since expired."""
        rule = await self._earning_rule(threshold=50.0)
        sale_uuid, first = await self._sold(100.0)

        await rule.update(state="Cancelled", active=False)
        sale = await self.PosSale.filter(uuid=sale_uuid).first()
        second = await sale._receipt()

        codes_of = lambda r: [
            b.get("text") for b in r["blocks"] if b.get("kind") == "text"
        ]
        self.assertEqual(
            codes_of(first), codes_of(second), "the reprint differs from the original slip"
        )


class TestATillPromotionLowersTheTax(PosPromotionsTestBase):
    """A promotion lowers the price, so the tax falls with it — on the receipt, in the
    books at shift close, and on a refund.

    It used to come off the total after tax was charged on the full price: a 100 item at
    20% with 10% off rang up at 110 instead of 108, and the close booked 20 of tax where
    18 was collected."""

    async def _setup(self):
        Promotion = get_model("Promotion")
        await Promotion.create(
            code=f"TAXP-{uuid.uuid4().hex[:6]}", name="Ten off", trigger="Automatic",
            discount_type="Percentage", discount_percentage=10.0, state="Active", active=True,
        )
        tax = await self._make_tax(20.0, "Exclusive")
        product, variant = await self._make_product(100.0, tax=tax)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        return variant, register, session

    async def test_the_quote_taxes_what_is_paid_and_says_which_line(self):
        variant, register, session = await self._setup()
        totals = await self.PosSale.quote(
            register.id, session.id, lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0}],
            sale_uuid=f"quote-{uuid.uuid4().hex[:8]}",
        )
        self.assertAlmostEqual(totals["tax"], 18.0, places=2)
        self.assertAlmostEqual(totals["total"], 108.0, places=2)
        self.assertAlmostEqual(totals["lines"][0]["document_discount"], 10.0, places=2)

    async def test_the_tills_shares_are_booked_as_given(self):
        variant, register, session = await self._setup()
        sale_uuid = f"shares-{uuid.uuid4().hex[:8]}"
        receipt = await self.PosSale.checkout(
            register.id, session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0, "document_discount": 10.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 108.0}],
            sale_uuid=sale_uuid, document_discount=10.0,
        )
        self.assertAlmostEqual(receipt["total"], 108.0, places=2)
        sale = await self.PosSale.filter(uuid=sale_uuid).prefetch_related("lines").first()
        line = sale.lines[0]
        self.assertAlmostEqual(line.document_discount, 10.0, places=2)
        self.assertAlmostEqual(sum((await line.tax_distribution()).values()), 18.0, places=2)

    async def test_a_refund_gives_back_what_was_paid(self):
        variant, register, session = await self._setup()
        sale_uuid = f"refund-{uuid.uuid4().hex[:8]}"
        await self.PosSale.checkout(
            register.id, session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": 100.0, "document_discount": 10.0}],
            tenders=[{"tender_type_id": self.cash_tender.id, "amount": 108.0}],
            sale_uuid=sale_uuid, document_discount=10.0,
        )
        sale = await self.PosSale.filter(uuid=sale_uuid).first()
        refund = await self.PosSale.refund_from(sale, session=session)
        refund = await self.PosSale.filter(id=refund.id).first()
        self.assertAlmostEqual(float(refund.promotion_discount), -10.0, places=2)
        self.assertAlmostEqual(float(refund.tax_total), -18.0, places=2)
        self.assertAlmostEqual(float(refund.total), -108.0, places=2)
