# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The day a result was recorded, and the Overview figures counted by it.

A check dates its result (`checked_date`) and an alert the day it was solved
(`solved_date`); the Quality Overview's pass rate and Alerts Solved count by those days for
the chosen period. Also the fixture for ledger entry 3 (`date_recorded_results`), which
dates the results recorded before the fields existed.

Run with:
    ./fullfinity-server -c config.yaml test --module quality -k result_dates
"""

from datetime import timedelta

from fullfinity.engine.base import company_today, get_model
from fullfinity.engine.periods import period as reporting_period
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase

from fullfinity.enterprise.quality.migrations import date_recorded_results


class TestResultDates(TestCase):
    async def setUp(self):
        self.Check = get_model("QualityCheck")
        self.Alert = get_model("QualityAlert")
        self.point = (await get_model("QualityControlPoint").create(
            name="Dated results point", check_type="Pass-Fail", frequency="Every"
        ))[0]
        self.today = await company_today()

    async def _check(self, **vals):
        return (await self.Check.create(control_point=self.point.id, **vals))[0]

    async def _reread(self, record):
        return await type(record).filter(id=record.id).first()

    async def test_a_result_dates_itself_and_rework_clears_it(self):
        check = await self._check()
        self.assertIsNone(check.checked_date)

        await check.action_fail()
        check = await self._reread(check)
        self.assertEqual(check.checked_date, self.today)

        await check.action_rework()
        check = await self._reread(check)
        self.assertEqual(check.state, "To Do")
        self.assertIsNone(check.checked_date, "a check sent back has no result, so no date")

        await check.action_pass()
        check = await self._reread(check)
        self.assertEqual(check.checked_date, self.today)

    async def test_a_result_created_as_decided_is_dated(self):
        check = await self._check(state="Pass")
        self.assertEqual(check.checked_date, self.today)
        alert = (await self.Alert.create(title="Already solved", state="Solved"))[0]
        self.assertEqual(alert.solved_date, self.today)

    async def test_solving_an_alert_dates_it(self):
        alert = (await self.Alert.create(title="Loose fitting", severity="Low"))[0]
        self.assertIsNone(alert.solved_date)
        await alert.action_solve()
        alert = await self._reread(alert)
        self.assertEqual(alert.solved_date, self.today)

    async def test_overview_counts_by_the_period(self):
        """A result recorded in the period before counts there, not in the period."""
        Overview = get_model("QualityOverview")
        before = (await reporting_period("Last 30 Days")).before
        earlier = before.start + timedelta(days=1)

        start = await Overview._compute_all_kpis(self.env, "Last 30 Days")

        failed = await self._check(state="Fail")
        await failed.update(checked_date=earlier)
        alert = (await self.Alert.create(title="Solved long ago", state="Solved"))[0]
        await alert.update(solved_date=earlier)
        await (await self._check()).action_pass()

        kpis = await Overview._compute_all_kpis(self.env, "Last 30 Days")
        self.assertEqual(kpis["solved_alerts"], start["solved_alerts"])
        self.assertEqual(kpis["solved_alerts_before"], start["solved_alerts_before"] + 1)
        # The failure was recorded in the period before, so the period's rate cannot drop
        # for it, and the period before's rate can only have fallen.
        self.assertGreaterEqual(kpis["pass_rate"], start["pass_rate"])
        self.assertLess(kpis["pass_rate_before"], 100.0)

        # The card opens the alerts it counted, so not the one solved in the period before.
        action = await (await Overview.new({"period": "Last 30 Days"})).action_view_solved()
        opened = {a.id for a in await self.Alert.filter(eval_q(action["global_filter"])).all()}
        self.assertNotIn(alert.id, opened)

    async def test_migration_dates_results_recorded_before_the_fields(self):
        check = await self._check(state="Pass")
        alert = (await self.Alert.create(title="Solved before dates", state="Solved"))[0]
        open_alert = (await self.Alert.create(title="Still open"))[0]
        for model, column, record in (
            (self.Check, "checked_date", check),
            (self.Alert, "solved_date", alert),
        ):
            await self.env.conn.execute(
                f'UPDATE "{model._table_name}" SET {column} = NULL WHERE id = $1', record.id
            )

        await date_recorded_results(self.env)
        await date_recorded_results(self.env)  # a replay changes nothing

        row = await self.env.conn.fetchrow(
            f'SELECT checked_date, updated_date FROM "{self.Check._table_name}" WHERE id = $1',
            check.id,
        )
        self.assertEqual(row["checked_date"], row["updated_date"].date())
        row = await self.env.conn.fetchrow(
            f'SELECT solved_date FROM "{self.Alert._table_name}" WHERE id = $1', alert.id
        )
        self.assertIsNotNone(row["solved_date"])
        row = await self.env.conn.fetchrow(
            f'SELECT solved_date FROM "{self.Alert._table_name}" WHERE id = $1', open_alert.id
        )
        self.assertIsNone(row["solved_date"], "an alert not solved is given no date")
