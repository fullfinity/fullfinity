# SPDX-License-Identifier: Apache-2.0
"""`D('today')` is each row's company's today, compiled into the query.

It used to be the server's clock — `date.today()` inside the Q builder — so every "Overdue",
"Due Today" and "This Month" filter changed day at the server's midnight: 7pm in New York, the
next morning in Sydney. Now a row is compared with the date where ITS company is, or, for a
row (or model) with no company, the company being acted for — `company_today(record.company_id)`
applied per row. The date arithmetic has one implementation (`D.on`); the query only picks
each row's zone's answer, and these tests pin that the two agree.

Run: ./fullfinity-server -c config.yaml test --module core -k test_dynamic_dates
"""
from datetime import timedelta, timezone

from fullfinity.engine.base import as_company, company_today, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.Q import D, Q, QParseError
from fullfinity.engine.q_expression_utils import evaluate_parsed_q, parse_q_expression, validate_q_string
from fullfinity.engine.testing import TestCase

# 25 hours apart: whatever the hour, these two are on different calendar days.
AHEAD, BEHIND = "Pacific/Kiritimati", "Pacific/Pago Pago"

FORMS = [
    D("today"), D("today", days=-30), D("today", days=7), D("today", weeks=-2),
    D("today", months=-3), D("today", months=1), D("today", years=-1),
    D("start_of_week", 0), D("end_of_week", 0), D("start_of_week", -1),
    D("start_of_month", 0), D("end_of_month", 0), D("start_of_month", -1), D("end_of_month", -1),
    D("start_of_quarter", 0), D("end_of_quarter", 0), D("end_of_quarter", 1),
    D("start_of_year", 0), D("end_of_year", -1),
]


