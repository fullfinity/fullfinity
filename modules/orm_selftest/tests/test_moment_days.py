# SPDX-License-Identifier: Apache-2.0
"""A date-and-time field compared with a DAY is judged on the company's day.

A stored moment is naive UTC. Compared with a bare date, the database read the date as UTC
midnight, so "created today" in New York included last night, and every overview figure over a
timestamp (`created_date__gte=window.start`) started its period at UTC midnight. A day is the
company's — the one being acted for, one boundary for the whole query, so a figure is the same
for everyone who reads it and an index on the column still serves the range.

The query (both filter paths), the in-memory evaluator (`filtered()`, freeze and record rules)
and day grouping (`DateTrunc`) must give that one answer. The browser's port is pinned by the
generated fixture (core `test_dynamic_dates_browser_fixture`).

Run: ./fullfinity-server -c config.yaml test --module orm_selftest -k test_moment_days
"""
from datetime import date, datetime, timedelta

from fullfinity.engine.base import Count, as_company, company_today, get_model, utc_now
from fullfinity.engine.Q import D, DateTrunc, Q, QParseError, moment_day
from fullfinity.engine.testing import TestCase

# UTC+14: 10:30 UTC on the 25th is already 00:30 on the 26th there.
ZONE = "Pacific/Kiritimati"
DAY = date(2026, 11, 26)
EARLY = datetime(2026, 11, 25, 10, 30)    # the 26th there, the 25th in UTC
LATE = datetime(2026, 11, 26, 10, 30)     # the 27th there, the 26th in UTC
BEFORE = datetime(2026, 11, 25, 9, 30)    # 23:30 on the 25th there


class TestMomentAgainstADay(TestCase):
    async def setUp(self):
        self.company = (await get_model("Company").create(name="Moment Day Co", timezone=ZONE))[0]
        Scalar = get_model("OrmScalar")
        made = await Scalar.create([
            {"name": "before", "start_time": BEFORE},
            {"name": "early", "start_time": EARLY},
            {"name": "late", "start_time": LATE},
            {"name": "never"},
        ])
        self.ids = [r.id for r in made]

    async def _names(self, **condition):
        Scalar = get_model("OrmScalar")
        mine = Q(id__in=self.ids)
        by_q = sorted(r.name for r in await Scalar.filter(mine & Q(**condition)).all())
        by_kwargs = sorted(r.name for r in await Scalar.filter(mine).filter(**condition).all())
        page = await Scalar.filter(mine).all()
        in_memory = sorted(r.name for r in await page.filtered(Q(**condition)))
        self.assertEqual(by_q, by_kwargs, f"the two filter paths disagree on {condition}")
        self.assertEqual(by_q, in_memory, f"the query and the in-memory evaluator disagree on {condition}")
        return by_q

    async def test_every_comparison_draws_the_companys_day(self):
        with as_company(self.company.id):
            self.assertEqual(await self._names(start_time=DAY), ["early"])
            self.assertEqual(await self._names(start_time__gte=DAY), ["early", "late"])
            self.assertEqual(await self._names(start_time__gt=DAY), ["late"])
            self.assertEqual(await self._names(start_time__lt=DAY), ["before"])
            self.assertEqual(await self._names(start_time__lte=DAY), ["before", "early"])
            # An empty moment is not ON the day — the same answer as every other evaluator.
            self.assertEqual(await self._names(start_time__neq=DAY), ["before", "late", "never"])

    async def test_a_day_written_as_text_is_the_same_day(self):
        with as_company(self.company.id):
            self.assertEqual(await self._names(start_time__gte=DAY.isoformat()), ["early", "late"])

    async def test_a_dynamic_date_is_the_acting_companys_today(self):
        Scalar = get_model("OrmScalar")
        now = utc_now()
        made = await Scalar.create([
            {"name": "now", "start_time": now},
            {"name": "a day ago", "start_time": now - timedelta(days=1)},
        ])
        mine = Q(id__in=[r.id for r in made])
        with as_company(self.company.id):
            self.assertEqual(moment_day(now), await company_today())
            today = sorted(r.name for r in await Scalar.filter(mine & Q(start_time=D("today"))).all())
            past = sorted(r.name for r in await Scalar.filter(mine & Q(start_time__lt=D("today"))).all())
        self.assertEqual(today, ["now"])
        self.assertEqual(past, ["a day ago"])

    async def test_a_list_of_days_is_refused(self):
        with as_company(self.company.id):
            with self.assertRaises(QParseError):
                await get_model("OrmScalar").filter(start_time__in=[DAY]).all()

    async def test_grouping_by_day_uses_the_same_day(self):
        """A chart's bars and its figures cover the same days: `DateTrunc` buckets a moment on
        the company's day, the boundary a filter draws."""
        Scalar = get_model("OrmScalar")
        with as_company(self.company.id):
            rows = await (
                Scalar.filter(Q(id__in=self.ids) & Q(start_time__isnull=False))
                .order_by()
                .annotate(day=DateTrunc("day", "start_time"), total=Count("id"))
                .group_by("day")
                .all()
            )
        by_day = {(r["day"].date() if isinstance(r["day"], datetime) else r["day"]): int(r["total"]) for r in rows}
        self.assertEqual(by_day, {date(2026, 11, 25): 1, DAY: 1, date(2026, 11, 27): 1})

    async def test_a_date_field_is_untouched(self):
        """A DATE field stays a calendar date: the rule is only for a moment against a day."""
        Scalar = get_model("OrmScalar")
        made = await Scalar.create(name="dated", start_date=DAY)
        with as_company(self.company.id):
            found = await Scalar.filter(Q(id=made[0].id) & Q(start_date=DAY)).count()
        self.assertEqual(found, 1)
