# SPDX-License-Identifier: Apache-2.0
"""A finalised payslip is history: it can be cancelled (which reverses what locking did)
but never recomputed, edited or deleted. And the benefits payroll pays out at the end —
gratuity, untaken leave — are measured as obligations long before they are paid."""
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError

JAN_FROM = date(2024, 1, 1)
JAN_TO = date(2024, 1, 31)


class LifecycleBase(TestCase):
    async def _schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _structure(self, **vals):
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}", verified=True, **vals)
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage * paid_days / working_days", sequence=10)
        return st

    async def _contract(self, structure, wage=9000, hire=date(2020, 1, 1)):
        emp = await get_model("Employee").create(name=f"Emp {uuid.uuid4().hex[:4]}", hire_date=hire)
        Contract = get_model("Contract")
        c = await Contract.create(
            employee=emp.id, date_start=hire, wage=wage,
            work_schedule=(await self._schedule()).id, salary_structure=structure.id,
        )
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first()

    async def _locked_slip(self):
        emp, contract = await self._contract(await self._structure())
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        return await P.filter(id=slip.id).first()


class TestLockedPayslipIsFrozen(LifecycleBase):
    async def test_a_locked_payslip_refuses_recompute(self):
        P = get_model("Payslip")
        slip = await self._locked_slip()
        with self.assertRaises(FullfinityError):
            await P.action_compute([slip])
        self.assertEqual((await P.filter(id=slip.id).first()).net, slip.net)

    async def test_a_batch_compute_leaves_locked_slips_alone(self):
        Run = get_model("PayslipRun"); P = get_model("Payslip")
        emp, contract = await self._contract(await self._structure())
        run = await Run.create(name="Jan", date_from=JAN_FROM, date_to=JAN_TO)
        slip = await P.create(run=run.id, employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        # The contract changes afterwards; recomputing the batch must not rewrite the locked slip.
        await get_model("Contract").update([contract], wage=20000)
        before = (await P.filter(id=slip.id).first()).net
        await Run.action_compute([await Run.filter(id=run.id).first()])
        self.assertEqual((await P.filter(id=slip.id).first()).net, before)

    async def test_a_locked_payslip_cannot_be_deleted(self):
        P = get_model("Payslip")
        slip = await self._locked_slip()
        with self.assertRaises(FullfinityError):
            await P.delete([slip])

    async def test_cancel_then_reset_reopens_it_for_correction(self):
        P = get_model("Payslip")
        slip = await self._locked_slip()
        await P.action_cancel([slip])
        self.assertEqual((await P.filter(id=slip.id).first()).state, "Cancelled")
        with self.assertRaises(FullfinityError):
            await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_reset_to_draft([await P.filter(id=slip.id).first()])
        await P.action_compute([await P.filter(id=slip.id).first()])
        self.assertEqual((await P.filter(id=slip.id).first()).state, "Computed")

    async def test_lines_of_a_locked_payslip_are_frozen(self):
        """Enforced for a real (non-elevated) caller — the harness's ambient elevate()
        would otherwise skip the freeze entirely."""
        slip = await self._locked_slip()
        line = await get_model("PayslipLine").filter(payslip=slip.id).first()
        raised = None
        async with self.act_as_role("payroll_manager"):
            try:
                await get_model("PayslipLine").update([line], amount=1.0)
            except FullfinityError as e:
                raised = e
        self.assertIsNotNone(raised, "a locked payslip's line must refuse the edit")
        self.assertIn("cannot be modified", str(raised))


class TestLeaveConsumptionOnLock(LifecycleBase):
    async def _encashment(self, run=None):
        enc = await get_model("SalaryStructure").filter(identifier="hr_payroll_encashment_structure").first()
        emp, contract = await self._contract(enc)
        lt = await get_model("TimeOffType").create(
            name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, allow_negative=True,
        )
        await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=lt.id, date=date(2024, 1, 1), quantity=30,
            source="Allocation", company=contract.company_id,
        )
        P = get_model("Payslip")
        slip = await P.create(
            run=run.id if run else None, employee=emp.id, contract=contract.id,
            date_from=JAN_TO, date_to=JAN_TO, settlement_type="Leave Encashment",
            salary_structure=enc.id, time_off_type=lt.id, time_off_days=10,
        )
        return emp, lt, slip

    async def test_locking_the_batch_consumes_encashed_leave(self):
        """The batch lock used to flip the state directly and skip the payslip's own lock,
        so an encashment locked in a run paid the days without taking them off the balance."""
        Run = get_model("PayslipRun")
        run = await Run.create(name="Jan", date_from=JAN_FROM, date_to=JAN_TO)
        emp, lt, _slip = await self._encashment(run)
        await Run.action_compute([await Run.filter(id=run.id).first()])
        await Run.action_lock([await Run.filter(id=run.id).first()])
        self.assertEqual(await lt.balance_for(emp), 20.0)

    async def test_cancel_gives_the_days_back_and_relock_takes_them_again(self):
        P = get_model("Payslip")
        emp, lt, slip = await self._encashment()
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        self.assertEqual(await lt.balance_for(emp), 20.0)
        await P.action_cancel([await P.filter(id=slip.id).first()])
        self.assertEqual(await lt.balance_for(emp), 30.0)
        await P.action_reset_to_draft([await P.filter(id=slip.id).first()])
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        self.assertEqual(await lt.balance_for(emp), 20.0)
        # The ledger keeps every movement — consumption, reversal, consumption.
        entries = await get_model("TimeOffLedger").filter(payslip=slip.id).all()
        self.assertEqual(sorted(e.quantity for e in entries), [-10.0, -10.0, 10.0])


