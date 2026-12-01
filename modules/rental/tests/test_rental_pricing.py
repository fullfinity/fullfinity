# SPDX-License-Identifier: Apache-2.0
"""Duration pricing — the cheapest decomposition, not a naive ceil.

`cheapest_rental_price` is the module's one piece of real arithmetic, and it is
the piece a customer disputes on an invoice. The rule it implements is the
real-world billing rule: the customer is charged for *coverage*, so a 6-day
rental may legitimately be billed as one Week when the weekly rate is cheaper
than six daily rates — and a 9-day rental as Week + 2 Days or as two Weeks,
whichever costs less.

A naive implementation (ceil against a single tier) gets both of those wrong in
opposite directions, so these tests pin the decomposition itself rather than
just "a number came back".

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_pricing
"""

from fullfinity.engine.base import get_model, ValidationError
from fullfinity.engine.testing import TestCase
from fullfinity.modules.rental.models.rental_pricing import (
    PERIOD_HOURS,
    cheapest_rental_price,
)

HOUR, DAY, WEEK, MONTH = 1, 24, 24 * 7, 24 * 30


class TestCheapestRentalPrice(TestCase):
    """Pure function — no database, no fixtures, exhaustive on the edges."""

    async def test_no_tiers_returns_none_so_the_caller_can_fall_back(self):
        self.assertIsNone(cheapest_rental_price([], 48))
        self.assertIsNone(cheapest_rental_price([(0, 10.0)], 48), "a zero-length tier is not a tier")

    async def test_zero_and_negative_duration_cost_nothing(self):
        tiers = [(DAY, 50.0)]
        self.assertEqual(cheapest_rental_price(tiers, 0), 0.0)
        self.assertEqual(cheapest_rental_price(tiers, -5), 0.0)

    async def test_exact_single_period(self):
        self.assertEqual(cheapest_rental_price([(DAY, 50.0)], 24), 50.0)

    async def test_partial_period_rounds_up_to_a_whole_period(self):
        """Half a day still costs a day when Day is the only tier."""
        self.assertEqual(cheapest_rental_price([(DAY, 50.0)], 12), 50.0)
        self.assertEqual(cheapest_rental_price([(DAY, 50.0)], 25), 100.0)

    async def test_repeats_the_only_tier(self):
        self.assertEqual(cheapest_rental_price([(DAY, 50.0)], 72), 150.0)

    async def test_prefers_the_cheaper_longer_tier_over_repeats(self):
        """6 days at $50/day = $300, but a Week is $250 — bill the week.
        This is the case a naive per-tier ceil overcharges."""
        tiers = [(DAY, 50.0), (WEEK, 250.0)]
        self.assertEqual(cheapest_rental_price(tiers, 6 * 24), 250.0)

    async def test_prefers_repeats_when_the_longer_tier_is_not_worth_it(self):
        """2 days at $50 = $100 beats a $250 week — don't blindly round up."""
        tiers = [(DAY, 50.0), (WEEK, 250.0)]
        self.assertEqual(cheapest_rental_price(tiers, 2 * 24), 100.0)

    async def test_mixes_tiers_for_the_cheapest_total(self):
        """9 days: Week + 2 Days = 250 + 100 = 350, vs two Weeks = 500."""
        tiers = [(DAY, 50.0), (WEEK, 250.0)]
        self.assertEqual(cheapest_rental_price(tiers, 9 * 24), 350.0)

    async def test_overshooting_with_one_long_period_can_win(self):
        """13 days: Week + 6 Days = 550, but two Weeks = 500. Covering *more*
        than the window is allowed and is sometimes the cheaper answer."""
        tiers = [(DAY, 50.0), (WEEK, 250.0)]
        self.assertEqual(cheapest_rental_price(tiers, 13 * 24), 500.0)

    async def test_three_tier_ladder(self):
        """A month of hire should take the monthly rate, not 30 daily ones."""
        tiers = [(HOUR, 10.0), (DAY, 50.0), (WEEK, 250.0), (MONTH, 800.0)]
        self.assertEqual(cheapest_rental_price(tiers, 30 * 24), 800.0)

    async def test_hourly_tier_covers_a_short_window(self):
        tiers = [(HOUR, 10.0), (DAY, 50.0)]
        self.assertEqual(cheapest_rental_price(tiers, 3), 30.0)
        self.assertEqual(cheapest_rental_price(tiers, 6), 50.0, "6 hourly beats a day? no — day is cheaper")

    async def test_sub_second_clock_noise_is_not_billed_as_an_extra_hour(self):
        """A window built from real timestamps is rarely exactly N hours. The
        tolerance exists so 72h + a few microseconds isn't a 73rd hour."""
        tiers = [(HOUR, 10.0)]
        self.assertEqual(cheapest_rental_price(tiers, 72.00000001), 720.0)
        self.assertEqual(
            cheapest_rental_price(tiers, 72.5), 730.0,
            "a genuine part-hour still rounds up",
        )

    async def test_very_long_rental_falls_back_to_proportional_pricing(self):
        """Above the DP horizon the answer must still be finite and sane rather
        than hanging on a multi-million-entry table."""
        tiers = [(DAY, 50.0), (MONTH, 800.0)]
        four_years = 24 * 366 * 4
        price = cheapest_rental_price(tiers, four_years)
        self.assertIsNotNone(price)
        self.assertGreater(price, 0)
        # Cheapest per-hour tier is the month; whole months covering the window.
        import math
        self.assertEqual(price, math.ceil(four_years / MONTH) * 800.0)

    async def test_period_hours_table_is_the_canonical_mapping(self):
        self.assertEqual(PERIOD_HOURS["Hour"], 1)
        self.assertEqual(PERIOD_HOURS["Day"], 24)
        self.assertEqual(PERIOD_HOURS["Week"], 168)
        self.assertEqual(PERIOD_HOURS["Month"], 720)


