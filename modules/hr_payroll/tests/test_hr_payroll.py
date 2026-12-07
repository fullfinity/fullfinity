# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date, timedelta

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
        # `verified` is what says the rates were checked against the authority, and the
        # accounting bridge refuses to book payroll computed from an unverified structure.
        # Since the bridge is `implicit`, it composes onto Payslip in any install that also
        # has accounting — so a fixture that leaves this False cannot be paid there, even
        # though it can be here.
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}", verified=True)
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


class TestDisplayName(PayrollBase):
    async def test_payslip_display_name_is_employee_and_period(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        slip = await self._payslip(emp, contract)
        await slip.get_display_name()
        self.assertEqual(slip.display_name, f"{emp.name} - Jan 2024")

    async def test_settlement_payslip_display_name_includes_type(self):
        emp = await get_model("Employee").create(name="Farah")
        slip = await get_model("Payslip").create(
            employee=emp.id, date_from=JAN_FROM, date_to=JAN_TO,
            settlement_type="Termination",
        )
        await slip.get_display_name()
        self.assertEqual(slip.display_name, "Farah - Termination - Jan 2024")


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
        TimeOffType = get_model("TimeOffType")
        TimeOffRequest = get_model("TimeOffRequest")
        unpaid = await TimeOffType.create(name=f"Unpaid {uuid.uuid4().hex[:4]}", unit="Day", is_paid=False, allow_negative=True)
        req = await TimeOffRequest.create(employee=emp.id, time_off_type=unpaid.id, date_from=date(2024, 1, 8), date_to=date(2024, 1, 8))
        await TimeOffRequest.action_approve([await TimeOffRequest.filter(id=req.id).first()])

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


class TestContractOverrides(PayrollBase):
    async def _mixed_structure(self):
        """Basic = wage (Code), Housing = fixed 1000, Bonus = 10% of basic."""
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Mixed {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Housing", code="housing", component_type="Allowance",
                       amount_type="Fixed", default_amount=1000, sequence=20)
        await C.create(structure=st.id, name="Bonus", code="bonus", component_type="Allowance",
                       amount_type="Percentage", rate=10, base_code="basic", sequence=30)
        return st

    async def test_no_overrides_uses_structure_defaults(self):
        sched = await self._weekday_schedule()
        st = await self._mixed_structure()
        emp, contract = await self._running_contract(sched, st)  # wage 10000, full month
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        amt = {l.code: l.amount for l in fresh.lines}
        self.assertEqual(amt["housing"], 1000.0)        # structure default
        self.assertEqual(amt["bonus"], 1000.0)          # 10% of basic (10000)

    async def test_contract_breakdown_previews_formula_and_fixed(self):
        """The contract-form grid previews formula components computed from the wage and
        keeps Fixed components as their own (editable) amount."""
        sched = await self._weekday_schedule()
        st = await self._mixed_structure()  # basic=Code(wage), housing=Fixed 1000, bonus=%10 of basic
        emp, contract = await self._running_contract(sched, st)  # wage 10000
        Comp = get_model("SalaryComponent")
        comps = await Comp.filter(structure=st.id).all()
        bd = await get_model("Payslip").contract_breakdown(contract, comps)
        by_code = {c.code: bd[c.id] for c in comps}
        self.assertEqual(by_code["basic"], 10000.0)   # Code formula = wage
        self.assertEqual(by_code["housing"], 1000.0)  # Fixed → its own amount
        self.assertEqual(by_code["bonus"], 1000.0)    # 10% of basic

    async def test_fixed_amount_and_rate_overrides_change_the_payslip(self):
        sched = await self._weekday_schedule()
        st = await self._mixed_structure()
        emp, contract = await self._running_contract(sched, st)  # wage 10000, full month
        Comp = get_model("SalaryComponent"); Line = get_model("ContractSalaryLine")
        housing = await Comp.filter(structure=st.id, code="housing").first()
        bonus = await Comp.filter(structure=st.id, code="bonus").first()
        # This employee: a higher fixed housing, and a richer bonus rate.
        await Line.create(contract=contract.id, component=housing.id, amount=2500)
        await Line.create(contract=contract.id, component=bonus.id, rate=20)

        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        amt = {l.code: l.amount for l in fresh.lines}
        self.assertEqual(amt["housing"], 2500.0)        # fixed amount override wins
        self.assertEqual(amt["bonus"], 2000.0)          # 20% of basic (10000)

    async def test_component_without_a_line_inherits_default(self):
        """A component the contract has no override line for (e.g. added to the structure
        after seeding) falls back to the structure default."""
        sched = await self._weekday_schedule()
        st = await self._mixed_structure()
        emp, contract = await self._running_contract(sched, st)
        Comp = get_model("SalaryComponent"); Line = get_model("ContractSalaryLine")
        housing = await Comp.filter(structure=st.id, code="housing").first()
        # Only housing is overridden; bonus has NO line → inherits its default rate.
        await Line.create(contract=contract.id, component=housing.id, amount=2500)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        amt = {l.code: l.amount for l in fresh.lines}
        self.assertEqual(amt["housing"], 2500.0)        # overridden
        self.assertEqual(amt["bonus"], 1000.0)          # no line → 10% default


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
        sched = await self._weekday_schedule()
        emp, contract = await self._running_contract(sched, st, wage=10000)
        Cat = get_model("OvertimeCategory"); OT = get_model("Overtime")
        normal = await Cat.create(name="Normal", code="normal", multiplier=1.25, company=contract.company_id)
        weekend = await Cat.create(name="Weekend", code="weekend", multiplier=1.5, company=contract.company_id)
        # No multiplier in this formula — proving ot_weekend carries per-tier HOURS. Written
        # once the tier exists: a formula may only name declared codes.
        await C.create(structure=st.id, name="WE Hours", code="we_hours", component_type="Allowance",
                       amount_type="Code", formula="ot_weekend * hourly_rate", sequence=30)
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
        await get_model("PayslipInputType").get_or_create(code="bonus", defaults={"name": "Bonus"})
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
        TimeOffType = get_model("TimeOffType"); TimeOffLedger = get_model("TimeOffLedger")
        lt = await TimeOffType.create(name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, allow_negative=True)
        await TimeOffLedger.create(employee=emp.id, time_off_type=lt.id, date=date(2024, 1, 1), quantity=30, source="Allocation", company=contract.company_id)
        P = get_model("Payslip")
        slip = await P.create(employee=emp.id, contract=contract.id, date_from=date(2024, 1, 31), date_to=date(2024, 1, 31),
                              settlement_type="Leave Encashment", salary_structure=enc_struct.id, time_off_type=lt.id, time_off_days=10)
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


class TestLeaveLiabilityFollowsTheOpeningBalance(PayrollBase):
    """Leave liability, encashment and end-of-service read the time off balance — so an
    employee who joined years before the company started on Fullfinity is owed the leave
    their opening balance records, not years of accrual credited from the hire date."""

    async def test_liability_counts_the_opening_balance(self):
        hired, cutover = date(2018, 1, 1), date(2026, 1, 1)
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", hire_date=hired)
        plan = await get_model("AccrualPlan").create(name=f"P {uuid.uuid4().hex[:4]}",
                                                     accrual_method="Calendar Day", cap=60.0)
        await get_model("AccrualLevel").create(plan=plan.id, start_after_months=0, rate=30,
                                               rate_period="Year")
        lt = await get_model("TimeOffType").create(
            name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True,
            accrue_liability=True, accrual_plan=plan.id)
        P = get_model("Payslip")
        # Other liability types on the install count too; only this type's share moves.
        before = await P._liability_leave_days(emp, cutover)
        self.assertEqual(await lt.balance_for(emp, cutover), 60.0)     # eight years, capped
        await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=lt.id, date=cutover, quantity=12,
            source="Opening Balance")
        self.assertEqual(await P._liability_leave_days(emp, cutover), round(before - 60 + 12, 2))


