# SPDX-License-Identifier: Apache-2.0
"""India payroll against the official texts and their published figures.

- Budget Speech 2025-26 annexure: new-regime slab tax at Rs 8, 9, 10, 11, 12, 16, 20, 24 and
  50 lakh (slabs unchanged for 2026-27); s. 156 rebate and its marginal relief.
- CBDT Circular 24/2022 Annexure-I (old regime, unchanged): Rs 9 lakh → 96,200; Rs 54 lakh →
  16,38,780; Rs 1.09 crore → 36,86,670; Rs 5,11,000 → 15,288; Rs 8,26,600 → 80,933.
- EPFO wage-ceiling FAQ (Q13): PF at Rs 10,000 / 15,000 / 20,000 / 25,000, and Rs 35,000 for a
  non-EPS member; September 2026 pro-rated across the 17th.
- A full payslip: TDS spread over the tax year, PF on the s. 2(88) wages, ESI, professional
  tax by state, gratuity and the ECR line.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_in_payroll
"""

import uuid
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.l10n_in_payroll.models import _india


class IndiaRulesTest(TestCase):
    async def test_new_regime_slabs_and_rebate(self):
        slab = [_india._slab_tax(lakh * 100000, _india.NEW_REGIME) for lakh in (8, 9, 10, 11, 12, 16, 20, 24, 50)]
        self.assertEqual(slab, [20000, 30000, 40000, 50000, 60000, 120000, 200000, 300000, 1080000])
        self.assertEqual(_india.annual_tax(1200000), 0.0)                 # fully rebated
        self.assertEqual(_india.annual_tax(1210000), 10400.0)             # marginal relief: 10,000 + cess

    async def test_cbdts_old_regime_examples(self):
        for income, tax in ((900000, 96200), (5400000, 1638780), (10900000, 3686670), (511000, 15288), (826600, 80933)):
            self.assertEqual(_india.annual_tax(income, new_regime=False), tax, income)

    async def test_epfos_pf_table(self):
        for wages, row in ((10000, (1200, 833, 367, 50)), (15000, (1800, 1250, 550, 75)),
                           (20000, (2400, 1666, 734, 100)), (25000, (3000, 2083, 917, 125))):
            pf = _india.pf(wages, 25000)
            self.assertEqual((pf["employee"], pf["eps"], pf["employer"], pf["edli"]), row)
        pf = _india.pf(35000, 25000, eps_member=False)
        self.assertEqual((pf["employee"], pf["eps"], pf["employer"]), (3000, 0, 3000))
        self.assertEqual(_india.pf_ceiling(date(2026, 9, 1), date(2026, 9, 30)), 19666.67)
        self.assertEqual(_india.pf_ceiling(date(2026, 8, 1), date(2026, 8, 31)), 15000.0)

    async def test_the_fifty_percent_rule(self):
        self.assertEqual(_india.pf_wages(60000, 90000), 75000)            # excluded pay above half counts
        self.assertEqual(_india.pf_wages(12000, 6000), 12000)

    async def test_esi(self):
        self.assertEqual(_india.esi(18000, 18000, 30), (135.0, 585.0))
        self.assertEqual(_india.esi(22000, 22000, 30), (0.0, 0.0))
        self.assertEqual(_india.esi(5000, 5000, 30), (0.0, 163.0))       # daily average 167: employer only

    async def test_professional_tax(self):
        self.assertEqual(_india.professional_tax("IN-MH", 18000, date(2026, 11, 30)), 200.0)
        self.assertEqual(_india.professional_tax("IN-MH", 18000, date(2026, 11, 30), woman=True), 0.0)
        self.assertEqual(_india.professional_tax("IN-KA", 30000, date(2027, 2, 28)), 300.0)
        self.assertEqual(_india.professional_tax("IN-WB", 35000, date(2026, 11, 30)), 140.0)
        self.assertEqual(_india.professional_tax("IN-WB", 35000, date(2026, 9, 30)), 150.0)
        self.assertIsNone(_india.professional_tax("IN-TN", 35000, date(2026, 11, 30)))


class IndiaPayslipTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.india = await get_model("Country").filter(code="IND").first()
        CountryState = get_model("CountryState")
        self.states = {code: await CountryState.filter(code=code).first() for code in ("IN-KA", "IN-MH", "IN-TN")}
        self.inr = await get_model("Currency").filter(name="INR").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"Bengaluru Co {uuid.uuid4().hex[:4]}", country=self.india.id, currency=self.inr.id,
            state=self.states["IN-KA"].id,
        ))[0]
        self.structure = await get_model("SalaryStructure").filter(identifier="l10n_in_structure").prefetch_related("components").first()
        self.gratuity = await get_model("SalaryStructure").filter(identifier="l10n_in_gratuity_structure").first()
        self.schedule = (await get_model("WorkSchedule").create(name=f"Mon-Fri {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await get_model("WorkScheduleLine").create(schedule=self.schedule.id, day_of_week=day, start_time=9.0, end_time=18.0)

    async def _employee(self, *, basic, da=0.0, hra=0.0, special=0.0, gender="Male", hire=date(2020, 1, 1)):
        employee = (await get_model("Employee").create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=hire, company=self.company.id, nationality=self.india.id,
            date_of_birth=date(1990, 5, 5), gender=gender, in_uan="100000000001",
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.inr.id, date_start=hire,
            wage=basic + da + hra + special, work_schedule=self.schedule.id, salary_structure=self.structure.id,
        ))[0]
        components = {c.code: c for c in self.structure.components}
        for code, amount in (("basic", basic), ("da", da), ("hra", hra), ("special", special)):
            await get_model("ContractSalaryLine").create(contract=contract.id, component=components[code].id, amount=amount)
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _month(self, employee, contract, start, end, **vals):
        Payslip = get_model("Payslip")
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=start, date_to=end, **vals))[0]
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}

    async def test_a_salary_of_one_and_a_half_lakh_under_the_new_regime(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        slip, lines = await self._month(employee, contract, date(2026, 4, 1), date(2026, 4, 30))
        # Year: 18,00,000 − 75,000 = 17,25,000 → 1,45,000 + 4% = 1,50,800, a twelfth this month.
        self.assertEqual(lines["tds"], 12567.0)
        # PF wages: 60,000 + (90,000 − 75,000) = 75,000, within the Rs 15,000 April ceiling.
        self.assertEqual((lines["pf_employee"], lines["eps"], lines["pf_employer"], lines["edli"]), (1800.0, 1250.0, 550.0, 75.0))
        self.assertEqual((lines["esi_employee"], lines["professional_tax"]), (0.0, 200.0))
        self.assertEqual(slip.in_taxable_salary, 150000.0)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(lines["tds"], 12567.0)                            # (1,50,800 − 12,567) / 11

    async def test_esi_and_maharashtras_threshold_for_women(self):
        await self.company.update(state=self.states["IN-MH"].id)
        employee, contract = await self._employee(basic=12000.0, hra=6000.0, gender="Female")
        _slip, lines = await self._month(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual((lines["esi_employee"], lines["esi_employer"]), (135.0, 585.0))
        self.assertEqual((lines["pf_employee"], lines["eps"]), (1440.0, 1000.0))
        self.assertEqual(lines["professional_tax"], 0.0)
        man, man_contract = await self._employee(basic=12000.0, hra=6000.0)
        _slip, lines = await self._month(man, man_contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["professional_tax"], 200.0)

    async def test_a_state_without_a_schedule_is_flagged(self):
        await self.company.update(state=self.states["IN-TN"].id)
        employee, contract = await self._employee(basic=30000.0)
        slip, lines = await self._month(employee, contract, date(2026, 11, 1), date(2026, 11, 30))
        self.assertEqual(lines["professional_tax"], 0.0)
        self.assertTrue(slip.in_pt_not_calculated)

    async def test_gratuity(self):
        employee, contract = await self._employee(basic=30000.0, da=5000.0, hire=date(2019, 1, 1))
        _slip, lines = await self._month(employee, contract, date(2026, 1, 1), date(2026, 1, 1),
                                         settlement_type="Termination", salary_structure=self.gratuity.id)
        self.assertEqual(lines["gratuity"], round(15 * 35000 / 26 * 7, 2))
        employee, contract = await self._employee(basic=30000.0, hire=date(2021, 9, 1))
        _slip, lines = await self._month(employee, contract, date(2026, 1, 1), date(2026, 1, 1),
                                         settlement_type="Termination", salary_structure=self.gratuity.id)
        self.assertEqual(lines["gratuity"], 0.0)                           # under five years

    async def test_the_ecr_line(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        Run = get_model("PayslipRun")
        run = (await Run.create(name="April 2026", date_from=date(2026, 4, 1), date_to=date(2026, 4, 30),
                                company=self.company.id))[0]
        slip, _lines = await self._month(employee, contract, date(2026, 4, 1), date(2026, 4, 30), run=run.id)
        Payslip = get_model("Payslip")
        await Payslip.action_lock([await Payslip.filter(id=slip.id).first()])
        lines = await Run._ecr_lines([await Payslip.filter(id=slip.id).first()])
        self.assertEqual(lines, [f"100000000001#~#{employee.name}#~#150000#~#15000#~#15000#~#15000#~#1800#~#1250#~#550#~#0#~#0"])
        await employee.update(in_uan="123")
        with self.assertRaises(UserError):
            await Run._ecr_lines([await Payslip.filter(id=slip.id).first()])


class IndiaYearToDateOpeningTest(IndiaPayslipTest):
    """TDS for a company that starts on Fullfinity mid-year, and for a new joiner, reads the
    tax year so far from a year-to-date opening instead of treating it as nothing."""

    async def _opening(self, employee, on, **figures):
        return (await get_model("PayrollYearOpening").create(employee=employee.id, date=on, **figures))[0]

    async def test_an_opening_continues_the_year_as_if_it_had_been_paid_here(self):
        # The continuous case (see the first payslip test): April paid here, May's TDS 12,567.
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        await self._opening(employee, date(2026, 4, 30), in_taxable_salary=150000.0, in_tds=12567.0,
                            in_professional_tax=200.0)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(lines["tds"], 12567.0)

    async def test_without_an_opening_the_first_month_ignores_the_months_before(self):
        # What #307 reported: April unknown, so May projects only eleven months.
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertLess(lines["tds"], 12567.0)

    async def test_payslips_up_to_the_opening_are_not_counted_twice(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        await self._month(employee, contract, date(2026, 4, 1), date(2026, 4, 30))
        await self._opening(employee, date(2026, 4, 30), in_taxable_salary=150000.0, in_tds=12567.0)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(lines["tds"], 12567.0)

    async def test_a_new_joiner_brings_the_previous_employers_salary_and_tax(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0, hire=date(2026, 10, 1))
        await self._opening(employee, date(2026, 9, 30), in_taxable_salary=900000.0, in_tds=50000.0)
        _slip, lines = await self._month(employee, contract, date(2026, 10, 1), date(2026, 10, 31))
        # Year: 9,00,000 + 1,50,000 × 6 = 18,00,000 − 75,000 → 1,50,800 tax; less the 50,000
        # deducted, over the six months to March.
        self.assertEqual(lines["tds"], 16800.0)

    async def test_an_opening_of_last_tax_year_does_not_count(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        await self._opening(employee, date(2026, 3, 31), in_taxable_salary=900000.0, in_tds=50000.0)
        _slip, lines = await self._month(employee, contract, date(2026, 4, 1), date(2026, 4, 30))
        self.assertEqual(lines["tds"], 12567.0)

    async def test_the_latest_opening_of_the_year_wins(self):
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        await self._opening(employee, date(2026, 4, 15), in_taxable_salary=1.0, in_tds=1.0)
        await self._opening(employee, date(2026, 4, 30), in_taxable_salary=150000.0, in_tds=12567.0)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(lines["tds"], 12567.0)

    async def test_one_opening_per_employee_and_day(self):
        from fullfinity.engine.base import ValidationError
        employee, _contract = await self._employee(basic=60000.0)
        await self._opening(employee, date(2026, 4, 30), in_tds=1.0)
        with self.assertRaises(ValidationError):
            await self._opening(employee, date(2026, 4, 30), in_tds=2.0)

    async def test_openings_import_from_a_spreadsheet(self):
        from fullfinity.engine.api.api import import_file
        employee, contract = await self._employee(basic=60000.0, hra=45000.0, special=45000.0)
        body = {
            "fields": ["employee", "date", "in_taxable_salary", "in_tds", "in_professional_tax"],
            "data": [
                ["Employee", "As Of", "Taxable Salary", "Income Tax Deducted", "Professional Tax"],
                [employee.name, "04/30/2026", "150000", "12567", "200"],
            ],
            "date_format": "MM/DD/YYYY",
        }
        result = await import_file("PayrollYearOpening", body)
        self.assertEqual(result["summary"]["created"], 1, result)
        _slip, lines = await self._month(employee, contract, date(2026, 5, 1), date(2026, 5, 31))
        self.assertEqual(lines["tds"], 12567.0)
