# SPDX-License-Identifier: Apache-2.0
"""Rental → Reports → Utilization: the share of the period each rentable product was on rent.

Time on rent is each reservation's window clipped to the period: the booked window until the
goods go out, then what actually happened — picked up early, returned early, or still out
past the end. A cancelled hold never counts.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_utilization
"""
from datetime import timedelta

from fullfinity.engine.base import company_day_start, company_today, get_model
from fullfinity.engine.utils import round_float, utc_now
from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


def _naive(moment):
    return moment.replace(tzinfo=None)


class RentalUtilizationTest(RentalTestBase):
    async def setUp(self):
        await super().setUp()
        self.Utilization = get_model("RentalUtilization")
        # "Last 30 Days" starts at the company's midnight 29 days ago and runs to now.
        self.period_start = _naive(await company_day_start((await company_today()) - timedelta(days=29)))
        self.category = (await get_model("ProductCategory").create(name="Utilization Test Gear"))[0]

    async def _product(self, name, units):
        variant = await self._rentable(name=name, quantity=units)
        await (await self.Product.filter(id=variant.product_id).first()).update(category=self.category.id)
        return variant

    async def _hold(self, variant, start, end, state="Reserved", qty=1.0, order=None):
        await self.RentalReservation.create(
            product_variant=variant.id, quantity=qty, date_from=start, date_to=end,
            state=state, rental_order=order.id if order else None,
        )

    async def _report(self, period="Last 30 Days", category=None):
        figures = await self.Utilization._compute(period, category or self.category.id)
        return figures, {row["id"]: row for row in figures["by_product"]}

    async def test_time_on_rent_is_clipped_to_the_period(self):
        variant = await self._product("Clipped Lift", units=2)
        # 10 days before the period began until 2 days into it: only the 2 days count.
        await self._hold(variant, self.period_start - timedelta(days=10), self.period_start + timedelta(days=2))
        # A cancelled hold inside the period occupied nothing.
        await self._hold(variant, self.period_start + timedelta(days=5), self.period_start + timedelta(days=9),
                         state="Cancelled")

        figures, rows = await self._report()
        row = rows[variant.id]
        self.assertEqual(row["unit_days"], 2.0)
        self.assertEqual(row["units"], 2.0)
        span = (utc_now() - self.period_start).total_seconds()
        self.assertAlmostEqual(row["utilization"], round_float(2 * 86400 / (2 * span) * 100, 1), places=1)
        self.assertEqual(figures["unit_days_on_rent"], 2.0)
        self.assertAlmostEqual(figures["utilization"], round_float(2 * 86400 / (2 * span) * 100, 1), places=1)

    async def test_what_happened_replaces_the_booking(self):
        now = utc_now().replace(microsecond=0)
        overdue_variant = await self._product("Overdue Mixer", units=1)
        early_variant = await self._product("Early Return Saw", units=1)

        # Picked up 5 days ago, due back 2 days ago and still out: on rent until now.
        overdue, _ = await self._order(variant=overdue_variant, start=now - timedelta(days=5),
                                       end=now - timedelta(days=2))
        await overdue.update(picked_up_at=now - timedelta(days=5))
        await self._hold(overdue_variant, now - timedelta(days=5), now - timedelta(days=2),
                         state="Picked Up", order=overdue)

        # Booked for 6 days, brought back after 1: on rent for that 1 day.
        early, _ = await self._order(variant=early_variant, start=now - timedelta(days=10),
                                     end=now - timedelta(days=4))
        await early.update(picked_up_at=now - timedelta(days=10), returned_at=now - timedelta(days=9))
        await self._hold(early_variant, now - timedelta(days=10), now - timedelta(days=4),
                         state="Returned", order=early)

        _figures, rows = await self._report()
        self.assertAlmostEqual(rows[overdue_variant.id]["unit_days"], 5.0, places=1)
        self.assertEqual(rows[early_variant.id]["unit_days"], 1.0)

    async def test_an_idle_product_is_listed_at_zero(self):
        busy = await self._product("Busy Drill", units=1)
        idle = await self._product("Idle Drill", units=3)
        await self._hold(busy, self.period_start + timedelta(days=1), self.period_start + timedelta(days=4))

        figures, rows = await self._report()
        self.assertEqual(rows[idle.id]["utilization"], 0.0)
        self.assertEqual(rows[idle.id]["unit_days"], 0.0)
        self.assertEqual(figures["idle_products"], 1)
        self.assertEqual(figures["units_for_rent"], 4.0)
        # Ranked busiest first, and the category rolls both up.
        self.assertEqual(figures["by_product"][0]["id"], busy.id)
        self.assertEqual([c["id"] for c in figures["by_category"]], [self.category.id])

    async def test_the_category_filter_includes_its_subcategories(self):
        child = (await get_model("ProductCategory").create(name="Utilization Sub Gear", parent=self.category.id))[0]
        variant = await self._rentable(name="Sub Category Pump", quantity=1)
        await (await self.Product.filter(id=variant.product_id).first()).update(category=child.id)
        other = await self._rentable(name="Uncategorised Pump", quantity=1)

        _figures, rows = await self._report()
        self.assertIn(variant.id, rows)
        self.assertNotIn(other.id, rows)

    async def test_the_period_compares_with_the_one_before(self):
        variant = await self._product("Compared Crane", units=1)
        # On rent for the whole of the period before (the 30 days before this one) and idle now.
        await self._hold(variant, self.period_start - timedelta(days=30), self.period_start)

        figures, _rows = await self._report()
        self.assertEqual(figures["utilization"], 0.0)
        self.assertEqual(figures["utilization_before"], 100.0)

    async def test_the_screen_opens_and_a_row_opens_its_product(self):
        from fullfinity.engine.action_builder import get_action

        variant = await self._product("Openable Generator", units=1)
        self.assertTrue(await get_action(identifier="rental_utilization_action"))
        defaults = await self.Utilization._default_get({})
        self.assertIn("utilization_before", defaults)
        self.assertIn(variant.id, {row["id"] for row in defaults["by_product"]})

        report = await self.Utilization.new({})
        action = await report.action_open_product(item_id=variant.id)
        self.assertEqual(action["record_id"], variant.product_id)
        self.assertEqual(action["model"], "Product")
        self.assertTrue(await report.action_open_category(item_id=self.category.id))
