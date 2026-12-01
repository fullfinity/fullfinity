# SPDX-License-Identifier: Apache-2.0
"""What a chart or dashboard request names can never become SQL.

A penetration scan (OWASP ZAP, signed in) sent a single quote as a dashboard widget's date
`interval` and as its `measure`, and PostgreSQL answered "syntax error at or near" — both were
written into the query as given: `DATE_TRUNC('<interval>', …)` and `<table>.<field>` in an
aggregate. The interval is now one of a closed list and every grouped or aggregated field must
be a plain column name, checked where the SQL is written so every caller is covered.
"""


from fullfinity.engine.api.api import QueryPayload, run_model_query
from fullfinity.engine.base import get_model
from fullfinity.engine.Q import DATE_INTERVALS, DUE_INTERVAL, DateTrunc, QParseError, Sum
from fullfinity.engine.testing import TestCase


class QueryInjectionTest(TestCase):
    async def test_an_interval_must_be_one_of_the_calendar_units(self):
        for interval in DATE_INTERVALS + (DUE_INTERVAL,):
            DateTrunc(interval, "created_date")
        for attack in ("'", "day'); SELECT pg_sleep(5)--", "minute", ""):
            with self.assertRaises(QParseError):
                DateTrunc(attack, "created_date")

    async def test_a_grouped_or_summed_field_must_be_a_column_name(self):
        Contact = get_model("Contact")
        with self.assertRaises(QParseError):
            DateTrunc("month", "created_date) || (SELECT 1")
        with self.assertRaises(QParseError):
            Sum("x) FROM contact; --").to_sql("contact", Contact)

    async def test_the_dashboard_query_refuses_them_and_still_answers_honest_ones(self):
        group = [{"field": "created_date", "interval": "' OR '1'='1"}]
        with self.assertRaises(QParseError):
            await run_model_query("Contact", QueryPayload(group_fields=group, measure="Count", mode="count"))
        with self.assertRaises(QParseError):
            await run_model_query("Contact", QueryPayload(
                group_fields=[{"field": "created_date", "interval": "month"}],
                measure="Sum_of_id) FROM sysuser --", mode="sum"))

        await get_model("Contact").create(name="Injection Test Contact")
        answer = await run_model_query("Contact", QueryPayload(
            group_fields=[{"field": "created_date", "interval": "month"}], measure="Count", mode="count"))
        self.assertTrue(answer, "an honest monthly grouping must still answer")

    async def test_a_list_grouping_refuses_them_too(self):
        """The signed-in rescan found a second door: a list grouped by a plain field (no date
        interval), limited per group as a list view asks, wrote the field into GROUP BY and
        the window's PARTITION BY as given."""
        Contact = get_model("Contact")
        with self.assertRaises(QParseError):
            Contact.filter().group_by("name) FROM contact; --")
        with self.assertRaises(QParseError):
            Contact.filter().group_by("company__'")
        with self.assertRaises(QParseError):
            Contact.filter().with_partition_limit(["'"], 20)
        with self.assertRaises(QParseError):
            await run_model_query("Contact", QueryPayload(
                group_fields=[{"field": "'", "interval": ""}], group_limit=20, limit=0))

        await Contact.create(name="Grouping Test Contact")
        answer = await run_model_query("Contact", QueryPayload(
            group_fields=[{"field": "company", "interval": ""}], group_limit=20, limit=0))
        self.assertTrue(answer, "an honest grouping must still answer")
