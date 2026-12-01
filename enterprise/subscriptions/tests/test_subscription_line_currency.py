# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A subscription line is priced in the SUBSCRIPTION's currency, from the PRODUCT's.

This one converted already — but from the COMPANY's currency, on the assumption that products
are priced in it. That is right until a product is not: then it applies a rate between two
currencies neither of which the price was in, and the resulting figure is wrong in a way that
looks entirely reasonable.

So the case worth pinning is deliberately the awkward one: a company booking in one currency,
a subscription billing in a second, and a product priced in a THIRD. Converting from the
company's currency and converting from the product's give different answers there, and only
one of them is right.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_subscription_line_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class SubscriptionLineCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        home = cls.company.currency

        with elevate():
            others = await (
                Currency.filter(name__neq=home.name).include_archived()
                .order_by("id ASC").limit(2).all()
            )
            cls.billing, cls.priced_in = others[0], others[1]
            for currency, rate in ((cls.billing, 0.5), (cls.priced_in, 2.0)):
                if not currency.active:
                    await currency.update(active=True)
                existing = await CurrencyRate.filter(
                    currency=currency.id, company=cls.company.id, date=date.today()
                ).first()
                if existing:
                    await existing.update(rate=rate)
                else:
                    await CurrencyRate.create(
                        currency=currency.id, company=cls.company.id,
                        rate=rate, date=date.today(),
                    )

        # Priced in a third currency: 1 unit of it = 2 home units.
        product = (await get_model("Product").create(
            name="Subscription FX Item", sale_price=100.0,
            currency=cls.priced_in.id, track_inventory=False,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()
        cls.plan = (await get_model("RecurringPlan").create(
            name="Sub FX Monthly", code="subfx", interval_count=1, interval_unit="Month",
            billing_timing="In Advance", auto_post=False, auto_charge=False,
        ))[0]

    async def test_it_converts_from_the_products_currency_not_the_companys(self):
        Subscription = get_model("Subscription")
        SubscriptionLine = get_model("SubscriptionLine")

        sub = (await Subscription.create(
            contact=(await get_model("Contact").create(name="Sub FX Customer"))[0].id,
            company=self.company.id, currency=self.billing.id, start_date=date.today(),
            recurring_plan=self.plan.id,
        ))[0]
        # Only the product: its price is the line's own compute, on every path.
        line = (await SubscriptionLine.create(
            subscription=sub.id, product=self.variant.id, quantity=1.0,
        ))[0]
        line = await SubscriptionLine.filter(id=line.id).first()

        # 100 priced-in units -> 200 home units -> 400 billing units.
        # Converting from the COMPANY's currency instead would give 200: the product's number
        # treated as though it were already in home currency.
        self.assertEqual(
            line.unit_price, 400.0,
            "the price must convert from the currency it was QUOTED in; 200.0 here means it "
            "was converted from the company's currency, which the price was never in",
        )
