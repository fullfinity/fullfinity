import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError

JAN_FROM = date(2024, 1, 1)
JAN_TO = date(2024, 1, 31)  # 23 weekdays


class PayrollBase(TestCase):
    async def _weekday_schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _structure(self):
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage * paid_days / working_days", sequence=10)
        await C.create(structure=st.id, name="Housing", code="housing", component_type="Allowance",
                       amount_type="Percentage", rate=25, base_code="basic", sequence=20)
        await C.create(structure=st.id, name="Pension", code="pension", component_type="Deduction",
                       amount_type="Percentage", rate=5, base_code="basic", sequence=30)
        return st

    async def _running_contract(self, sched, structure, wage=10000):
        emp = await get_model("Employee").create(name=f"Emp {uuid.uuid4().hex[:4]}")
        Contract = get_model("Contract")
        c = await Contract.create(
            employee=emp.id, date_start=date(2023, 1, 1), wage=wage,
            work_schedule=sched.id, salary_structure=structure.id,
        )
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first()

    async def _payslip(self, emp, contract):
        return await get_model("Payslip").create(
            employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO
        )


class TestPayslip(PayrollBase):
    async def test_compute_full_month(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.state, "Computed")
        # No leave → paid_days == working_days → Basic = wage = 10000.
        self.assertEqual(fresh.gross, 12500.0)          # basic 10000 + housing 2500
        self.assertEqual(fresh.total_deductions, 500.0)  # pension 5% of basic
        self.assertEqual(fresh.net, 12000.0)
        await fresh.fetch_related("lines")
        self.assertEqual({l.code for l in fresh.lines}, {"basic", "housing", "pension"})

    async def test_unpaid_leave_prorates_basic(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        # One approved UNPAID leave day in January → paid_days = 22/23.
        LeaveType = get_model("LeaveType")
        LeaveRequest = get_model("LeaveRequest")
        unpaid = await LeaveType.create(name=f"Unpaid {uuid.uuid4().hex[:4]}", unit="Day", is_paid=False, allow_negative=True)
        req = await LeaveRequest.create(employee=emp.id, leave_type=unpaid.id, date_from=date(2024, 1, 8), date_to=date(2024, 1, 8))
        await LeaveRequest.action_approve([await LeaveRequest.filter(id=req.id).first()])

        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # Basic = 10000 * 22/23 ≈ 9565.22 (< full wage), proving unpaid leave prorates.
        await fresh.fetch_related("lines")
        basic = next(l.amount for l in fresh.lines if l.code == "basic")
        self.assertTrue(9500 < basic < 9600, basic)
        self.assertLess(fresh.net, 12000.0)


class TestPayslipRun(PayrollBase):
    async def test_generate_compute_lock(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        Run = get_model("PayslipRun")
        run = await Run.create(name="Jan 2024", date_from=JAN_FROM, date_to=JAN_TO, company=contract.company_id)
        await Run.action_generate([await Run.filter(id=run.id).first()])
        slips = await get_model("Payslip").filter(run=run.id).all()
        self.assertTrue(any(s.employee_id == emp.id for s in slips))
        await Run.action_compute([await Run.filter(id=run.id).first()])
        await Run.action_lock([await Run.filter(id=run.id).first()])
        fresh = await Run.filter(id=run.id).first()
        self.assertEqual(fresh.state, "Locked")
        slip = await get_model("Payslip").filter(run=run.id, employee=emp.id).first()
        self.assertEqual(slip.state, "Locked")
        self.assertEqual(slip.net, 12000.0)


class TestBracketTax(PayrollBase):
    async def test_progressive_bracket_deduction(self):
        BT = get_model("TaxBracketTable")
        B = get_model("TaxBracket")
        table = await BT.create(name="Test Tax", code=f"ttax_{uuid.uuid4().hex[:4]}")
        await B.create(table=table.id, from_amount=0, to_amount=1000, rate=0)
        await B.create(table=table.id, from_amount=1000, to_amount=2000, rate=10)
        await B.create(table=table.id, from_amount=2000, to_amount=0, rate=20)  # 0 = no cap

        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Taxed {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Income Tax", code="tax", component_type="Deduction",
                       amount_type="Code", formula=f"{table.code}(wage)", sequence=20)

        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=3000)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # tax = (2000-1000)*10% + (3000-2000)*20% = 100 + 200 = 300
        self.assertEqual(fresh.total_deductions, 300.0)
        self.assertEqual(fresh.gross, 3000.0)
        self.assertEqual(fresh.net, 2700.0)


class TestEngineHardening(PayrollBase):
    async def test_piecewise_formula_table(self):
        BT = get_model("TaxBracketTable"); B = get_model("TaxBracket")
        table = await BT.create(name="Piecewise", code=f"pw_{uuid.uuid4().hex[:4]}", mode="Piecewise")
        await B.create(table=table.id, from_amount=0, to_amount=1000, formula="0", sequence=10)
        await B.create(table=table.id, from_amount=1000, to_amount=0, formula="0.1 * base - 100", sequence=20)
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"PW {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Salary", code="basic", component_type="Base", amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Tax", code="tax", component_type="Deduction", amount_type="Code", formula=f"{table.code}(wage)", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=2000)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # base 2000 in the upper band → 0.1*2000 - 100 = 100.
        self.assertEqual(fresh.total_deductions, 100.0)
        self.assertEqual(fresh.net, 1900.0)

    async def test_negative_net_blocked(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Bad {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Salary", code="basic", component_type="Base", amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Huge", code="huge", component_type="Deduction", amount_type="Fixed", default_amount=99999, sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=1000)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        with self.assertRaises(FullfinityError):
            await P.action_compute([await P.filter(id=slip.id).first()])


class TestCalcTypes(PayrollBase):
    async def test_bracket_amount_type(self):
        """A Bracket component applies a table to a base without a hand-written formula."""
        BT = get_model("TaxBracketTable"); B = get_model("TaxBracket")
        table = await BT.create(name="Bracket Tax", code=f"btax_{uuid.uuid4().hex[:4]}")
        await B.create(table=table.id, from_amount=0, to_amount=1000, rate=0)
        await B.create(table=table.id, from_amount=1000, to_amount=2000, rate=10)
        await B.create(table=table.id, from_amount=2000, to_amount=0, rate=20)

        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Brk {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Tax", code="tax", component_type="Deduction",
                       amount_type="Bracket", bracket_table=table.id, base_code="basic", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=3000)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        # (2000-1000)*10% + (3000-2000)*20% = 300, same as the Code form, no formula typed.
        self.assertEqual(fresh.total_deductions, 300.0)

    async def test_quantity_rate_amount_type(self):
        """Quantity × Rate multiplies an input (overtime_hours) by a per-unit rate."""
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"QR {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="OT Allowance", code="ot_allow", component_type="Allowance",
                       amount_type="Quantity × Rate", quantity_code="overtime_hours", rate=50, sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        # 10 approved overtime hours in January.
        cat = await get_model("OvertimeCategory").create(name="N", multiplier=1.0, company=contract.company_id)
        await get_model("Overtime").create(employee=emp.id, date=date(2024, 1, 15), hours=10,
                                            category=cat.id, state="Approved", company=contract.company_id)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        ot_line = next(l.amount for l in fresh.lines if l.code == "ot_allow")
        self.assertEqual(ot_line, 500.0)  # 10 hours × 50/unit


class TestOvertimePay(PayrollBase):
    async def test_overtime_amount_valued_at_multiplier(self):
        """Approved overtime feeds payroll as overtime_amount = hours × multiplier ×
        hourly rate, where the hourly rate is wage spread over scheduled hours."""
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"OT {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Overtime", code="overtime", component_type="Allowance",
                       amount_type="Code", formula="overtime_amount", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        # Jan 2024: 23 scheduled weekdays × 8h = 184h → hourly_rate = 10000/184 ≈ 54.3478.
        cat = await get_model("OvertimeCategory").create(name="WE", multiplier=1.5, company=contract.company_id)
        await get_model("Overtime").create(employee=emp.id, date=date(2024, 1, 15), hours=10,
                                            category=cat.id, state="Approved", company=contract.company_id)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        ot = next(l.amount for l in fresh.lines if l.code == "overtime")
        # 10 × 1.5 × (10000/184) ≈ 815.22
        self.assertTrue(814 < ot < 816, ot)

    async def test_only_approved_overtime_is_paid(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"OT2 {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Overtime", code="overtime", component_type="Allowance",
                       amount_type="Code", formula="overtime_amount", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        cat = await get_model("OvertimeCategory").create(name="N", multiplier=1.5, company=contract.company_id)
        # A draft (unapproved) claim must NOT be paid.
        await get_model("Overtime").create(employee=emp.id, date=date(2024, 1, 15), hours=10,
                                            category=cat.id, state="Draft", company=contract.company_id)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        ot = next(l.amount for l in fresh.lines if l.code == "overtime")
        self.assertEqual(ot, 0.0)


class TestTieredOvertime(PayrollBase):
    async def test_tiers_valued_and_exposed_per_tier(self):
        """Mixed tiers are summed at each category's multiplier, and per-tier hours are
        exposed as ot_<code> so a formula can pay one tier on its own."""
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Tier {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Overtime", code="overtime", component_type="Allowance",
                       amount_type="Code", formula="overtime_amount", sequence=20)
        # No multiplier in this formula — proving ot_weekend carries per-tier HOURS.
        await C.create(structure=st.id, name="WE Hours", code="we_hours", component_type="Allowance",
                       amount_type="Code", formula="ot_weekend * hourly_rate", sequence=30)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        Cat = get_model("OvertimeCategory"); OT = get_model("Overtime")
        normal = await Cat.create(name="Normal", code="normal", multiplier=1.25, company=contract.company_id)
        weekend = await Cat.create(name="Weekend", code="weekend", multiplier=1.5, company=contract.company_id)
        await OT.create(employee=emp.id, date=date(2024, 1, 15), hours=6, category=normal.id, state="Approved", company=contract.company_id)
        await OT.create(employee=emp.id, date=date(2024, 1, 16), hours=4, category=weekend.id, state="Approved", company=contract.company_id)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        hr = 10000 / 184
        ot = next(l.amount for l in fresh.lines if l.code == "overtime")
        we = next(l.amount for l in fresh.lines if l.code == "we_hours")
        self.assertAlmostEqual(ot, round((6 * 1.25 + 4 * 1.5) * hr, 2), places=1)  # mixed tiers
        self.assertAlmostEqual(we, round(4 * hr, 2), places=1)                     # ot_weekend = 4h
        # The contributing claims are linked to the payslip (the tiered basis).
        await fresh.fetch_related("overtime_claims")
        self.assertEqual(len(fresh.overtime_claims), 2)

    async def test_claim_not_paid_by_two_payslips(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"NoDup {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base", amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Overtime", code="overtime", component_type="Allowance", amount_type="Code", formula="overtime_amount", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        cat = await get_model("OvertimeCategory").create(name="N", code="n", multiplier=1.5, company=contract.company_id)
        await get_model("Overtime").create(employee=emp.id, date=date(2024, 1, 15), hours=10,
                                            category=cat.id, state="Approved", company=contract.company_id)
        P = get_model("Payslip")
        slip1 = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=slip1.id).first()])
        first = await P.filter(id=slip1.id).first()
        await first.fetch_related("lines")
        self.assertGreater(next(l.amount for l in first.lines if l.code == "overtime"), 0)
        # A second payslip over the same period must not re-pay the now-linked claim.
        slip2 = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=slip2.id).first()])
        second = await P.filter(id=slip2.id).first()
        await second.fetch_related("lines")
        self.assertEqual(next(l.amount for l in second.lines if l.code == "overtime"), 0.0)


