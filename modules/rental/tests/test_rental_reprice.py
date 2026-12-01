# SPDX-License-Identifier: Apache-2.0
"""A rental order's window and its currency both reach the lines.

Two ways a rental line's price can be left behind:

  * **The window.** The whole order rents for one window, and the rate is chosen by its
    duration — so extending a three-day booking to a week must re-rate every line. The form
    effect did this already; the write path (API, imports, a bridge shortening a booking) did
    not, and the derived figures were never driven, so the rates redrew while the line
    subtotals and the order total stayed at the old window's.

  * **The currency.** A rental rate and a deposit are quoted in the currency the PRODUCT was
    priced in, while `unit_price` and `deposit_unit` are Monetary in `order__currency`.
    Assigning them verbatim put the product's numbers on lines labelled in another currency —
    the same figures asserting a different amount, and the deposit is money the customer
    actually hands over.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_reprice
"""

from datetime import date, datetime, timedelta

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.testing import TestCase

from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


class WindowRepriceTest(RentalTestBase):

    async def test_extending_the_window_reprices_through_the_write_path(self):
        """The API/import path, which the form effect never covers."""
        variant = await self._rentable(daily=50.0)
        order, _ = await self._order(variant=variant, qty=1.0, end=self.start + timedelta(days=3))
        order = await self._reload(order)
        self.assertEqual(order.rental_subtotal, 150.0, "3 days at 50")

        await order.update(rental_end=self.start + timedelta(days=5))

        order = await self._reload(order)
        self.assertEqual(
            order.rental_subtotal, 250.0,
            "5 days at 50 — a total still charging for three is the window left behind",
        )

    async def test_resubmitting_the_same_window_leaves_an_agreed_rate_alone(self):
        """The form re-sends both dates on every save; only a real move re-rates."""
        variant = await self._rentable(daily=50.0)
        order, _ = await self._order(variant=variant, qty=1.0)
        line = await self._line(order)
        await line.update(unit_price=20.0)   # a rate agreed by hand

        await order.update(rental_start=self.start, rental_end=self.end)

        line = await self._line(order)
        self.assertEqual(line.unit_price, 20.0, "an unchanged window overwrote an agreed rate")


class RentalCurrencyTest(RentalTestBase):

    async def setUp(self):
        await super().setUp()
        CurrencyRate = get_model("CurrencyRate")
        self.company = await get_user_company(None)
        await self.company.fetch_related("currency")
        with elevate():
            self.foreign = await (
                self.Currency.filter(name__neq=self.company.currency.name)
                .include_archived().first()
            )
            if self.foreign and not self.foreign.active:
                await self.foreign.update(active=True)
            # 1 foreign unit = 0.5 home units, so a home price doubles when quoted in it.
            # Upserted: (currency, company, date) is unique and today's row is contended.
            existing = await CurrencyRate.filter(
                currency=self.foreign.id, company=self.company.id, date=date.today()
            ).first()
            if existing:
                await existing.update(rate=0.5)
            else:
                await CurrencyRate.create(
                    currency=self.foreign.id, company=self.company.id,
                    rate=0.5, date=date.today(),
                )
        # The base helper builds every order in `self.currency`; point it at the foreign one
        # so these orders are genuinely denominated in a currency the products are not.
        self.currency = self.foreign

    async def test_the_rate_and_the_deposit_are_quoted_in_the_orders_currency(self):
        variant = await self._rentable(daily=50.0, deposit=200.0)
        order, _ = await self._order(
            variant=variant, qty=1.0, end=self.start + timedelta(days=1)
        )

        line = await self._line(order)
        self.assertEqual(
            line.unit_price, 100.0,
            "50 home units is 100 foreign — the home figure relabelled is the bug",
        )
        self.assertEqual(
            line.deposit_unit, 400.0,
            "the deposit converts too: it is money the customer actually hands over",
        )
