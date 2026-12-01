# SPDX-License-Identifier: Apache-2.0
"""Time Off → Balances adds up, and a manager decides a ticked queue in one go.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_timeoff -k balances_and_bulk_approval
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.modules.hr_timeoff.tests.test_hr_timeoff import MON, WED, FRI, LeaveTestBase


class TestBalancesScreen(LeaveTestBase):
    async def test_a_row_adds_up_to_the_available_balance(self):
        sched = await self._weekday_schedule()
        emp = await self._emp(work_schedule=sched.id)
        ltype = await self._type(unit="Day", allow_negative=True)
        LR = get_model("TimeOffRequest")
        await self._allocate(emp, ltype, 10)
        taken = await self._request(emp, ltype, MON, WED)          # 3 days, approved
        await LR.action_approve([await LR.filter(id=taken.id).first()])
        waiting = await self._request(emp, ltype, FRI, FRI)        # 1 day, submitted
        await LR.action_submit([await LR.filter(id=waiting.id).first()])

        result = await (await get_model("TimeOffBalance").new({})).ui_balances()
        rows = [r for r in result["rows"]
                if r["employee"]["id"] == emp.id and r["time_off_type"]["id"] == ltype.id]
        self.assertEqual(len(rows), 1, result["rows"])
        row = rows[0]
        self.assertEqual(row["allocated"], 10.0)
        self.assertEqual(row["taken"], 3.0)
        self.assertEqual(row["pending"], 1.0)
        self.assertEqual(row["available"], await self._balance(emp, ltype))
        self.assertEqual(row["available"], row["accrued"] + row["allocated"] - row["taken"])

    async def test_an_accruing_type_shows_its_accrual(self):
        emp = await self._emp(hire_date=MON)
        plan = await self._plan(method="Calendar Day")
        ltype = await self._type(unit="Day", accrual_plan=plan.id)
        result = await (await get_model("TimeOffBalance").new({})).ui_balances()
        row = next(r for r in result["rows"]
                   if r["employee"]["id"] == emp.id and r["time_off_type"]["id"] == ltype.id)
        self.assertGreater(row["accrued"], 0)
        self.assertEqual(row["available"], row["accrued"])


class TestBulkDecisions(LeaveTestBase):
    async def test_only_requests_waiting_for_this_approver_are_decided(self):
        User = get_model("User")
        LR = get_model("TimeOffRequest")
        boss_user = await User.create(name="Boss", email=f"boss-{uuid.uuid4().hex[:6]}@x.com")
        boss = await self._emp("Boss", user=boss_user.id)
        mine = await self._emp("Report", manager=boss.id)
        stranger = await self._emp("Stranger")
        ltype = await self._type(unit="Day", allow_negative=True)
        own_req = await self._request(mine, ltype, MON, MON)
        other_req = await self._request(stranger, ltype, MON, MON)
        await LR.action_submit([await LR.filter(id=own_req.id).first()])
        await LR.action_submit([await LR.filter(id=other_req.id).first()])

        self.act_as(boss_user)
        result = await LR.action_approve_selected(await LR.filter(id__in=[own_req.id, other_req.id]).all())
        self.assertEqual(result["color"], "orange")
        self.assertEqual((await LR.filter(id=own_req.id).first()).state, "Approved")
        self.assertEqual((await LR.filter(id=other_req.id).first()).state, "To Approve")