class TestOtherInputs(PayrollBase):
    async def test_misc_input_feeds_formula(self):
        """A per-payslip Other Input (keyed by code) is readable by a component formula."""
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Misc {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        # A bonus component that simply pays whatever the keyed-in `bonus` input is.
        await C.create(structure=st.id, name="Bonus", code="bonus_line", component_type="Allowance",
                       amount_type="Code", formula="bonus", sequence=20)
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        slip = await self._payslip(emp, contract)
        await get_model("PayslipInput").create(payslip=slip.id, name="Spot Bonus", code="bonus", amount=750)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        bonus = next(l.amount for l in fresh.lines if l.code == "bonus_line")
        self.assertEqual(bonus, 750.0)
        self.assertEqual(fresh.gross, 10750.0)  # basic 10000 + bonus 750


class TestSettlements(PayrollBase):
    async def test_termination_gratuity_uses_years_of_service(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Gratuity {uuid.uuid4().hex[:4]}")
        # one month's wage per year of service: years_of_service × daily_rate × 30.
        await C.create(structure=st.id, name="Gratuity", code="gratuity", component_type="Allowance",
                       amount_type="Code", formula="years_of_service * daily_rate * 30", sequence=10)
        sched = await self._weekday_schedule()
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=date(2018, 1, 1))
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2018, 1, 1), wage=12000,
                                  work_schedule=sched.id, salary_structure=st.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        contract = await Contract.filter(id=c.id).first()
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 1),
                              settlement_type="Termination", salary_structure=st.id)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        grat = next(l.amount for l in fresh.lines if l.code == "gratuity")
        # ~6 years × (12000/30) × 30 = ~72000.
        self.assertTrue(71000 < grat < 73000, grat)

    async def test_leave_encashment_consumes_balance_once(self):
        enc_struct = await get_model("SalaryStructure").filter(name="Leave Encashment").first()
        self.assertIsNotNone(enc_struct, "seeded Leave Encashment structure should exist")
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, enc_struct, wage=9000)
        LeaveType = get_model("LeaveType"); LeaveLedger = get_model("LeaveLedger")
        lt = await LeaveType.create(name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, allow_negative=True)
        await LeaveLedger.create(employee=emp.id, leave_type=lt.id, date=date(2024, 1, 1), quantity=30, source="Allocation", company=contract.company_id)
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 31), date_to=date(2024, 1, 31),
                              settlement_type="Leave Encashment", salary_structure=enc_struct.id, leave_type=lt.id, leave_days=10)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        enc = next(l.amount for l in fresh.lines if l.code == "encashment")
        self.assertEqual(enc, 3000.0)                  # 10 days × (9000/30)
        self.assertEqual(await lt.balance_for(emp), 30.0)  # not consumed until lock
        await P.action_lock([await P.filter(id=slip.id).first()])
        self.assertEqual(await lt.balance_for(emp), 20.0)  # 10 days consumed
        await P.action_lock([await P.filter(id=slip.id).first()])
        self.assertEqual(await lt.balance_for(emp), 20.0)  # re-lock is idempotent

    async def test_leave_advance_excluded_from_monthly_run(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        LeaveType = get_model("LeaveType"); LeaveRequest = get_model("LeaveRequest")
        annual = await LeaveType.create(name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, allow_negative=True)
        lr = await LeaveRequest.create(employee=emp.id, leave_type=annual.id, date_from=date(2024, 1, 8), date_to=date(2024, 1, 12))
        await LeaveRequest.action_approve([await LeaveRequest.filter(id=lr.id).first()])
        adv_struct = await get_model("SalaryStructure").filter(name="Leave Salary (Advance)").first()
        P = get_model("Payslip")
        adv = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 8), date_to=date(2024, 1, 12),
                             settlement_type="Leave Advance", salary_structure=adv_struct.id,
                             leave_type=annual.id, leave_request=lr.id, leave_days=5)
        await P.action_compute([await P.filter(id=adv.id).first()])
        await P.action_lock([await P.filter(id=adv.id).first()])
        # The monthly run for January must NOT re-pay the 5 advance-settled working days.
        monthly = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=monthly.id).first()])
        fresh = await P.filter(id=monthly.id).first()
        self.assertEqual(fresh.working_days, 23.0)
        self.assertEqual(fresh.paid_days, 18.0)  # 23 − 5 advance-settled


