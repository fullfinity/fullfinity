# SPDX-License-Identifier: Apache-2.0
"""Bahrain payroll against SIO's and LMRA's own rules.

Every figure is the rule applied by hand to the contract's own pay:
- Contributory wage: basic + fixed allowances, the allowances counting up to 100% of basic,
  at most BHD 4,000 (SIO FAQ on contributory wages).
- Bahraini: pension 7% employee and, for the employer, 15% in 2026 and 16% in 2027 (Law
  14/2022; SIO's table); unemployment 1% employee (the employer's 1% is the Labour Fund's).
- Everyone: work injury 3% employer (art. 47).
- Expat: end of service to SIO, 4.2% for three years then 8.4%, on basic + social allowance
  (PM Decision 109/2023); the employer's own indemnity only for service before 1 March 2024
  (Labour Law art. 116).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_bh_payroll
"""

import base64
import io
import uuid
from datetime import date

from openpyxl import load_workbook

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class BahrainPayrollBase(TestCase):
    async def setUp(self):
        await super().setUp()
        self.bahrain = await get_model("Country").filter(code="BHR").first()
        self.india = await get_model("Country").filter(code="IND").first()
        self.bhd = await get_model("Currency").filter(name="BHD").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"Manama Co {uuid.uuid4().hex[:4]}", country=self.bahrain.id, currency=self.bhd.id,
        ))[0]
        self.structure = await get_model("SalaryStructure").filter(identifier="l10n_bh_payroll_structure").prefetch_related("components").first()
        self.indemnity = await get_model("SalaryStructure").filter(identifier="l10n_bh_eosb_structure").first()
        self.schedule = (await get_model("WorkSchedule").create(name=f"Sun-Thu {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
            await get_model("WorkScheduleLine").create(schedule=self.schedule.id, day_of_week=day, start_time=8.0, end_time=16.0)

    async def _employee(self, *, bahraini=True, basic=800.0, social=100.0, housing=200.0, transport=0.0, other=0.0,
                        hire=date(2020, 1, 1)):
        employee = (await get_model("Employee").create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=hire, company=self.company.id,
            nationality=(self.bahrain if bahraini else self.india).id,
            national_id="850101234", bank_account="BH67 BMAG 0000 1299 1234 56",
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.bhd.id, date_start=hire,
            wage=basic + social + housing + transport + other,
            work_schedule=self.schedule.id, salary_structure=self.structure.id,
        ))[0]
        components = {c.code: c for c in self.structure.components}
        for code, amount in (("basic", basic), ("social_allowance", social), ("housing", housing),
                             ("transport", transport), ("other_allowances", other)):
            await get_model("ContractSalaryLine").create(contract=contract.id, component=components[code].id, amount=amount)
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _compute(self, employee, contract, start, end, **vals):
        Payslip = get_model("Payslip")
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=start, date_to=end, **vals))[0]
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}


