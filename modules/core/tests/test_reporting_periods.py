# SPDX-License-Identifier: Apache-2.0
"""Reporting periods: one list, one rule for "the period before", one way to compute a figure and
its earlier value — and no overview carrying its own copy of any of them.

Two overviews had each kept their own list of periods and had already drifted (one offered "Last
12 Months", the other did not); every other overview fixed its figures to the calendar month with
no comparison at all. A hand-rolled `<figure>_before`, or a `period` Selection of an overview's
own, is how that comes back, and nothing raises when it does — so it is pinned here.

Run: ./fullfinity-server -c config.yaml test --module core -k reporting_periods
"""
import inspect
from datetime import date

from fullfinity.engine.base import Float, Integer, Model, Monetary, Selection
from fullfinity.engine.models import _registered_models
from fullfinity.engine.periods import PERIODS, compared, period
from fullfinity.engine.testing import TestCase


class TestReportingPeriods(TestCase):
    async def test_rolling_periods_end_today_and_compare_with_the_same_length_before(self):
        window = await period("Last 7 Days", today=date(2026, 11, 26))
        self.assertEqual((window.start, window.end), (date(2026, 11, 20), date(2026, 11, 27)))
        self.assertEqual((window.before.start, window.before.end), (date(2026, 11, 13), date(2026, 11, 20)))

    async def test_a_calendar_period_compares_with_the_same_stretch_of_the_one_before(self):
        # 1-26 November against 1-26 October: never 26 days against a whole month.
        window = await period("This Month", today=date(2026, 11, 26))
        self.assertEqual((window.start, window.end), (date(2026, 11, 1), date(2026, 11, 27)))
        self.assertEqual((window.before.start, window.before.end), (date(2026, 10, 1), date(2026, 10, 27)))
        # On the 31st, the month before is clipped to its own end rather than spilling into this one.
        march = await period("This Month", today=date(2026, 3, 31))
        self.assertEqual((march.before.start, march.before.end), (date(2026, 2, 1), date(2026, 3, 1)))
        quarter = await period("This Quarter", today=date(2026, 11, 26))
        self.assertEqual((quarter.start, quarter.before.start), (date(2026, 10, 1), date(2026, 7, 1)))
        year = await period("This Year", today=date(2026, 11, 26))
        self.assertEqual((year.before.start, year.before.end), (date(2025, 1, 1), date(2025, 11, 27)))

    async def test_a_figure_and_its_earlier_value_are_counted_by_the_same_code(self):
        seen = []

        async def figures(window):
            seen.append(window.start)
            return {"orders": window.days}

        result = await compared("Last 30 Days", figures, today=date(2026, 11, 26))
        self.assertEqual(result, {"orders": 30, "orders_before": 30})
        self.assertEqual(len(seen), 2)

    async def test_a_trend_covers_the_whole_period_at_a_readable_grain(self):
        # A month by day, a quarter by Monday-started week, a year by month — every point
        # present, an empty one as zero, finer rows added into the point they fall in.
        month = await period("Last 30 Days", today=date(2026, 11, 26))
        rows = month.trend({date(2026, 11, 26): {"Count": 2}}, ("Count",))
        self.assertEqual(len(rows), 30)
        self.assertEqual((rows[0]["Count"], rows[-1]["Count"]), (0, 2))

        quarter = await period("Last 90 Days", today=date(2026, 11, 26))
        self.assertEqual(quarter.grain, "week")
        self.assertTrue(all(point.weekday() == 0 for point in quarter.buckets()))
        rows = quarter.trend({date(2026, 11, 23): {"Count": 1}, date(2026, 11, 26): {"Count": 2}}, ("Count",))
        self.assertEqual(rows[-1]["Count"], 3)

        year = await period("Last 12 Months", today=date(2026, 11, 26))
        self.assertEqual(year.grain, "month")
        self.assertEqual((year.buckets()[0], year.buckets()[-1]), (date(2025, 11, 1), date(2026, 11, 1)))

    def test_no_overview_draws_a_trend_fixed_at_thirty_days(self):
        # The hand-rolled "last 30 days, one point a day" chart sat beside the Period picker on
        # five overviews and never moved with it. A screen with a period draws its trend over
        # that period (`Period.trend`).
        offenders = [
            model.__name__ for model in _registered_models
            if model._transient and model._compared_figures
            and "timedelta(days=29)" in inspect.getsource(model)
        ]
        self.assertEqual(offenders, [], "draw the trend with `(await period(...)).trend(...)`")

    def test_the_flag_declares_the_period_and_an_earlier_field_of_the_same_kind(self):
        class PeriodProbe(Model):
            _verbose_name = "Period Probe"
            _transient = True
            _compared_figures = ("count", "amount", "rate")
            _default_period = "This Quarter"
            count = Integer(store=False, description="Count")
            amount = Monetary(store=False, currency_field="currency", description="Amount")
            rate = Float(store=False, precision=1, description="Rate")

        try:
            fields = PeriodProbe._fields
            self.assertIsInstance(fields["period"], Selection)
            self.assertEqual(list(fields["period"].choices), list(PERIODS))
            self.assertIsInstance(fields["count_before"], Integer)
            self.assertIsInstance(fields["amount_before"], Monetary)
            self.assertEqual(fields["amount_before"].currency_field, "currency")
            self.assertEqual(fields["rate_before"].precision, 1)
        finally:
            if PeriodProbe in _registered_models:
                _registered_models.remove(PeriodProbe)

    def test_a_figure_that_is_not_a_number_is_refused(self):
        with self.assertRaises(ValueError):
            class BadProbe(Model):
                _verbose_name = "Bad Probe"
                _transient = True
                _compared_figures = ("label",)
                label = Integer  # not a field instance
        for model in list(_registered_models):
            if model.__name__ == "BadProbe":
                _registered_models.remove(model)

    def test_no_overview_hand_rolls_its_periods_or_earlier_values(self):
        offenders = []
        for model in _registered_models:
            if not model._transient:
                continue
            fields = model._fields
            name = model.__name__
            period_field = fields.get("period")
            if isinstance(period_field, Selection) and list(period_field.choices) != list(PERIODS):
                offenders.append(f"{name}.period has its own list of periods")
            for field_name, field in fields.items():
                if field_name.endswith("_before") and field_name[:-7] in fields and not field.compared_from:
                    offenders.append(f"{name}.{field_name} is declared by hand")
        self.assertEqual(offenders, [], "use _compared_figures and periods.compared (engine/periods.py)")
