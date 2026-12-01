# SPDX-License-Identifier: Apache-2.0
"""Inventory money is expressed in the currency the record holding it is denominated in.

Two crossings live in inventory, and both are between currencies that are set independently
of each other:

  * A **transfer move**'s `unit_cost` is valued in the move's currency, while a variant's cost
    is in the product's.
  * A **scrap order**'s `total_cost` is in the scrap order's currency, while the move it reads
    that figure from carries its own.

These tests live in this bridge because that is where both halves exist: exchange rates are
invoicing's and moves are inventory's, and `inventory_accounting` already depends on both.
Putting them in inventory would mean skipping whenever inventory is tested alone — and a test
that skips proves nothing.

The rate is deliberately 0.5 ("1 foreign = 0.5 home"), so a home figure DOUBLES: a ratio no
rounding produces by accident, so these cannot pass because the conversion quietly did
nothing.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory_accounting -k test_inventory_currency
"""

from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase


class InventoryCurrencyTest(TestCase):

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

        warehouse = await get_model("Warehouse").filter().first()
        await warehouse.fetch_related("location_stock")
        cls.location = warehouse.location_stock

        # Costed at 100 in the HOME currency.
        product = (await get_model("Product").create(
            name="Inventory FX Item", cost_price=100.0, currency=cls.home.id,
        ))[0]
        cls.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def test_a_scrap_order_states_the_moves_cost_in_ITS_currency(self):
        ScrapOrder = get_model("ScrapOrder")
        TransferMove = get_model("TransferMove")

        move = (await TransferMove.create(
            product_variant=self.variant.id, quantity=2.0,
            location_from=self.location.id, move_type="Scrap",
            move_date=date.today(), unit_cost=50.0, currency=self.home.id,
        ))[0]
        scrap = (await ScrapOrder.create(
            product_variant=self.variant.id, quantity=2.0,
            source_location=self.location.id, reason="Damaged",
            currency=self.foreign.id, transfer_move=move.id,
        ))[0]

        await scrap.compute_total_cost()

        # The move totals 100 home units; the scrap order is denominated in the foreign one.
        self.assertEqual(
            scrap.total_cost, 200.0,
            "100.0 here means the move's figure was copied onto a record denominated in "
            "another currency",
        )