class TestLeaveSalaryAdvance(PayrollBase):
    """Salary for time off paid BEFORE it starts: created at approval, valued as the pay
    the leave's days would have earned, and taken back by the payslips covering the leave.

    Dates are next year's, because an advance is only created for time off that has not
    started yet. The fixture pays basic = wage (prorated by paid days), housing 25% of
    basic and a 5% pension: 12,500 gross and 12,000 net a full month, for a wage of 10,000.
    """

    MONTHLY_GROSS = 12500.0
    MONTHLY_NET = 12000.0

    async def setUp(self):
        await super().setUp()
        self.year = date.today().year + 1
        self.sched = await self._weekday_schedule()
        self.st = await self._structure()
        self.emp, self.contract = await self._running_contract(self.sched, self.st, wage=10000)
        await get_model("Employee").update([self.emp], work_schedule=self.sched.id)
        self.annual = await self._leave_type("Always")

    async def _leave_type(self, policy, min_days=0.0):
        return await get_model("TimeOffType").create(
            name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, allow_negative=True,
            leave_salary_advance=policy, leave_advance_min_days=min_days,
        )

    def _weekdays(self, d_from, d_to):
        days, d = [], d_from
        while d <= d_to:
            if d.weekday() < 5:
                days.append(d)
            d += timedelta(days=1)
        return days

    def _month(self, month):
        start = date(self.year, month, 1)
        end = (start + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        return start, end

    def _monday_on_or_after(self, day):
        return day + timedelta(days=(7 - day.weekday()) % 7)

    async def _approve(self, d_from, d_to, leave_type=None, **vals):
        R = get_model("TimeOffRequest")
        lr = await R.create(employee=self.emp.id, time_off_type=(leave_type or self.annual).id,
                            date_from=d_from, date_to=d_to, **vals)
        await R.action_approve([await R.filter(id=lr.id).first()])
        return await R.filter(id=lr.id).first()

    async def _advance(self, request):
        return await get_model("Payslip").filter(
            time_off_request=request.id, settlement_type="Leave Advance"
        ).first()

    async def _lock(self, slip):
        P = get_model("Payslip")
        fresh = await P.filter(id=slip.id).first()
        if fresh.state == "Draft":
            await P.action_compute([fresh])
        await P.action_lock([await P.filter(id=slip.id).first()])
        return await P.filter(id=slip.id).first()

    async def _monthly(self, month, compute=True):
        P = get_model("Payslip")
        d_from, d_to = self._month(month)
        slip = await P.create(employee=self.emp.id, contract=self.contract.id, date_from=d_from, date_to=d_to)
        if compute:
            await P.action_compute([await P.filter(id=slip.id).first()])
        return await P.filter(id=slip.id).first()

    async def _line(self, slip, code):
        lines = await get_model("PayslipLine").filter(payslip=slip.id, code=code).all()
        return round(sum(l.amount for l in lines), 2)

    async def test_approval_creates_the_advance_valued_as_the_pay_the_days_earn(self):
        start = self._monday_on_or_after(date(self.year, 1, 10))
        end = start + timedelta(days=11)  # two working weeks
        lr = await self._approve(start, end)
        adv = await self._advance(lr)
        self.assertIsNotNone(adv, "approving time off that pays in advance creates the advance")
        self.assertEqual(adv.state, "Computed")
        self.assertEqual((adv.date_from, adv.date_to), (start, end))
        self.assertEqual(adv.time_off_days, 10.0)
        self.assertEqual(adv.time_off_type_id, self.annual.id)
        # Due the last working day before the leave: the Friday before a Monday start.
        self.assertEqual(adv.payment_due, start - timedelta(days=3))
        jan = len(self._weekdays(*self._month(1)))
        self.assertAlmostEqual(adv.gross, round(self.MONTHLY_GROSS * 10 / jan, 2), places=2)
        self.assertEqual(adv.net, adv.gross)

    async def test_the_payslip_covering_the_leave_takes_the_advance_back(self):
        start = self._monday_on_or_after(date(self.year, 1, 10))
        adv = await self._lock(await self._advance(await self._approve(start, start + timedelta(days=4))))
        jan = await self._monthly(1)
        # The month is paid as usual — paid leave is paid — and the advance comes back off it.
        self.assertEqual(jan.gross, self.MONTHLY_GROSS)
        self.assertEqual(await self._line(jan, "leave_advance_recovery"), adv.gross)
        self.assertAlmostEqual(jan.net, self.MONTHLY_NET - adv.gross, places=2)
        # Paid once in total: the advance plus the month equal an ordinary month.
        self.assertAlmostEqual(adv.net + jan.net, self.MONTHLY_NET, places=2)
        # A later month has nothing left to recover.
        self.assertEqual(await self._line(await self._monthly(2), "leave_advance_recovery"), 0.0)

    async def test_leave_spanning_two_months_is_advanced_and_recovered_month_by_month(self):
        jan_days = len(self._weekdays(*self._month(1)))
        feb_days = len(self._weekdays(*self._month(2)))
        start = self._monday_on_or_after(date(self.year, 1, 25))
        end = start + timedelta(days=11)
        in_jan = len(self._weekdays(start, self._month(1)[1]))
        in_feb = len(self._weekdays(self._month(2)[0], end))
        adv = await self._lock(await self._advance(await self._approve(start, end)))
        jan_share = self.MONTHLY_GROSS * in_jan / jan_days
        feb_share = self.MONTHLY_GROSS * in_feb / feb_days
        self.assertAlmostEqual(adv.gross, round(jan_share + feb_share, 2), places=2)
        # Each month takes back exactly what was advanced for it.
        self.assertAlmostEqual(await self._line(await self._monthly(1), "leave_advance_recovery"), jan_share, places=1)
        self.assertAlmostEqual(await self._line(await self._monthly(2), "leave_advance_recovery"), feb_share, places=1)

    async def test_payslips_computed_out_of_order_recover_an_advance_once(self):
        start = self._monday_on_or_after(date(self.year, 1, 25))
        adv = await self._lock(await self._advance(await self._approve(start, start + timedelta(days=11))))
        feb = await self._monthly(2)  # February first: it catches January's share up too
        jan = await self._monthly(1)
        total = await self._line(feb, "leave_advance_recovery") + await self._line(jan, "leave_advance_recovery")
        self.assertAlmostEqual(total, adv.gross, places=2)

    async def test_a_month_wholly_on_leave_recovers_what_the_net_allows_and_carries_the_rest(self):
        jan_from, jan_to = self._month(1)
        adv = await self._lock(await self._advance(await self._approve(jan_from, jan_to)))
        self.assertEqual(adv.gross, self.MONTHLY_GROSS)  # the whole month advanced
        jan = await self._monthly(1)
        # The month still owes its pension, so the net can bear only 12,000 of the 12,500.
        self.assertEqual(await self._line(jan, "leave_advance_recovery"), self.MONTHLY_NET)
        self.assertEqual(jan.net, 0.0)
        await self._lock(jan)
        feb = await self._monthly(2)
        self.assertEqual(await self._line(feb, "leave_advance_recovery"), self.MONTHLY_GROSS - self.MONTHLY_NET)

    async def test_withdrawing_the_time_off_withdraws_an_advance_not_yet_finalised(self):
        start = self._monday_on_or_after(date(self.year, 1, 10))
        lr = await self._approve(start, start + timedelta(days=4))
        adv = await self._advance(lr)
        R = get_model("TimeOffRequest")
        await R.action_reset_to_draft([await R.filter(id=lr.id).first()])
        self.assertIsNone(await get_model("Payslip").filter(id=adv.id).first())

    async def test_a_finalised_advance_is_still_recovered_when_the_time_off_is_withdrawn(self):
        start = self._monday_on_or_after(date(self.year, 1, 10))
        lr = await self._approve(start, start + timedelta(days=4))
        adv = await self._lock(await self._advance(lr))
        R = get_model("TimeOffRequest")
        await R.action_refuse([await R.filter(id=lr.id).first()])
        P = get_model("Payslip")
        self.assertEqual((await P.filter(id=adv.id).first()).state, "Locked")
        # The money was paid; the employee works the days instead, and it comes back.
        self.assertEqual(await self._line(await self._monthly(1), "leave_advance_recovery"), adv.gross)

    async def test_an_advance_cancelled_after_it_was_recovered_is_handed_back(self):
        start = self._monday_on_or_after(date(self.year, 1, 10))
        adv = await self._lock(await self._advance(await self._approve(start, start + timedelta(days=4))))
        await self._lock(await self._monthly(1))
        P = get_model("Payslip")
        await P.action_cancel([await P.filter(id=adv.id).first()])
        feb = await self._monthly(2)
        self.assertEqual(await self._line(feb, "leave_advance_return"), adv.gross)
        self.assertAlmostEqual(feb.net, self.MONTHLY_NET + adv.gross, places=2)

    async def test_a_termination_recovers_everything_still_outstanding(self):
        start = self._monday_on_or_after(date(self.year, 2, 10))
        adv = await self._lock(await self._advance(await self._approve(start, start + timedelta(days=4))))
        P = get_model("Payslip")
        d_from, d_to = self._month(1)
        final = await P.create(employee=self.emp.id, contract=self.contract.id, date_from=d_from, date_to=d_to,
                               settlement_type="Termination", salary_structure=self.st.id)
        await P.action_compute([await P.filter(id=final.id).first()])
        self.assertEqual(await self._line(final, "leave_advance_recovery"), adv.gross)

    async def test_the_leave_type_decides_who_is_paid_in_advance(self):
        P = get_model("Payslip")
        start = self._monday_on_or_after(date(self.year, 3, 2))
        never = await self._approve(start, start + timedelta(days=4), leave_type=await self._leave_type("Never"))
        self.assertIsNone(await self._advance(never))
        on_request = await self._leave_type("On Request")
        start = start + timedelta(days=7)
        not_asked = await self._approve(start, start + timedelta(days=4), leave_type=on_request)
        self.assertIsNone(await self._advance(not_asked))
        start = start + timedelta(days=7)
        asked = await self._approve(start, start + timedelta(days=4), leave_type=on_request,
                                    pay_salary_in_advance=True)
        self.assertIsNotNone(await self._advance(asked))
        start = start + timedelta(days=7)
        short = await self._approve(start, start + timedelta(days=1),
                                    leave_type=await self._leave_type("Always", min_days=5))
        self.assertIsNone(await self._advance(short))
        # Time off already under way is simply paid on that month's payslip.
        R = get_model("TimeOffRequest")
        past = await R.create(employee=self.emp.id, time_off_type=self.annual.id,
                              date_from=date(2024, 1, 8), date_to=date(2024, 1, 12))
        await R.action_approve([await R.filter(id=past.id).first()])
        self.assertIsNone(await P.filter(time_off_request=past.id).first())

    async def test_an_advance_made_by_hand_takes_its_period_from_the_time_off(self):
        P = get_model("Payslip")
        start = self._monday_on_or_after(date(self.year, 1, 10))
        lr = await self._approve(start, start + timedelta(days=4), leave_type=await self._leave_type("Never"))
        slip = await P.create(employee=self.emp.id, contract=self.contract.id,
                              settlement_type="Leave Advance", time_off_request=lr.id)
        slip = await P.filter(id=slip.id).first()
        self.assertEqual((slip.date_from, slip.date_to, slip.time_off_days),
                         (start, start + timedelta(days=4), 5.0))
        with self.assertRaises(FullfinityError):  # one advance per time off
            await P.create(employee=self.emp.id, contract=self.contract.id,
                           settlement_type="Leave Advance", time_off_request=lr.id)
        R = get_model("TimeOffRequest")
        draft = await R.create(employee=self.emp.id, time_off_type=self.annual.id,
                               date_from=start + timedelta(days=14), date_to=start + timedelta(days=15))
        with self.assertRaises(FullfinityError):  # only approved time off is paid
            await P.create(employee=self.emp.id, contract=self.contract.id,
                           settlement_type="Leave Advance", time_off_request=draft.id)

    async def test_the_handler_gets_a_to_do_due_when_the_money_is(self):
        user = (await get_model("User").create(
            name="Payroll Officer", email=f"payroll-{uuid.uuid4().hex[:6]}@example.com"
        ))[0]
        await get_model("CompanyConfig").set_value("payroll_leave_advance_user", user.id, self.contract.company_id)
        start = self._monday_on_or_after(date(self.year, 1, 10))
        adv = await self._advance(await self._approve(start, start + timedelta(days=4)))
        Activity = get_model("Activity")
        todo = await Activity.filter(model="Payslip", record=adv.id).first()
        self.assertIsNotNone(todo)
        self.assertEqual((todo.assigned_to_id, todo.deadline), (user.id, adv.payment_due))
        adv = await self._lock(adv)
        await get_model("Payslip").action_mark_paid([adv])
        self.assertTrue((await Activity.filter(id=todo.id).first()).done)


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
        ns = await P.formula_namespace()
        codes = {v["code"] for v in ns["variables"]}
        self.assertIn("wage", codes)
        self.assertIn("overtime_amount", codes)
        self.assertIn("hourly_rate", codes)
        self.assertNotIn("WAGE", codes)  # the duplicate alias is gone
        fn_labels = {f["label"] for f in ns["functions"]}
        self.assertIn(table.code, fn_labels)


class TestAccessSeparation(PayrollBase):
    """Contracts & payroll are firewalled from general HR. Only the dedicated
    Contract Manager / Payroll groups reach them; an HR Manager (with no payroll/
    contract group) gets neither. Full lockdown — no employee self-service view.

    Verified against the composed per-user access registry (model-level ACLs +
    group implication), which is the source of truth the ORM enforces at runtime.
    (The test harness runs test bodies elevated, so a live `.all()` can't observe
    ACL denial — the registry is the deterministic check.)"""

    async def _readable_models(self, *group_identifiers):
        """The set of models a user in exactly these groups may READ."""
        User = get_model("User")
        Group = get_model("Group")
        ids = [(await Group.filter(identifier=g).first()).id for g in group_identifiers]
        user = await User.create(
            name="+".join(group_identifiers),
            email=f"acl-{uuid.uuid4().hex[:8]}@x.com",
            groups=[["link", ids]],
        )
        env = type(self).env
        await env.build_caches(only_user_registry=True)
        entry = env.user_registry.get(user.id, {})
        return {ma["model"] for ma in entry.get("model_access", []) if ma.get("read")}

    async def test_hr_manager_cannot_read_contracts_or_payroll(self):
        readable = await self._readable_models("hr_manager")
        self.assertNotIn("Contract", readable)
        self.assertNotIn("SalaryStructure", readable)
        self.assertNotIn("Payslip", readable)
        # sanity: an HR Manager still governs the directory
        self.assertIn("Employee", readable)

    async def test_contract_manager_reads_contracts_not_payroll(self):
        readable = await self._readable_models("contract_manager")
        self.assertIn("Contract", readable)
        self.assertIn("SalaryStructure", readable)
        self.assertIn("Employee", readable)  # implies hr_user → directory read
        self.assertNotIn("Payslip", readable)

    async def test_payroll_user_reads_everything_needed_to_run_payslips(self):
        # payroll_user implies contract_manager (contracts/structures) and its own payroll
        # models, and reads Overtime (the payslip's "Overtime" tab). Compute reads the rest
        # elevated, so no standing see-all on attendance/leave is granted; the overtime a
        # payslip shows is row-scoped to payslip-linked rows (not asserted here — the harness
        # runs elevated, so row-scoping can't be observed; see class docstring).
        readable = await self._readable_models("payroll_user")
        self.assertIn("Payslip", readable)
        self.assertIn("Contract", readable)
        self.assertIn("SalaryStructure", readable)
        self.assertIn("Overtime", readable)


class TestSettlement(PayrollBase):
    """Whether the money actually left the bank — the axis `state` never carried.

    Locking a payslip finalises the FIGURES. Before these fields existed, a run that was
    only partly paid (a late starter, a correction, someone taking a cheque) was
    unanswerable: the control account showed a residue and you worked the names out by
    hand.
    """

    async def _locked_slip(self, wage=10000):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st, wage=wage)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        return emp, await P.filter(id=slip.id).first()

    async def test_a_locked_payslip_is_not_yet_paid(self):
        _emp, slip = await self._locked_slip()
        self.assertEqual(slip.state, "Locked")
        self.assertEqual(slip.payment_status, "Unpaid")
        self.assertEqual(slip.amount_due, slip.net)

    async def test_register_payment_settles_in_full(self):
        P = get_model("Payslip")
        _emp, slip = await self._locked_slip()
        settled = await P.register_payment([slip], reference="BANK-001")
        self.assertEqual(len(settled), 1)
        self.assertEqual(settled[0][1], slip.net)

        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Paid")
        self.assertEqual(fresh.amount_paid, slip.net)
        self.assertEqual(fresh.amount_due, 0.0)
        self.assertEqual(fresh.payment_reference, "BANK-001")
        self.assertIsNotNone(fresh.payment_date)

    async def test_a_part_payment_reads_as_partially_paid(self):
        P = get_model("Payslip")
        _emp, slip = await self._locked_slip()
        await P.register_payment([slip], amount=1000.0)
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Partially Paid")
        self.assertEqual(fresh.amount_paid, 1000.0)
        self.assertEqual(fresh.amount_due, round(slip.net - 1000.0, 2))

        # The balance settles the rest and never more — the second call is capped at what
        # is still owed, so an over-payment can't be recorded by paying twice.
        await P.register_payment([fresh], amount=999999.0)
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Paid")
        self.assertEqual(fresh.amount_paid, slip.net)

    async def test_paying_twice_is_a_no_op(self):
        """What makes re-issuing a salary file safe rather than a double payment."""
        P = get_model("Payslip")
        _emp, slip = await self._locked_slip()
        await P.register_payment([slip])
        again = await P.register_payment([await P.filter(id=slip.id).first()])
        self.assertEqual(again, [])
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.amount_paid, slip.net)

    async def test_an_unlocked_payslip_cannot_be_paid(self):
        sched = await self._weekday_schedule()
        st = await self._structure()
        emp, contract = await self._running_contract(sched, st)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        with self.assertRaises(FullfinityError):
            await P.register_payment([await P.filter(id=slip.id).first()])

    async def test_a_draft_never_inherits_a_settled_status(self):
        """A recompute changes the net, so a stale amount_paid must not read as Paid."""
        P = get_model("Payslip")
        _emp, slip = await self._locked_slip()
        await P.register_payment([slip])
        # Drop back to Computed the way a correction would (the figures are in question
        # again) — the settlement marker has to follow.
        await P.update([await P.filter(id=slip.id).first()], state="Computed")
        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Unpaid")
        self.assertEqual(fresh.amount_due, fresh.net)

    async def test_payment_fields_stay_writable_on_a_locked_slip(self):
        """The trap this feature's controlled-edits exclusions exist for.

        Settlement happens WHILE the slip is locked. Leave the payment fields out of the
        `_controlled_edits` exclusions and the record freezes before anyone can be paid —
        and nothing catches it, because the suite runs under an ambient elevate() that
        skips the check entirely. So assert on the RULE rather than on a write.
        """
        P = get_model("Payslip")
        rule = P._controlled_edits[0]
        for field in ("amount_paid", "payment_date", "payment_reference"):
            self.assertIn(field, rule["exclusions"], field)

    async def test_action_mark_paid_reports_the_split(self):
        """A run pays in more than one go, so the button must be able to say 'partial'."""
        P = get_model("Payslip")
        _e1, paid_already = await self._locked_slip()
        _e2, to_pay = await self._locked_slip()
        await P.register_payment([paid_already])

        sched = await self._weekday_schedule()
        st = await self._structure()
        emp3, contract3 = await self._running_contract(sched, st)
        not_locked = await self._payslip(emp3, contract3)

        result = await P.action_mark_paid([
            await P.filter(id=to_pay.id).first(),
            await P.filter(id=paid_already.id).first(),
            await P.filter(id=not_locked.id).first(),
        ])
        self.assertEqual(result["type"], "notify")
        self.assertEqual(result["color"], "green")
        self.assertIn("1", result["message"])
        self.assertEqual((await P.filter(id=to_pay.id).first()).payment_status, "Paid")
        # The one that wasn't locked is untouched, not silently skipped.
        self.assertEqual((await P.filter(id=not_locked.id).first()).state, "Draft")

    async def test_mark_paid_says_so_when_there_is_nothing_to_pay(self):
        P = get_model("Payslip")
        _emp, slip = await self._locked_slip()
        await P.register_payment([slip])
        result = await P.action_mark_paid([await P.filter(id=slip.id).first()])
        self.assertEqual(result["color"], "orange")

    async def test_a_batch_reports_who_is_still_owed(self):
        """The rollups that answer 'is this run actually paid' without opening it.

        The two payslips are attached to the batch directly rather than via Generate:
        Generate correctly draws in every running contract in the company, including ones
        other tests left behind, and a rollup assertion has to know exactly what is in the
        batch. Two slips is also the smallest case that can be PARTLY paid, which is the
        state the rollups exist for.
        """
        sched = await self._weekday_schedule()
        st = await self._structure()
        Run = get_model("PayslipRun")
        P = get_model("Payslip")
        emp_a, contract_a = await self._running_contract(sched, st, wage=10000)
        emp_b, contract_b = await self._running_contract(sched, st, wage=8000)

        run = await Run.create(name="Jan 2024", date_from=JAN_FROM, date_to=JAN_TO,
                               company=contract_a.company_id)
        for emp, contract in ((emp_a, contract_a), (emp_b, contract_b)):
            await P.create(run=run.id, employee=emp.id, contract=contract.id,
                           date_from=JAN_FROM, date_to=JAN_TO, company=run.company_id)
        await Run.action_compute([await Run.filter(id=run.id).first()])
        await Run.action_lock([await Run.filter(id=run.id).first()])

        slip_a = await P.filter(run=run.id, employee=emp_a.id).first()
        slip_b = await P.filter(run=run.id, employee=emp_b.id).first()
        self.assertEqual(await P.filter(run=run.id).count(), 2)
        await P.register_payment([slip_a])

        fresh = await Run.filter(id=run.id).first()
        self.assertEqual(fresh.paid_count, 1)
        self.assertEqual(fresh.unpaid_count, 1)
        self.assertEqual(fresh.amount_outstanding, slip_b.net)

        # Settling the rest closes the batch out — and reports it.
        result = await Run.action_mark_paid([await Run.filter(id=run.id).first()])
        self.assertEqual(result["color"], "green")
        fresh = await Run.filter(id=run.id).first()
        self.assertEqual(fresh.unpaid_count, 0)
        self.assertEqual(fresh.amount_outstanding or 0.0, 0.0)

    async def test_the_demo_batch_is_only_partly_paid(self):
        """A fresh demo has to SHOW an outstanding salary, or the feature looks like
        nothing.

        The Outstanding Pay card, the Awaiting Payment list and the batch rollups all read
        off the one May payslip left unsettled. Settle it and every one of those surfaces
        renders empty on a demo install with no error anywhere — so pin it here rather
        than trusting a comment in the YAML.
        """
        Run = get_model("PayslipRun")
        P = get_model("Payslip")
        run = await Run.filter(identifier="demo_hr_payrun_may").first()
        self.assertIsNotNone(run, "the May demo pay run should be loaded")

        # The stored payment_status is derived at load time from the amount_paid the demo
        # carries — if the backfill/compute ever stopped running, this reads all-Unpaid.
        self.assertEqual(run.paid_count, 4)
        self.assertEqual(run.unpaid_count, 1)

        outstanding = await P.filter(
            run=run.id, payment_status__in=["Unpaid", "Partially Paid"],
        ).all()
        self.assertEqual(len(outstanding), 1)
        self.assertEqual(round(run.amount_outstanding, 2), round(outstanding[0].net, 2))