class BahrainPayrollTest(BahrainPayrollBase):
    async def test_a_bahraini_in_2026_and_2027(self):
        employee, contract = await self._employee()                       # 800 + 300 allowances = 1,100
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((lines["sio_pension_ee"], lines["sio_unemployment_ee"]), (77.0, 11.0))
        self.assertEqual((lines["sio_pension_er"], lines["sio_injury_er"], lines["sio_eos_er"]), (165.0, 33.0, 0.0))
        _slip, lines = await self._compute(employee, contract, date(2027, 1, 1), date(2027, 1, 31))
        self.assertEqual(lines["sio_pension_er"], 176.0)                  # 16% from 1 January 2027

    async def test_allowances_count_up_to_basic_and_the_wage_up_to_4000(self):
        employee, contract = await self._employee(basic=500.0, social=0.0, housing=700.0)
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_pension_ee"], 70.0)                   # 7% of 500 + 500
        employee, contract = await self._employee(basic=5000.0, social=0.0, housing=0.0)
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_pension_er"], 600.0)                  # 15% of 4,000

    async def test_an_expat_contributes_injury_unemployment_and_end_of_service(self):
        employee, contract = await self._employee(bahraini=False, basic=400.0, social=0.0, housing=100.0,
                                                  hire=date(2025, 1, 1))
        slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((lines["sio_pension_ee"], lines["sio_pension_er"]), (0.0, 0.0))
        self.assertEqual((lines["sio_injury_er"], lines["sio_unemployment_ee"]), (15.0, 5.0))
        self.assertEqual(lines["sio_eos_er"], 16.8)                       # 4.2% of basic, first three years
        employee, contract = await self._employee(bahraini=False, basic=400.0, social=0.0, housing=100.0,
                                                  hire=date(2020, 1, 1))
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_eos_er"], 33.6)                       # 8.4% after three years

    async def test_the_employers_indemnity_covers_service_before_march_2024_only(self):
        employee, contract = await self._employee(bahraini=False, basic=400.0, social=0.0, hire=date(2019, 3, 1))
        _slip, lines = await self._compute(employee, contract, date(2026, 3, 1), date(2026, 3, 1),
                                           settlement_type="Termination", salary_structure=self.indemnity.id)
        self.assertEqual(lines["indemnity"], 1400.0)                      # five years before: (3 × ½ + 2) × 400
        employee, contract = await self._employee(bahraini=True, hire=date(2019, 3, 1))
        _slip, lines = await self._compute(employee, contract, date(2026, 3, 1), date(2026, 3, 1),
                                           settlement_type="Termination", salary_structure=self.indemnity.id)
        self.assertEqual(lines["indemnity"], 0.0)                         # a Bahraini's is the pension's

    async def test_untaken_leave_is_paid_on_basic_and_social_allowance(self):
        # Labour Law art. 47: leave balance compensation on the last basic wage plus the
        # social allowance — housing and transport do not count.
        employee, contract = await self._employee(bahraini=False, basic=600.0, social=60.0, housing=200.0,
                                                  transport=50.0)
        await self.structure.fetch_related("leave_salary_structure")
        leave = self.structure.leave_salary_structure
        self.assertEqual(leave.identifier, "l10n_bh_leave_salary_structure")
        _slip, lines = await self._compute(employee, contract, date(2026, 3, 31), date(2026, 3, 31),
                                           settlement_type="Leave Encashment", salary_structure=leave.id,
                                           time_off_days=10)
        self.assertEqual(lines["leave_salary"], 220.0)                   # 10 × (600 + 60) / 30

    async def test_a_company_can_count_housing_as_basic_wage(self):
        # Housing stays its own payslip line, but the company reckons leave pay on basic +
        # social (the law's) + housing (its own). Picking the social allowance again changes
        # nothing: each component counts once.
        housing = next(c for c in self.structure.components if c.code == "housing")
        social = next(c for c in self.structure.components if c.code == "social_allowance")
        await get_model("SalaryStructure").update(
            [self.structure], extra_basic_wage_components=[["set", [housing.id, social.id]]])
        employee, contract = await self._employee(bahraini=False, basic=600.0, social=60.0, housing=200.0,
                                                  transport=50.0)
        await self.structure.fetch_related("leave_salary_structure")
        _slip, lines = await self._compute(employee, contract, date(2026, 3, 31), date(2026, 3, 31),
                                           settlement_type="Leave Encashment",
                                           salary_structure=self.structure.leave_salary_structure.id,
                                           time_off_days=10)
        self.assertEqual(lines["leave_salary"], round(10 * (600 + 60 + 200) / 30, 3))  # dinars: fils, not cents

    async def test_the_lmra_salary_file(self):
        # Shipped structures arrive unverified; a company confirms the rates before paying
        # from them (the accounting bridge refuses an unverified structure's payment).
        await get_model("SalaryStructure").update([self.structure], verified=True)
        employee, contract = await self._employee()
        Run = get_model("PayslipRun")
        run = (await Run.create(name="November 2026", date_from=date(2026, 11, 1), date_to=date(2026, 11, 30),
                                company=self.company.id))[0]
        slip, _lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30), run=run.id)
        Payslip = get_model("Payslip")
        await Payslip.action_lock([await Payslip.filter(id=slip.id).first()])
        result = await Run.action_bahrain_wps_file([await Run.filter(id=run.id).first()])
        sheet = load_workbook(io.BytesIO(base64.b64decode(result["content"])))["WPS - Salary File"]
        rows = [list(row) for row in sheet.iter_rows(values_only=True)]
        self.assertEqual(rows[0], ["CPR/GCC ID", "Worker Name", "IBAN/Wallet Number", "Currency", "Fixed Salary",
                                   "Social Allowance", "Variable Salary BHD", "Total Amount BHD", "Salary Month", "Salary Year"])
        # Net 1,100 - 77 - 11 = 1,012: social 100 as it is, no variable pay, fixed the rest.
        self.assertEqual(rows[1][2:], ["BH67BMAG00001299123456", "BHD", 912.0, 100.0, 0.0, 1012.0, 11, 2026])
        slip = await Payslip.filter(id=slip.id).first()
        self.assertEqual(slip.payment_status, "Paid")                     # the file is the payment instruction

        await employee.update(bank_account=None)
        with self.assertRaises(UserError):
            await Run.action_bahrain_wps_file([await Run.filter(id=run.id).first()])

    async def test_contributions_follow_the_wage_registered_with_sio(self):
        employee, contract = await self._employee()                       # contract wage 1,100
        await get_model("Contract").update([contract], social_insurance_wage=1000.0)  # January's
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((lines["sio_pension_ee"], lines["sio_pension_er"]), (70.0, 150.0))

    async def test_the_350_floor_for_bahrainis_first_registered_from_october_2026(self):
        employee, contract = await self._employee(basic=300.0, social=0.0, housing=0.0, hire=date(2026, 10, 20))
        await employee.update(social_insurance_date=date(2026, 10, 20))
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_pension_ee"], 24.5)                   # 7% of the BHD 350 floor
        _slip, lines = await self._compute(employee, contract, date(2026, 10, 20), date(2026, 10, 31))
        self.assertEqual(lines["sio_pension_ee"], 21.0)                   # before 13 November: on 300
        old, old_contract = await self._employee(basic=300.0, social=0.0, housing=0.0)
        _slip, lines = await self._compute(old, old_contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_pension_ee"], 21.0)                   # registered before: no floor



class BahrainPayslipKeepsItsFils(BahrainPayrollBase):
    """A dinar has three decimals, and every payslip figure was rounded to two: 4.2% of a
    401.250 basic is 16.853, which the slip paid as 16.85 — a fils short on one line, and
    every total built from the lines short with it."""

    async def test_contributions_and_totals_keep_their_fils(self):
        employee, contract = await self._employee(bahraini=False, basic=401.25, social=0.0, housing=100.25,
                                                  hire=date(2025, 1, 1))
        slip, lines = await self._compute(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["sio_eos_er"], 16.853)            # 4.2% of 401.250 (16.8525, half up)
        self.assertEqual(lines["sio_injury_er"], 15.045)         # 3% of 501.500
        self.assertEqual(lines["sio_unemployment_ee"], 5.015)    # 1% of 501.500
        earned = sum(l.amount for l in slip.lines if l.component_type in ("Base", "Allowance"))
        deducted = sum(l.amount for l in slip.lines if l.component_type == "Deduction")
        self.assertEqual(slip.gross, round(earned, 3))
        self.assertEqual(slip.total_deductions, round(deducted, 3))
        self.assertEqual(slip.net, round(earned - deducted, 3))
