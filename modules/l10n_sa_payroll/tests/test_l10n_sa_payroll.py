# SPDX-License-Identifier: Apache-2.0
"""Saudi payroll against GOSI's and HRSD's own rules.

Every figure below is the rule applied by hand to the contract's own pay:
- GOSI contribution wage = basic + housing, at least SAR 1,500 (SAR 400 hazards-only), at
  most SAR 45,000 (Social Insurance Law art. 8; GOSI employer FAQ).
- Old system: annuities 9% + 9%. New system (first registered from 3 July 2024): 9.5% each
  from 1 July 2025, 10% from 1 July 2026 … 11% from 1 July 2028 (Resolution 1022; GOSI's
  Contributions guide, including its example of a member hired on 1 January 2025).
- SANED 0.75% + 0.75% for Saudis; occupational hazards 2% employer, for everyone.
- End-of-service award: ½ month a year for five years, a month a year after (art. 84); on
  resignation none under two years, ⅓ to five, ⅔ under ten, all from ten (art. 85).

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_sa_payroll
"""

import base64
import uuid
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class SaudiPayrollTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.saudi_arabia = await get_model("Country").filter(code="SAU").first()
        self.india = await get_model("Country").filter(code="IND").first()
        self.company = (await get_model("Company").create(
            name=f"Riyadh Co {uuid.uuid4().hex[:4]}", country=self.saudi_arabia.id,
        ))[0]
        self.structure = await get_model("SalaryStructure").filter(identifier="l10n_sa_payroll_structure").prefetch_related("components").first()
        self.award = await get_model("SalaryStructure").filter(identifier="l10n_sa_eosb_structure").first()
        WS = get_model("WorkSchedule")
        self.schedule = (await WS.create(name=f"Sun-Thu {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
            await get_model("WorkScheduleLine").create(schedule=self.schedule.id, day_of_week=day, start_time=8.0, end_time=16.0)

    async def _employee(self, *, saudi=True, basic=6000.0, housing=2500.0, transport=0.0, other=0.0,
                        hire=date(2020, 1, 1), registered=None):
        Employee = get_model("Employee")
        employee = (await Employee.create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=hire, company=self.company.id,
            nationality=(self.saudi_arabia if saudi else self.india).id, social_insurance_date=registered,
            national_id=("1" if saudi else "2") + "234567890", bank_account="SA03 8000 0000 6080 1016 7519",
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, date_start=hire, wage=basic + housing + transport + other,
            work_schedule=self.schedule.id, salary_structure=self.structure.id,
        ))[0]
        components = {c.code: c for c in self.structure.components}
        for code, amount in (("basic", basic), ("housing", housing), ("transport", transport), ("other_allowances", other)):
            await get_model("ContractSalaryLine").create(contract=contract.id, component=components[code].id, amount=amount)
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _slip(self, employee, contract, period_from, period_to, **vals):
        Payslip = get_model("Payslip")
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=period_from, date_to=period_to, **vals))[0]
        return slip

    async def _compute(self, slip):
        Payslip = get_model("Payslip")
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}

    async def _month(self, employee, contract, year=2026, month=11):
        end = date(year, month, 30 if month in (4, 6, 9, 11) else 31)
        return await self._compute(await self._slip(employee, contract, date(year, month, 1), end))

    async def test_an_old_system_saudi_pays_nine_percent(self):
        employee, contract = await self._employee()                     # wage 6,000 + 2,500 = 8,500
        slip, lines = await self._month(employee, contract)
        self.assertEqual((lines["gosi_annuity_ee"], lines["saned_ee"]), (765.0, 63.75))
        self.assertEqual((lines["gosi_annuity_er"], lines["saned_er"], lines["hazards_er"]), (765.0, 63.75, 170.0))
        self.assertEqual((slip.total_deductions, slip.employer_cost), (828.75, 998.75))

    async def test_a_new_system_saudi_pays_the_rate_of_the_month(self):
        employee, contract = await self._employee(registered=date(2024, 9, 1))
        _slip, lines = await self._month(employee, contract, 2026, 11)   # 10% from 1 July 2026
        self.assertEqual((lines["gosi_annuity_ee"], lines["gosi_annuity_er"]), (850.0, 850.0))
        _slip, lines = await self._month(employee, contract, 2026, 6)    # still 9.5% in June 2026
        self.assertEqual(lines["gosi_annuity_ee"], 807.5)

    async def test_gosis_own_example_a_member_hired_on_1_january_2025(self):
        employee, contract = await self._employee(registered=date(2025, 1, 1), hire=date(2025, 1, 1))
        _slip, lines = await self._month(employee, contract, 2025, 6)
        self.assertEqual(lines["gosi_annuity_ee"], 765.0)               # 9% until the first step
        _slip, lines = await self._month(employee, contract, 2025, 7)
        self.assertEqual(lines["gosi_annuity_ee"], 807.5)               # 9.5% from 1 July 2025

    async def test_the_contribution_wage_is_capped_and_floored(self):
        employee, contract = await self._employee(basic=40000.0, housing=10000.0)
        _slip, lines = await self._month(employee, contract)
        self.assertEqual(lines["gosi_annuity_ee"], 4050.0)              # 9% of SAR 45,000
        employee, contract = await self._employee(basic=1000.0, housing=0.0)
        _slip, lines = await self._month(employee, contract)
        self.assertEqual(lines["gosi_annuity_ee"], 135.0)               # 9% of SAR 1,500

    async def test_a_non_saudi_is_covered_for_occupational_hazards_only(self):
        employee, contract = await self._employee(saudi=False, transport=500.0)
        slip, lines = await self._month(employee, contract)
        self.assertEqual((lines["gosi_annuity_ee"], lines["saned_ee"], lines["gosi_annuity_er"]), (0.0, 0.0, 0.0))
        self.assertEqual(lines["hazards_er"], 170.0)                     # 2% of basic + housing, not transport
        self.assertEqual(slip.total_deductions, 0.0)
        employee, contract = await self._employee(saudi=False, basic=300.0, housing=0.0)
        _slip, lines = await self._month(employee, contract)
        self.assertEqual(lines["hazards_er"], 8.0)                       # 2% of the SAR 400 floor

    async def test_unpaid_days_come_off_the_contractual_pay_not_the_contribution(self):
        employee, contract = await self._employee(transport=1000.0, other=500.0)   # pay 10,000
        unpaid = (await get_model("TimeOffType").create(name=f"Unpaid {uuid.uuid4().hex[:4]}", unit="Day",
                                                         is_paid=False, allow_negative=True))[0]
        Request = get_model("TimeOffRequest")
        request = (await Request.create(employee=employee.id, time_off_type=unpaid.id, company=self.company.id,
                                        date_from=date(2026, 11, 1), date_to=date(2026, 11, 5)))[0]  # Sun-Thu: 5 days
        await Request.action_approve([await Request.filter(id=request.id).first()])
        slip, lines = await self._month(employee, contract)
        self.assertEqual(slip.working_days - slip.paid_days, 5.0)
        self.assertEqual(lines["unpaid_days"], round(10000 * 5 / slip.working_days, 2))
        self.assertEqual(lines["gosi_annuity_ee"], 765.0)                # still on the full 8,500

    async def _award(self, hire, reason, leave=date(2024, 1, 1)):
        employee, contract = await self._employee(basic=6000.0, housing=2500.0, transport=1000.0, other=500.0, hire=hire)
        slip = await self._slip(employee, contract, leave, leave, settlement_type="Termination",
                                salary_structure=self.award.id, departure_reason=reason)
        return (await self._compute(slip))[1]["eosb"]

    async def test_the_end_of_service_award_and_the_resignation_shares(self):
        # Six years on a last actual wage of 10,000: (5 × ½ + 1) months = 35,000.
        self.assertEqual(await self._award(date(2018, 1, 1), "Termination by Employer"), 35000.0)
        self.assertEqual(await self._award(date(2018, 1, 1), "Resignation"), 23333.33)    # two-thirds
        self.assertEqual(await self._award(date(2020, 1, 1), "Resignation"), 6666.67)     # four years: a third of 20,000
        self.assertEqual(await self._award(date(2022, 7, 1), "Resignation"), 0.0)         # under two years
        self.assertEqual(await self._award(date(2014, 1, 1), "Resignation"), 75000.0)     # ten years: all of it

    async def test_the_wps_salary_data(self):
        employee, contract = await self._employee(transport=1000.0, other=500.0)
        Run = get_model("PayslipRun")
        run = (await Run.create(name="November 2026", date_from=date(2026, 11, 1), date_to=date(2026, 11, 30),
                                company=self.company.id))[0]
        slip = await self._slip(employee, contract, date(2026, 11, 1), date(2026, 11, 30), run=run.id)
        await self._compute(slip)
        Payslip = get_model("Payslip")
        await Payslip.action_lock([await Payslip.filter(id=slip.id).first()])
        result = await Run.action_saudi_wps_data([await Run.filter(id=run.id).first()])
        rows = base64.b64decode(result["content"]).decode().splitlines()
        self.assertEqual(rows[0], "Employee ID,Employee Name,IBAN,Basic Salary,Housing Allowance,Other Earnings,Deductions,Net Pay")
        self.assertEqual(rows[1].split(",")[2:], ["SA0380000000608010167519", "6000.00", "2500.00", "1500.00", "828.75", "9171.25"])

        await employee.update(national_id=None)
        with self.assertRaises(UserError):
            await Run.action_saudi_wps_data([await Run.filter(id=run.id).first()])

    async def test_contributions_follow_the_wage_registered_with_gosi(self):
        employee, contract = await self._employee()                     # contract basic + housing 8,500
        await get_model("Contract").update([contract], social_insurance_wage=7000.0)
        _slip, lines = await self._month(employee, contract)
        self.assertEqual((lines["gosi_annuity_ee"], lines["hazards_er"]), (630.0, 140.0))

    async def test_loans_are_recovered_within_article_92(self):
        """Labor Law art. 92: a loan from the employer may take at most 10% of the wage from
        a payslip. The standard structure carries the limit; Employee Advances applies it."""
        saudi = await get_model("SalaryStructure").filter(identifier="l10n_sa_payroll_structure").first()
        self.assertEqual(saudi.loan_recovery_cap, 10.0)