class TestBenefitObligation(LifecycleBase):
    async def _gratuity(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        eos = await S.create(name=f"Gratuity {uuid.uuid4().hex[:4]}", verified=True)
        # 21 days' wage per year of service, daily rate = wage / 30.
        await C.create(structure=eos.id, name="Gratuity", code="gratuity", component_type="Allowance",
                       amount_type="Code", formula="years_of_service * 21 * daily_rate", sequence=10)
        return eos

    async def test_end_of_service_obligation_grows_with_tenure(self):
        eos = await self._gratuity()
        _emp, contract = await self._contract(
            await self._structure(end_of_service_structure=eos.id), wage=3000, hire=date(2020, 1, 1)
        )
        P = get_model("Payslip")
        at_4y = await P.benefit_obligation(contract, "End of Service", date(2024, 1, 1))
        at_5y = await P.benefit_obligation(contract, "End of Service", date(2025, 1, 1))
        # 4.0 years × 21 × 100/day ≈ 8400; a year later ≈ 10500.
        self.assertLess(abs(at_4y - 8400.0), 25.0)
        self.assertLess(abs(at_5y - 10500.0), 25.0)

    async def test_no_end_of_service_structure_owes_nothing(self):
        _emp, contract = await self._contract(await self._structure())
        self.assertEqual(
            await get_model("Payslip").benefit_obligation(contract, "End of Service", date(2024, 1, 1)), 0.0
        )

    async def test_leave_obligation_values_untaken_liability_leave_only(self):
        # Isolate from the shipped/demo annual leave (it accrues from every hire date): this
        # test values only the leave types it creates.
        flagged = await get_model("TimeOffType").filter(accrue_liability=True).all()
        if flagged:
            await get_model("TimeOffType").update(flagged, accrue_liability=False)
        emp, contract = await self._contract(await self._structure(), wage=3000)
        TimeOffType = get_model("TimeOffType"); Ledger = get_model("TimeOffLedger")
        annual = await TimeOffType.create(name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day",
                                          is_paid=True, accrue_liability=True)
        sick = await TimeOffType.create(name=f"Sick {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True)
        for lt in (annual, sick):
            await Ledger.create(employee=emp.id, time_off_type=lt.id, date=date(2024, 1, 1),
                                quantity=12, source="Allocation", company=contract.company_id)
        owed = await get_model("Payslip").benefit_obligation(contract, "Leave", date(2024, 2, 1))
        # Only the annual leave accrues a liability: 12 days × 3000/30.
        self.assertEqual(owed, 1200.0)

    async def test_a_termination_on_the_gratuity_structure_settles_the_obligation(self):
        eos = await self._gratuity()
        emp, contract = await self._contract(await self._structure(end_of_service_structure=eos.id))
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=JAN_TO, date_to=JAN_TO,
                              settlement_type="Termination", salary_structure=eos.id)
        self.assertEqual(await (await P.filter(id=slip.id).first()).settled_obligation(), "End of Service")
        regular = await P.create(employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        self.assertIsNone(await (await P.filter(id=regular.id).first()).settled_obligation())


class TestComputedPayslipCanBeReopened(LifecycleBase):
    """A computed payslip is frozen against hand edits, so the input its review turns up (a
    bonus) could not be added — Compute again gave the same figures and the only way back
    was lock-then-cancel. Reset to Draft now reopens a computed slip; a locked one still
    has to be cancelled first."""

    async def test_reset_a_computed_slip_add_a_bonus_and_recompute(self):
        structure = await self._structure()
        await get_model("PayslipInputType").get_or_create(code="bonus", defaults={"name": "Bonus"})
        await get_model("SalaryComponent").create(
            structure=structure.id, name="Bonus", code="bonus_pay", component_type="Allowance",
            amount_type="Code", formula="bonus", sequence=20)
        emp, contract = await self._contract(structure)
        P = get_model("Payslip")
        Input = get_model("PayslipInput")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        line = await Input.create(payslip=slip.id, name="Bonus", code="bonus", amount=0.0)
        await P.action_compute([await P.filter(id=slip.id).first()])
        computed = await P.filter(id=slip.id).first()
        self.assertEqual(computed.state, "Computed")
        net_before = float(computed.net)

        await P.action_reset_to_draft([computed])
        self.assertEqual((await P.filter(id=slip.id).first()).state, "Draft")
        await (await Input.filter(id=line.id).first()).update(amount=500.0)
        await P.action_compute([await P.filter(id=slip.id).first()])
        self.assertEqual((await P.filter(id=slip.id).first()).net, round(net_before + 500.0, 2))

    async def test_a_locked_slip_still_cannot_be_reset(self):
        P = get_model("Payslip")
        slip = await self._locked_slip()
        with self.assertRaises(FullfinityError):
            await P.action_reset_to_draft([slip])


class TestComputedRunCanBeReopened(LifecycleBase):
    """A computed run goes back to Draft — its computed payslips with it — so Generate
    Payslips can add a contract that started since. Nothing locked is reopened."""

    async def test_reset_a_computed_run_and_generate_the_new_contract(self):
        Run = get_model("PayslipRun"); P = get_model("Payslip")
        structure = await self._structure()
        emp, contract = await self._contract(structure)
        run = (await Run.create(name=f"Run {uuid.uuid4().hex[:4]}", date_from=JAN_FROM, date_to=JAN_TO,
                                company=contract.company_id))[0]
        await Run.action_generate([await Run.filter(id=run.id).first()])
        await Run.action_compute([await Run.filter(id=run.id).first()])
        self.assertEqual((await Run.filter(id=run.id).first()).state, "Computed")

        late_emp, late_contract = await self._contract(structure)
        await Run.action_reset_to_draft([await Run.filter(id=run.id).first()])
        self.assertEqual((await Run.filter(id=run.id).first()).state, "Draft")
        self.assertEqual({s.state for s in await P.filter(run=run.id).all()}, {"Draft"})

        await Run.action_generate([await Run.filter(id=run.id).first()])
        self.assertIsNotNone(await P.filter(run=run.id, employee=late_emp.id).first())

    async def test_a_locked_payslip_in_the_run_stays_locked(self):
        Run = get_model("PayslipRun"); P = get_model("Payslip")
        structure = await self._structure()
        emp, contract = await self._contract(structure)
        other, other_contract = await self._contract(structure)
        run = (await Run.create(name=f"Run {uuid.uuid4().hex[:4]}", date_from=JAN_FROM, date_to=JAN_TO,
                                company=contract.company_id))[0]
        await Run.action_generate([await Run.filter(id=run.id).first()])
        await Run.action_compute([await Run.filter(id=run.id).first()])
        early = await P.filter(run=run.id, employee=emp.id).first()
        await P.action_lock([early])
        await Run.action_reset_to_draft([await Run.filter(id=run.id).first()])
        self.assertEqual((await P.filter(id=early.id).first()).state, "Locked")
        self.assertEqual((await P.filter(run=run.id, employee=other.id).first()).state, "Draft")

    async def test_a_locked_run_cannot_be_reset(self):
        Run = get_model("PayslipRun")
        structure = await self._structure()
        emp, contract = await self._contract(structure)
        run = (await Run.create(name=f"Run {uuid.uuid4().hex[:4]}", date_from=JAN_FROM, date_to=JAN_TO,
                                company=contract.company_id))[0]
        await Run.action_generate([await Run.filter(id=run.id).first()])
        await Run.action_compute([await Run.filter(id=run.id).first()])
        await Run.action_lock([await Run.filter(id=run.id).first()])
        with self.assertRaises(FullfinityError):
            await Run.action_reset_to_draft([await Run.filter(id=run.id).first()])
