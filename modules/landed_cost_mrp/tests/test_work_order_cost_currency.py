# SPDX-License-Identifier: Apache-2.0
"""A work order's cost is in the manufacturing order's currency, from the work centre's rate.

`WorkOrder.cost` is Monetary in `manufacturing_order__currency`; a work centre's
`cost_per_hour` is Monetary in the CENTRE's own currency. Both are set independently — a
plant costed in one currency can run work for an order denominated in another — so
multiplying hours by the rate and storing the result put the centre's currency on a field
labelled in the order's.

It matters more here than it looks: this cost is what a manufacturing order's total cost is
built from, which is what the finished goods are valued at.

The rate is deliberately 0.5 ("1 foreign = 0.5 home"), so a home figure DOUBLES — a ratio no
rounding produces by accident.

It lives in this bridge rather than in mrp because that is where both halves exist:
exchange rates are invoicing's, work orders are mrp's, and `landed_cost_mrp` is the module
that already depends on both. Putting it in mrp would have meant skipping it whenever mrp was
tested on its own — and a test that skips is a test that proves nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module landed_cost_mrp -k test_work_order_cost_currency
"""

from datetime import date, datetime

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class WorkOrderCostCurrencyTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Currency = get_model("Currency")
        CurrencyRate = get_model("CurrencyRate")

        cls.company = await get_user_company(None)
        await cls.company.fetch_related("currency")
        cls.home = cls.company.currency
        with elevate():
            cls.foreign = await (
                Currency.filter(name__neq=cls.home.name).include_archived().first()
            )
            if cls.foreign and not cls.foreign.active:
                await cls.foreign.update(active=True)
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

        # The centre bills 60 an hour in the HOME currency.
        cls.work_center = (await get_model("WorkCenter").create(
            name="FX Work Centre", cost_per_hour=60.0, currency=cls.home.id,
        ))[0]
        cls.product = (await get_model("Product").create(name="WO FX Product"))[0]
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()
        cls.bom = (await get_model("Bom").create(product=cls.product.id, quantity=1.0))[0]

    async def test_the_cost_converts_from_the_centres_currency_to_the_orders(self):
        ManufacturingOrder = get_model("ManufacturingOrder")
        WorkOrder = get_model("WorkOrder")

        # The order is denominated in the FOREIGN currency.
        mo = (await ManufacturingOrder.create(
            product_variant=self.variant.id, bom=self.bom.id, quantity=1.0,
            currency=self.foreign.id,
        ))[0]
        wo = (await WorkOrder.create(
            manufacturing_order=mo.id, work_center=self.work_center.id,
            name="FX Operation",
        ))[0]

        # Two hours of REAL worked time. `actual_duration` is itself a stored calculated
        # field — it is summed from time logs, or derived from actual_start/actual_end — so
        # assigning it directly is overwritten by its own compute the moment anything
        # recomputes, and the work order would be costed against a duration it does not have.
        await wo.update(
            actual_start=datetime(2026, 1, 1, 9, 0),
            actual_end=datetime(2026, 1, 1, 11, 0),
        )
        wo = await WorkOrder.filter(id=wo.id).first()
        self.assertEqual(wo.actual_duration, 120.0, "the fixture must really be two hours")

        # 2h x 60 home = 120 home = 240 foreign.
        self.assertEqual(
            wo.cost, 240.0,
            "the centre bills 60/hour in the home currency and the order is denominated in "
            "the foreign one, so two hours is 240 there — 120.0 would mean the rate was "
            "multiplied out and used as-is against a differently-denominated order",
        )
