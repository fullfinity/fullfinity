# SPDX-License-Identifier: Apache-2.0
"""A pricelist configured on a register has to reach the till.

`PosRegister.pricelist` has always existed and been settable in the back office, and
nothing read it. The catalogue was priced at list price, the client sent that price back
as the line's `unit_price`, and so `PosSale.add_line`'s pricelist branch could never run
either — a shop that set up a pricelist rang every sale at list price, with nothing on
screen saying otherwise. The same sale quoted through Sales, which does apply a pricelist,
came to a different figure in a different currency.
"""

import uuid
from datetime import date

from fullfinity.engine.base import get_model
from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestRegisterPricelist(PosTestBase):
    async def _pricelist(self, currency, discount_pct=None):
        Pricelist = get_model("Pricelist")
        return await Pricelist.create(
            name=f"Till Pricelist {uuid.uuid4().hex[:6]}",
            currency=currency.id,
        )

    async def test_the_catalogue_is_priced_through_the_registers_pricelist(self):
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 5)

        # Same register, with and without a pricelist — the difference is the whole point.
        plain = await self._make_register()
        boot_plain = await self.PosRegister.ui_bootstrap(plain.id)
        listed = next(p for p in boot_plain["products"] if p["variant_id"] == variant.id)

        await self.company.fetch_related("currency")
        pricelist = await self._pricelist(self.company.currency)
        priced = await self._make_register()
        await priced.update(pricelist=pricelist.id)
        boot_priced = await self.PosRegister.ui_bootstrap(priced.id)
        through = next(p for p in boot_priced["products"] if p["variant_id"] == variant.id)

        expected = await pricelist.get_product_price(variant, 1.0, None, None, None)
        self.assertAlmostEqual(
            through["price"], float(expected), places=2,
            msg="the catalogue ignored the register's pricelist",
        )
        self.assertIsNotNone(listed["price"], "the plain register lost its price")

    async def test_the_currency_follows_the_pricelist(self):
        """Pricing in one currency and labelling with another prints a receipt whose
        symbol contradicts its figures."""
        Currency = get_model("Currency")
        foreign = await Currency.filter(name__eq="EUR").include_archived().first()
        if not foreign:
            foreign = await Currency.create(name="EUR", symbol="€", rounding=0.01, active=True)

        # Pricing across currencies needs a rate on file — the engine refuses to invent
        # one, which is right: 1.0 is a plausible number nobody measured.
        await self.company.fetch_related("currency")
        CurrencyRate = get_model("CurrencyRate")
        for ccy, rate in ((self.company.currency, 1.0), (foreign, 0.85)):
            existing = await CurrencyRate.filter(
                currency=ccy.id, company=self.company.id, date=date.today()
            ).first()
            if not existing:
                await CurrencyRate.create(
                    currency=ccy.id, company=self.company.id, date=date.today(), rate=rate
                )

        pricelist = await self._pricelist(foreign)
        register = await self._make_register()
        await register.update(pricelist=pricelist.id)

        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertEqual(
            boot["currency"]["symbol"], foreign.symbol,
            "the till labelled pricelist-currency figures with the company's symbol",
        )

    async def test_a_register_without_a_pricelist_uses_the_company_currency(self):
        register = await self._make_register()
        await self.company.fetch_related("currency")
        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertEqual(boot["currency"]["symbol"], self.company.currency.symbol or "")


class TestQuantityBreaksReachTheTill(PosTestBase):
    """Quantity breaks travel as ANSWERS, so the till can price them offline.

    A rule carries scope, a UoM and its category, a date window and one of Fixed Price /
    Discount / Formula — where a formula is an arbitrary expression that can chain off
    another pricelist. None of that can be evaluated on a register that has lost its
    connection, and a second implementation of it in the client is how two implementations
    start disagreeing about money. So every tier is priced here and shipped.
    """

    async def _pricelist_with_break(self, variant, min_qty, price):
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")
        await self.company.fetch_related("currency")
        pricelist = await Pricelist.create(
            name=f"Tiered {uuid.uuid4().hex[:6]}", currency=self.company.currency.id
        )
        await PricelistItem.create(
            pricelist=pricelist.id,
            applied_on="Variant",
            product_variant=variant.id,
            min_quantity=min_qty,
            rule_type="Fixed Price",
            fixed_price=price,
        )
        return pricelist

    async def test_a_break_is_shipped_as_a_priced_tier(self):
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 100)
        pricelist = await self._pricelist_with_break(variant, min_qty=10, price=80.0)
        register = await self._make_register()
        await register.update(pricelist=pricelist.id)

        boot = await self.PosRegister.ui_bootstrap(register.id)
        entry = next(p for p in boot["products"] if p["variant_id"] == variant.id)

        self.assertAlmostEqual(entry["price"], 100.0, places=2, msg="tier-1 price is wrong")
        self.assertEqual(
            [(b["min_qty"], b["price"]) for b in entry["breaks"]],
            [(10.0, 80.0)],
            "the quantity break never reached the till",
        )

    async def test_a_threshold_that_changes_nothing_is_not_shipped(self):
        """Thresholds are collected across the whole pricelist, so most do not move any
        given product. Sending them would be noise on a payload a till caches."""
        product, variant = await self._make_product(100.0)
        other, other_variant = await self._make_product(50.0)
        await self._add_stock(variant, 100)
        await self._add_stock(other_variant, 100)
        # The break belongs to the OTHER product.
        pricelist = await self._pricelist_with_break(other_variant, min_qty=10, price=40.0)
        register = await self._make_register()
        await register.update(pricelist=pricelist.id)

        boot = await self.PosRegister.ui_bootstrap(register.id)
        entry = next(p for p in boot["products"] if p["variant_id"] == variant.id)
        self.assertEqual(entry["breaks"], [], "a tier that moves no price was shipped")

    async def test_the_till_is_told_when_its_prices_expire(self):
        """A cached catalogue is a snapshot; a dated rule flips overnight and the till has
        no way to know. Only the server can say when its own answers stop being true."""
        from datetime import date, timedelta

        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")
        await self.company.fetch_related("currency")
        pricelist = await Pricelist.create(
            name=f"Dated {uuid.uuid4().hex[:6]}", currency=self.company.currency.id
        )
        ends = date.today() + timedelta(days=3)
        await PricelistItem.create(
            pricelist=pricelist.id,
            applied_on="Variant",
            product_variant=variant.id,
            rule_type="Fixed Price",
            fixed_price=80.0,
            date_end=ends,
        )
        register = await self._make_register()
        await register.update(pricelist=pricelist.id)

        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertEqual(boot["prices_stale_after"], ends.isoformat())

    async def test_an_undated_pricelist_never_goes_stale(self):
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        pricelist = await self._pricelist_with_break(variant, min_qty=10, price=80.0)
        register = await self._make_register()
        await register.update(pricelist=pricelist.id)

        boot = await self.PosRegister.ui_bootstrap(register.id)
        self.assertIsNone(
            boot["prices_stale_after"], "an undated pricelist claimed it would expire"
        )