class TestDeclaredInputs(PayrollBase):
    """An input code is DECLARED (a Payslip Input Type, or an overtime tier) or it is a
    mistake. A declared code reads 0 on a payslip without it — a month with no bonus is
    normal; an undeclared one is refused when the component is saved, naming it."""

    async def _bonus_structure(self):
        await get_model("PayslipInputType").get_or_create(code="bonus", defaults={"name": "Bonus"})
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Bonus {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Bonus", code="bonus_line", component_type="Allowance",
                       amount_type="Code", formula="bonus", sequence=20)
        return st

    async def test_a_declared_input_absent_from_the_payslip_reads_zero(self):
        st = await self._bonus_structure()
        emp, contract = await self._running_contract(await self._weekday_schedule(), st)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        self.assertEqual(next(l.amount for l in fresh.lines if l.code == "bonus_line"), 0.0)
        self.assertEqual(fresh.gross, 10000.0)

    async def test_an_overtime_tier_without_overtime_reads_zero(self):
        await get_model("OvertimeCategory").create(name="Night", code="night", multiplier=1.5)
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Night {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        await C.create(structure=st.id, name="Night", code="night_pay", component_type="Allowance",
                       amount_type="Code", formula="ot_night * hourly_rate", sequence=20)
        emp, contract = await self._running_contract(await self._weekday_schedule(), st)
        slip = await self._payslip(emp, contract)
        P = get_model("Payslip")
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        self.assertEqual(next(l.amount for l in fresh.lines if l.code == "night_pay"), 0.0)

    async def test_an_undeclared_code_is_refused_when_the_formula_is_saved(self):
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        st = await S.create(name=f"Typo {uuid.uuid4().hex[:4]}")
        with self.assertRaises(FullfinityError) as caught:
            await C.create(structure=st.id, name="Bonus", code="bonus_line", component_type="Allowance",
                           amount_type="Code", formula="bonnus * 2", sequence=10)
        self.assertIn("bonnus", str(caught.exception))

    async def test_an_undeclared_base_is_refused_and_an_edit_is_checked_too(self):
        st = await self._bonus_structure()
        C = get_model("SalaryComponent")
        with self.assertRaises(FullfinityError) as caught:
            await C.create(structure=st.id, name="Pension", code="pension", component_type="Deduction",
                           amount_type="Percentage", rate=5, base_code="basci", sequence=30)
        self.assertIn("basci", str(caught.exception))
        bonus = await C.filter(structure=st.id, code="bonus_line").get()
        with self.assertRaises(FullfinityError):
            await bonus.update(formula="bonus + commision")

    async def test_an_input_needs_a_declared_type_and_takes_its_code(self):
        st = await self._bonus_structure()
        emp, contract = await self._running_contract(await self._weekday_schedule(), st)
        slip = await self._payslip(emp, contract)
        Input = get_model("PayslipInput")
        with self.assertRaises(FullfinityError):
            await Input.create(payslip=slip.id, code="not_declared_here", amount=5)
        bonus_type = await get_model("PayslipInputType").filter(code="bonus").get()
        line = await Input.create(payslip=slip.id, input_type=bonus_type.id, amount=300)
        self.assertEqual((line.code, line.name), ("bonus", bonus_type.name))

    async def test_the_formula_editor_offers_the_declared_inputs(self):
        await get_model("PayslipInputType").get_or_create(code="bonus", defaults={"name": "Bonus"})
        ns = await get_model("Payslip").formula_namespace()
        self.assertIn("bonus", {v["code"] for v in ns["variables"]})
