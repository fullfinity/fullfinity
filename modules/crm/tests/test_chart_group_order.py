# SPDX-License-Identifier: Apache-2.0
"""A chart's groups come back in order: days in time order, names alphabetically.

The chart query groups and never sorted, so its groups arrived in whatever order the
database hashed them — a sales chart by day read 8 Jul, 7 Sep, 31 Aug, 30 Aug, 9 Apr…, and
the same question could come back in a different order on a reload.

Run with:
    ./fullfinity-server -c config.yaml test --module crm -k "test_chart_group_order"
"""

from datetime import date

from fullfinity.engine.api.api import fetch_model_data
from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import get_registry
from fullfinity.engine.testing import TestCase


class TestChartGroupOrder(TestCase):
    async def _chart(self, group_fields, names):
        rows, _ = await fetch_model_data(
            "CrmLead",
            filter_str=f"Q(name__in={names!r})",
            group_fields=group_fields,
            measure="id",
            mode="count",
            model_registry=get_registry("CrmLead"),
        )
        return rows

    async def test_days_run_in_time_order(self):
        CrmLead = get_model("CrmLead")
        days = [date(2026, 9, 7), date(2026, 7, 8), date(2026, 8, 31), date(2026, 4, 9), date(2026, 8, 27)]
        names = [f"Order-{index}" for index in range(len(days))]
        await CrmLead.create([{"name": name, "date_closed": day} for name, day in zip(names, days)])
        # One lead with no date: an empty group goes last, after every real day.
        await CrmLead.create(name="Order-blank")

        rows = await self._chart([{"field": "date_closed", "interval": "day"}], names + ["Order-blank"])
        self.assertEqual(len(rows), 6)
        # The empty group goes last, after every real day.
        self.assertTrue(rows[-1]["label_missing"])
        # Each label names its day; in calendar order they are April 9, July 8, August 27,
        # August 31, September 7.
        labels = [row["label"] for row in rows[:-1]]
        self.assertEqual(len(set(labels)), 5)
        for position, day in enumerate(sorted(days)):
            self.assertTrue(
                str(day.day) in labels[position] and (day.strftime("%b") in labels[position] or day.isoformat() in labels[position]),
                f"group {position} is {labels[position]!r}, expected {day}",
            )

    async def test_names_run_alphabetically(self):
        CrmStage = get_model("CrmStage")
        CrmLead = get_model("CrmLead")
        stages = [await CrmStage.create(name=name, sequence=90 + index) for index, name in enumerate(["Zeta", "alpha", "Mid"])]
        names = [f"Stage-lead-{stage.name}" for stage in stages]
        await CrmLead.create([{"name": name, "stage": stage.id, "type": "Opportunity"} for name, stage in zip(names, stages)])

        rows = await self._chart([{"field": "stage"}], names)
        self.assertEqual([row["label"] for row in rows], ["alpha", "Mid", "Zeta"])


class TestDayIsTheCompanysDay(TestCase):
    """A moment groups into the COMPANY's day, on both grouping paths — the day a filter on
    the field draws, the same for every reader wherever they are.

    A Datetime is stored as naive UTC. Truncated as stored, a lead due at 23:30 in New York
    (03:30 UTC the next morning) counted toward the next day. The reader here is in Tokyo, so
    a grouping by the reader's day (as it once was) would not land on the 9th either.
    """

    async def _rows(self, measured, names, company):
        """The chart's rows (measured: SQL truncation) or the list's groups (Python
        bucketing after the fetch — exactly what the list endpoint does), acting for
        `company` while the reader sits in another zone."""
        from fullfinity.engine.api.api import group_data
        from fullfinity.engine.base import as_company
        from fullfinity.engine.context import reader_timezone_ctx
        from fullfinity.engine.locale_format import resolve_timezone

        group_fields = [{"field": "date_deadline", "interval": "day"}]
        registry = get_registry("CrmLead")
        token = reader_timezone_ctx.set(resolve_timezone("Asia/Tokyo"))
        try:
            with as_company(company.id):
                rows, _ = await fetch_model_data(
                    "CrmLead",
                    filter_str=f"Q(name__in={names!r})",
                    group_fields=group_fields,
                    measure="id" if measured else None,
                    mode="count" if measured else "default",
                    model_registry=registry,
                    fields=["name", "date_deadline"],
                )
                if not measured:
                    rows = group_data(rows, group_fields, registry)
        finally:
            reader_timezone_ctx.reset(token)
        return rows

    async def test_a_late_evening_moment_is_that_evenings_day(self):
        from datetime import datetime

        CrmLead = get_model("CrmLead")
        company = (await get_model("Company").create(name="NY Co", timezone="America/New York"))[0]
        # 03:30 UTC on 10 March is 23:30 on 9 March in New York (and 12:30 on the 10th in Tokyo).
        await CrmLead.create(name="Late-evening", date_deadline=datetime(2026, 3, 10, 3, 30),
                             company=company.id)

        chart = await self._rows(True, ["Late-evening"], company)
        self.assertEqual(len(chart), 1)
        self.assertIn("09", chart[0]["label"])
        self.assertIn("Mar", chart[0]["label"])

        # The list path buckets in Python — it must land on the same day.
        listed = await self._rows(False, ["Late-evening"], company)
        titles = [group["title"] for group in listed]
        self.assertEqual(titles, [chart[0]["label"]])