class TestAccountPricingAtTheTill(PosTestBase):
    """A customer's own pricelist is honoured at the till, with no setting to ask about.

    A pricelist on a contact is an explicit statement that this customer pays these
    prices, and every other channel honours it — quote, order, invoice, storefront. The
    till ignoring it is what made the same customer pay one price on a quote and another
    at the counter. A shelf label promises a price to the general public, and the general
    public is the walk-in, who has no pricelist and is unaffected.
    """

    async def _customer_with_pricelist(self, variant, price):
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        PricelistItem = get_model("PricelistItem")
        await self.company.fetch_related("currency")
        pricelist = await Pricelist.create(
            name=f"Account {uuid.uuid4().hex[:6]}", currency=self.company.currency.id
        )
        await PricelistItem.create(
            pricelist=pricelist.id,
            applied_on="Variant",
            product_variant=variant.id,
            rule_type="Fixed Price",
            fixed_price=price,
        )
        contact = await Contact.create(
            name=f"Trade Account {uuid.uuid4().hex[:6]}",
            is_customer=True,
            pricelist=pricelist.id,
        )
        return contact, pricelist

    async def _quote(self, register, session, variant, customer_id, unit_price):
        return await self.PosSale.quote(
            register_id=register.id,
            session_id=session.id,
            lines=[{"variant_id": variant.id, "qty": 1, "unit_price": unit_price}],
            customer_id=customer_id,
            sale_uuid=f"acct-{uuid.uuid4().hex[:8]}",
        )

    async def _open(self, register):
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        return session

    async def test_the_customers_own_price_is_charged(self):
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        contact, pricelist = await self._customer_with_pricelist(variant, 60.0)
        register = await self._make_register()
        session = await self._open(register)

        totals = await self._quote(register, session, variant, contact.id, 100.0)

        self.assertAlmostEqual(
            totals["lines"][0]["unit_price"], 60.0, places=2,
            msg="the account customer was charged the shelf price",
        )
        self.assertEqual(totals["pricelist"]["id"], pricelist.id)

    async def test_a_walk_in_still_has_a_price(self):
        """A walk-in never has a pricelist, and must not fall through to nothing."""
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        register = await self._make_register()
        session = await self._open(register)

        totals = await self._quote(register, session, variant, None, 100.0)
        self.assertAlmostEqual(totals["lines"][0]["unit_price"], 100.0, places=2)

    async def test_a_customer_without_a_pricelist_falls_back_to_the_register(self):
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        Contact = get_model("Contact")
        plain = await Contact.create(name=f"Cash Buyer {uuid.uuid4().hex[:6]}", is_customer=True)
        register = await self._make_register()
        session = await self._open(register)

        totals = await self._quote(register, session, variant, plain.id, 100.0)
        self.assertAlmostEqual(totals["lines"][0]["unit_price"], 100.0, places=2)

    async def test_the_bootstrap_says_which_customers_have_account_pricing(self):
        """Not the prices — those need the rule engine. Only enough for an OFFLINE till to
        know whether the figures on screen are this customer's or the shelf's, instead of
        warning on every cash sale."""
        product, variant = await self._make_product(100.0)
        await self._add_stock(variant, 10)
        account, _pl = await self._customer_with_pricelist(variant, 60.0)
        Contact = get_model("Contact")
        plain = await Contact.create(name=f"Cash Buyer {uuid.uuid4().hex[:6]}", is_customer=True)

        register = await self._make_register()
        boot = await self.PosRegister.ui_bootstrap(register.id)
        by_id = {c["id"]: c for c in boot["customers"]}

        self.assertTrue(by_id[account.id]["has_account_pricing"])
        self.assertFalse(by_id[plain.id]["has_account_pricing"])
