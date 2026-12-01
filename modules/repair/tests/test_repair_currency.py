# SPDX-License-Identifier: Apache-2.0
"""A repair order quotes its parts in ITS currency, not the product's.

A product carries a sale price and a cost in the currency it was priced in; a repair order
carries its own, and its `unit_price`/`cost` are Monetary denominated in that. Copying the
product's figures across put one currency's numbers on a line labelled in another — the same
amount asserting a different value, and `margin` then subtracts a cost in one currency from
revenue in another, which is not a slightly wrong margin but two different units of account.

The existing repair tests cannot catch this: their fixtures are single-currency, so they pass
identically whether the conversion works, silently does nothing, or runs backwards.

Run with:
    ./fullfinity-server -c config.yaml test --module repair -k test_repair_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class RepairOrderCurrencyTest(TestCase):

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
            # 1 foreign unit = 0.5 home units, so a home-priced figure DOUBLES when quoted in
            # it — a ratio no rounding produces by accident, so this cannot pass because the
            # conversion quietly did nothing. Upserted: today's row for a pair is contended.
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
            name="Repair FX Customer", is_customer=True
        ))[0]
        product = (await get_model("Product").create(
            name="Repair FX Part", sale_price=100.0, cost_price=40.0,
            currency=cls.company.currency.id, track_inventory=False,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def test_a_part_is_priced_and_costed_in_the_orders_currency(self):
        RepairOrder = get_model("RepairOrder")
        RepairOrderLine = get_model("RepairOrderLine")

        order = (await RepairOrder.create(
            contact=self.customer.id, repair_kind="Job Work",
            product_description="FX repair", currency=self.foreign.id,
        ))[0]
        # The API path: only the product given, the price and cost derived by the line.
        line = (await RepairOrderLine.create(
            repair_order=order.id, product_variant=self.variant.id, quantity=1.0,
        ))[0]
        line = await RepairOrderLine.filter(id=line.id).first()

        self.assertEqual(
            line.unit_price, 200.0,
            "100 home units is 200 foreign — the home figure relabelled is the bug",
        )
        self.assertEqual(
            line.cost, 80.0,
            "the cost converts too: margin subtracts it from revenue, so a cost left in the "
            "product's currency is subtracting a different unit of account",
        )