class TestDynamicDates(TestCase):
    async def _companies(self):
        Company = get_model("Company")
        ahead = (await Company.create(name="Day Ahead Co", timezone=AHEAD))[0]
        behind = (await Company.create(name="Day Behind Co", timezone=BEHIND))[0]
        env = env_ctx.get()
        self._selection = env.active_company_ids
        env.active_company_ids = set(self._selection) | {ahead.id, behind.id}
        return ahead, behind

    def _restore(self):
        env_ctx.get().active_company_ids = self._selection

    async def _holiday(self, day, company):
        Holiday = get_model("WorkScheduleHoliday")
        return (await Holiday.create(name=f"Day {day}", date_from=day, company=company))[0]

    async def _matching(self, *q, **kw):
        return {h.id for h in await get_model("WorkScheduleHoliday").filter(*q, **kw).all()}

    async def test_each_row_is_judged_on_its_own_companys_day(self):
        ahead, behind = await self._companies()
        try:
            a = await self._holiday(await company_today(ahead), ahead.id)
            b = await self._holiday(await company_today(behind), behind.id)
            ids = Q(id__in=[a.id, b.id])
            self.assertNotEqual(a.date_from, b.date_from, "the two companies are on different days")
            self.assertEqual(await self._matching(ids & Q(date_from=D("today"))), {a.id, b.id})
            self.assertEqual(await self._matching(ids & Q(date_from__lt=D("today"))), set())
            self.assertEqual(await self._matching(ids & Q(date_from__gte=D("today", days=1))), set())
            # A keyword filter is the same compiler.
            self.assertEqual(await self._matching(ids, date_from=D("today")), {a.id, b.id})
            # A filter string, as a saved filter or a view's filter carries it.
            from fullfinity.engine.q_expression_utils import eval_q

            self.assertEqual(await self._matching(ids & eval_q("Q(date_from=D('today'))")), {a.id, b.id})
        finally:
            self._restore()

    async def test_every_form_agrees_with_the_python_arithmetic(self):
        ahead, behind = await self._companies()
        try:
            for company in (ahead, behind):
                today = await company_today(company)
                row = await self._holiday(today, company.id)
                for day in FORMS:
                    expected = day.on(today)
                    await row.update(date_from=expected, date_to=expected)
                    self.assertEqual(await self._matching(Q(id=row.id) & Q(date_from=day)), {row.id},
                                     f"{day!r} in {company.timezone}: expected {expected}")
                    await row.update(date_from=expected + timedelta(days=1), date_to=expected + timedelta(days=1))
                    self.assertEqual(await self._matching(Q(id=row.id) & Q(date_from=day)), set(),
                                     f"{day!r} in {company.timezone}: matched the day after")
        finally:
            self._restore()

    async def test_a_row_without_a_company_takes_the_acting_companys_day(self):
        ahead, behind = await self._companies()
        try:
            shared = await self._holiday(await company_today(behind), None)
            with as_company(behind.id):
                self.assertEqual(await self._matching(Q(id=shared.id) & Q(date_from=D("today"))), {shared.id})
            with as_company(ahead.id):
                self.assertEqual(await self._matching(Q(id=shared.id) & Q(date_from=D("today"))), set())
        finally:
            self._restore()

    async def test_a_company_without_a_zone_is_on_utc(self):
        Company = get_model("Company")
        company = (await Company.create(name="No Zone Co"))[0]
        await Company.filter(id=company.id).update(timezone=None)
        env = env_ctx.get()
        selection = env.active_company_ids
        env.active_company_ids = set(selection) | {company.id}
        try:
            self.assertEqual(await company_today(company), D("today").on(
                __import__("datetime").datetime.now(timezone.utc).date()))
            row = await self._holiday(await company_today(company), company.id)
            self.assertEqual(await self._matching(Q(id=row.id) & Q(date_from=D("today"))), {row.id})
        finally:
            env.active_company_ids = selection

    async def test_now_is_an_instant(self):
        """`D('now')` is the current instant in the shape a stored Datetime holds (naive UTC) —
        not the server's local wall clock, which it used to be."""
        from fullfinity.engine.utils import utc_now

        now = D("now")
        self.assertIsNone(now.tzinfo)
        self.assertLess(abs((utc_now() - now).total_seconds()), 5)
        self.assertLess(abs((utc_now() + timedelta(days=2) - D("now", days=2)).total_seconds()), 5)

    async def test_a_rule_is_not_a_date(self):
        """Comparing the rule with a date has no answer — whose today? — so it refuses."""
        with self.assertRaises(QParseError):
            D("today") < __import__("datetime").date.today()

    async def test_in_memory_agrees_with_the_query(self):
        """A rule judged on records already loaded — `filtered()`, a freeze — answers what the
        query answers: each record on its own company's day."""
        ahead, behind = await self._companies()
        try:
            a = await self._holiday(await company_today(ahead), ahead.id)
            b = await self._holiday(await company_today(behind), behind.id)
            rows = await get_model("WorkScheduleHoliday").filter(id__in=[a.id, b.id]).all()
            for day in FORMS + [D("today", days=-1)]:
                in_query = await self._matching(Q(id__in=[a.id, b.id]) & Q(date_from=day))
                in_memory = {r.id for r in await rows.filtered(Q(date_from=day))}
                self.assertEqual(in_memory, in_query, f"{day!r}: memory and query disagree")
            self.assertEqual({r.id for r in await rows.filtered(Q(date_from=D("today")))}, {a.id, b.id})
            # The bare evaluator, as a freeze rule calls it: the record's company decides.
            parsed = parse_q_expression("Q(due__lt=D('today'))")
            self.assertIsInstance(parsed["value"], D)
            yesterday_there = (await company_today(behind)) - timedelta(days=1)
            record = {"due": yesterday_there, "company": behind.id}
            self.assertTrue(evaluate_parsed_q(parsed, lambda f: record[f]))
            record["due"] = await company_today(behind)
            self.assertFalse(evaluate_parsed_q(parsed, lambda f: record[f]))
        finally:
            self._restore()

    async def test_a_freeze_on_a_dynamic_date_loads(self):
        validate_q_string("Q(state='Posted') & Q(due__lt=D('today'))", model_name="Thing")

    async def test_the_zone_table_follows_every_change(self):
        """Create, re-zone, roll back: company_today and D() read the change at once, and a
        change that is rolled back is not remembered."""
        from fullfinity.engine.savepoint import savepoint

        Company = get_model("Company")
        env = env_ctx.get()
        company = (await Company.create(name="Rezoned Co", timezone=AHEAD))[0]
        self.assertEqual(env.company_zones()[company.id], AHEAD, "a new company is in the table")
        first = await company_today(company)
        await company.update(timezone=BEHIND)
        self.assertEqual(env.company_zones()[company.id], BEHIND)
        self.assertNotEqual(await company_today(company), first)
        try:
            async with savepoint():
                await company.update(timezone=AHEAD)
                raise RuntimeError("roll it back")
        except RuntimeError:
            pass
        self.assertEqual(env.company_zones()[company.id], BEHIND, "a rolled-back re-zoning stuck")

    async def test_moving_the_clock_moves_every_reader(self):
        ahead, behind = await self._companies()
        try:
            row = await self._holiday(await company_today(behind), behind.id)
            await row.update(date_from=row.date_from + timedelta(days=31), date_to=row.date_from + timedelta(days=31))
            self.assertEqual(await self._matching(Q(id=row.id) & Q(date_from=D("today"))), set())
            with self.move_clock(days=31):
                self.assertEqual(await company_today(behind), row.date_from)
                self.assertEqual(await self._matching(Q(id=row.id) & Q(date_from=D("today"))), {row.id})
        finally:
            self._restore()

    async def test_a_company_path_that_cannot_be_read_is_refused(self):
        from fullfinity.engine.exceptions import ConfigurationError
        from fullfinity.engine.fields import Char, ManyToOne
        from fullfinity.engine.Q import validate_company_path

        class Unreadable:
            __name__ = "Unreadable"
            _fields = {
                "label": Char(),
                "company": ManyToOne("Company", related_name="+", on_delete="SET NULL",
                                     related_field="label__company", store=False),
            }

        with self.assertRaises(ConfigurationError):
            validate_company_path(Unreadable, get_model)

    async def test_a_dynamic_date_is_a_comparison(self):
        Holiday = get_model("WorkScheduleHoliday")
        with self.assertRaises(QParseError):
            await Holiday.filter(Q(date_from__in=[D("today")])).all()
        with self.assertRaises(QParseError):
            await Holiday.filter(Q(name__icontains=D("today"))).all()
