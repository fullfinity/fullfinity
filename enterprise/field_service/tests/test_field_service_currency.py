# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""A field service order quotes its lines in ITS currency, not the product's.

A product carries its price and cost in the currency it was priced in; this document carries
its own, and the line's money fields are Monetary denominated in that. Copying the product's
figures across put one currency's numbers on a line labelled in another.

The existing suite cannot catch it: single-currency fixtures pass identically whether the
conversion works, silently does nothing, or runs backwards. The rate here is deliberately 0.5
("1 foreign = 0.5 home"), so a home figure DOUBLES — a ratio no rounding produces by accident.

Run with:
    ./fullfinity-server -c config.yaml test --module field_service -k test_field_service_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class FieldServiceCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.company.currency.name).include_archived().first()
            )
            if cls.foreign and not cls.foreign.active:
                await cls.foreign.update(active=True)
            # Upserted: (currency, company, date) is unique and today's row is contended
            # across suites, so a blind insert kills whichever fixture runs second.
            existing = await CurrencyRate.filter(
                currency=cls.foreign.id, company=cls.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=cls.foreign.id, company=cls.company.id,
                    rate=0.5, date=date.today(),
                )

        cls.customer = (await get_model("Contact").create(
            name="Field Service FX Customer", is_customer=True
        ))[0]
        product = (await get_model("Product").create(
            name="Field Service FX Item", sale_price=100.0, cost_price=40.0,
            currency=cls.company.currency.id, track_inventory=False,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def test_a_line_is_priced_and_costed_in_the_orders_currency(self):
        Order = get_model("FieldServiceOrder")
        Line = get_model("FieldServiceOrderLine")

        order = (await Order.create(contact=self.customer.id, currency=self.foreign.id))[0]
        # The API path: only the product given, the price and cost derived by the line.
        line = (await Line.create(
            order=order.id, product_variant=self.variant.id, quantity=1.0,
        ))[0]
        line = await Line.filter(id=line.id).first()

        self.assertEqual(line.unit_price, 200.0, "100 home units is 200 foreign")
        self.assertEqual(
            line.cost, 80.0,
            "the cost converts too — margin subtracts it from revenue, so leaving it in the "
            "product's currency subtracts a different unit of account",
        )