class TestNationality(PayrollBase):
    async def _gosi_structure(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Nat {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        # National share 10% of basic; expats pay nothing (is_national gates it).
        await C.create(structure=st.id, name="Social", code="social", component_type="Deduction",
                       amount_type="Code", formula="is_national * 0.10 * basic", sequence=20)
        return st

    async def test_national_pays_contribution(self):
        country = await get_model("Country").create(name=f"KSA {uuid.uuid4().hex[:4]}")
        st = await self._gosi_structure()
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        company = await get_model("Company").filter(id=contract.company_id).first()
        await get_model("Company").update([company], country=country.id)
        await get_model("Employee").update([await get_model("Employee").filter(id=emp.id).first()], nationality=country.id)
        P = get_model("Payslip")
        slip = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.total_deductions, 1000.0)  # national → 10% of 10000

    async def test_expat_pays_nothing(self):
        st = await self._gosi_structure()
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        # no nationality set → not a national of the company country → is_national = 0
        P = get_model("Payslip")
        slip = await self._payslip(emp, contract)
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.total_deductions, 0.0)


class TestFormulaNamespace(PayrollBase):
    async def test_namespace_lists_variables_and_functions(self):
        """The formula editor's namespace endpoint reports the declared inputs and the
        active bracket tables as callable functions."""
        BT = get_model("TaxBracketTable")
        table = await BT.create(name="NS Tax", code=f"ns_{uuid.uuid4().hex[:4]}")
        P = get_model("Payslip")
        ns = await P.formula_namespace([])
        codes = {v["code"] for v in ns["variables"]}
        self.assertIn("wage", codes)
        self.assertIn("overtime_amount", codes)
        self.assertIn("hourly_rate", codes)
        self.assertNotIn("WAGE", codes)  # the duplicate alias is gone
        fn_labels = {f["label"] for f in ns["functions"]}
        self.assertIn(table.code, fn_labels)