class TestRentalPricingModel(TestCase):
    async def setUp(self):
        self.Product = get_model("Product")
        self.RentalPricing = get_model("RentalPricing")

    async def _product(self, **vals):
        vals.setdefault("name", "Test Excavator")
        vals.setdefault("is_rentable", True)
        return (await self.Product.create(**vals))[0]

    async def test_period_hours_is_derived_from_the_period(self):
        product = await self._product()
        row = (await self.RentalPricing.create(
            product=product.id, period="Week", price=250.0
        ))[0]
        row = await self.RentalPricing.filter(id=row.id).first()
        self.assertEqual(row.period_hours, 168)

    async def test_changing_the_period_repoints_period_hours(self):
        product = await self._product()
        row = (await self.RentalPricing.create(
            product=product.id, period="Day", price=50.0
        ))[0]
        await row.update(period="Month")
        row = await self.RentalPricing.filter(id=row.id).first()
        self.assertEqual(row.period_hours, 720)

    async def test_negative_price_is_refused(self):
        product = await self._product()
        with self.assertRaises(ValidationError):
            await self.RentalPricing.create(product=product.id, period="Day", price=-1.0)


class TestProductRentalPrice(TestCase):
    async def setUp(self):
        self.Product = get_model("Product")
        self.RentalPricing = get_model("RentalPricing")

    async def _product(self, tiers=(), sale_price=0.0, **vals):
        vals.setdefault("name", "Rentable Item")
        vals.setdefault("is_rentable", True)
        vals.setdefault("sale_price", sale_price)
        product = (await self.Product.create(**vals))[0]
        for period, price in tiers:
            await self.RentalPricing.create(product=product.id, period=period, price=price)
        return await self.Product.filter(id=product.id).first()

    async def test_price_resolves_against_the_configured_tiers(self):
        product = await self._product(tiers=[("Day", 50.0), ("Week", 250.0)])
        self.assertEqual(await product.get_rental_price(6 * 24), 250.0)

    async def test_unpriced_rentable_product_prorates_the_sale_price_by_day(self):
        """A product flagged rentable but never priced must quote something sane
        rather than zero — a zero-priced quote is the bug that goes out the door."""
        product = await self._product(sale_price=80.0)
        self.assertEqual(await product.get_rental_price(72), 240.0, "3 days at the sale price")

    async def test_fallback_charges_a_minimum_of_one_day(self):
        product = await self._product(sale_price=80.0)
        self.assertEqual(await product.get_rental_price(2), 80.0)
        self.assertEqual(await product.get_rental_price(0), 80.0)

    async def test_fallback_absorbs_window_noise(self):
        """A clean 3-day window must not bill as 4 days because of float dust."""
        product = await self._product(sale_price=80.0)
        self.assertEqual(await product.get_rental_price(72.0000001), 240.0)

    async def test_daily_rate_is_the_day_tier_when_priced(self):
        product = await self._product(tiers=[("Day", 45.0), ("Week", 250.0)])
        self.assertEqual(await product.rental_daily_rate(), 45.0)

    async def test_daily_rate_derives_from_a_longer_tier_when_no_day_tier(self):
        """Late fees are based on the daily rate, so it must resolve even for a
        product priced only by the week."""
        product = await self._product(tiers=[("Week", 250.0)])
        self.assertEqual(await product.rental_daily_rate(), 250.0)
