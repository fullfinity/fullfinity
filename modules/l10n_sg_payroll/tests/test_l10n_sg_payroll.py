# SPDX-License-Identifier: Apache-2.0
"""Singapore payroll against CPF Board's own worked examples (cpf.gov.sg, 2026 editions).

- "Examples for computation of Additional Wage (AW) Ceiling": OW $4,500 → CPF 765/900
  (employer/employee); OW $9,000 → capped at $8,000 → 1,360/1,600; a $100,000 January
  bonus against a $6,000 ceiling → 1,020/1,200; a February bonus of $5,000 after a $4,500
  January → 850/1,000 on the bonus; OW $8,000 + AW $2,850.60 → 1,845/2,170 (the combined
  amount rounded once); after the 55th birthday OW $8,000 → 1,280/1,440.
- The rate tables' wage-band formulas, a 1st-year PR on graduated rates, a foreigner (no
  CPF, SDL only), and the SDL and self-help group tables.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_sg_payroll
"""

import uuid
from datetime import date

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.l10n_sg_payroll.models import _cpf


class CpfRulesTest(TestCase):
    async def test_the_wage_bands(self):
        row = _cpf.rates(0, date(2026, 11, 1))                         # citizen, 55 and below
        self.assertEqual(_cpf.contribution(50, 50, row), (0.0, 0.0))
        self.assertEqual(_cpf.contribution(300, 300, row), (51.0, 0.0))          # 17% × 300
        self.assertEqual(_cpf.contribution(600, 600, row), (162.0, 60.0))        # 102 + 0.6 × 100
        self.assertEqual(_cpf.contribution(4500, 4500, row), (1665.0, 900.0))

    async def test_rounding_total_to_the_nearest_dollar_employee_down(self):
        self.assertEqual(_cpf.round_half_up(2.5), 3.0)                 # not banker's rounding
        row = _cpf.rates(0, date(2026, 1, 1))
        self.assertEqual(_cpf.contribution(10850.60, 10850.60, row), (4015.0, 2170.0))

    async def test_age_bands_change_the_month_after_the_birthday(self):
        born = date(1971, 6, 15)
        self.assertEqual(_cpf.age_band(born, date(2026, 6, 1)), 0)     # turns 55 in June: still 37%
        self.assertEqual(_cpf.age_band(born, date(2026, 7, 1)), 1)     # 34% from July
        row = _cpf.rates(1, date(2026, 7, 1))
        total, employee = _cpf.contribution(8000, 8000, row)
        self.assertEqual((total - employee, employee), (1280.0, 1440.0))

    async def test_the_2027_rates_for_senior_workers(self):
        self.assertEqual(_cpf.rates(1, date(2027, 1, 1)), (16.5, 0.57, 35.5, 19))
        self.assertEqual(_cpf.rates(2, date(2027, 1, 1)), (13, 0.39, 26, 13))
        self.assertEqual(_cpf.rates(1, date(2026, 12, 1)), (16, 0.54, 34, 18))

    async def test_permanent_resident_years(self):
        pr = date(2025, 3, 10)
        self.assertEqual(_cpf.pr_year(pr, date(2026, 3, 1)), 1)
        self.assertEqual(_cpf.pr_year(pr, date(2026, 4, 1)), 2)        # month after the 1st anniversary
        self.assertEqual(_cpf.pr_year(pr, date(2027, 4, 1)), 3)
        self.assertEqual(_cpf.rates(0, date(2026, 3, 1), pr=1, scheme="G/G"), (4, 0.15, 9, 5))
        self.assertEqual(_cpf.rates(0, date(2026, 3, 1), pr=1, scheme="F/F"), (17, 0.6, 37, 20))

    async def test_sdl_and_self_help_groups(self):
        # CPF's SDL example: $609.50 → $2, $2,000 → $5, $4,500 → $11.25, $10,000 → $11.25.
        self.assertEqual([_cpf.sdl(w) for w in (609.50, 2000, 4500, 4502.03, 10000)], [2.0, 5.0, 11.25, 11.25, 11.25])
        self.assertEqual(_cpf.shg("CDAC", 4000), 1.5)
        self.assertEqual(_cpf.shg("MBMF", 3500), 15.0)
        self.assertEqual(_cpf.shg("SINDA", 16000), 30.0)
        self.assertEqual(_cpf.shg(None, 4000), 0.0)


class SingaporePayslipTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.singapore = await get_model("Country").filter(code="SGP").first()
        self.india = await get_model("Country").filter(code="IND").first()
        self.sgd = await get_model("Currency").filter(name="SGD").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"Singapore Co {uuid.uuid4().hex[:4]}", country=self.singapore.id, currency=self.sgd.id,
        ))[0]
        self.structure = await get_model("SalaryStructure").filter(identifier="l10n_sg_structure").prefetch_related("components").first()
        self.schedule = (await get_model("WorkSchedule").create(name=f"Mon-Fri {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await get_model("WorkScheduleLine").create(schedule=self.schedule.id, day_of_week=day, start_time=9.0, end_time=17.0)

    async def _employee(self, basic, *, citizen=True, born=date(1985, 1, 1), pr_since=None, fund=None):
        employee = (await get_model("Employee").create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=date(2020, 1, 1), company=self.company.id,
            nationality=(self.singapore if citizen else self.india).id, date_of_birth=born,
            sg_pr_date=pr_since, sg_shg_fund=fund,
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.sgd.id, date_start=date(2020, 1, 1),
            wage=basic, work_schedule=self.schedule.id, salary_structure=self.structure.id,
        ))[0]
        components = {c.code: c for c in self.structure.components}
        await get_model("ContractSalaryLine").create(contract=contract.id, component=components["basic"].id, amount=basic)
        await get_model("ContractSalaryLine").create(contract=contract.id, component=components["allowances"].id, amount=0.0)
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _month(self, employee, contract, year, month, bonus=0.0):
        Payslip = get_model("Payslip")
        end = date(year, month, 28) if month == 2 else date(year, month, 30 if month in (4, 6, 9, 11) else 31)
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=date(year, month, 1), date_to=end))[0]
        if bonus:
            await get_model("PayslipInput").create(payslip=slip.id, name="Bonus", code="bonus", amount=bonus)
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}

    async def test_cpfs_example_ow_4500_then_a_february_bonus(self):
        employee, contract = await self._employee(4500.0)
        slip, lines = await self._month(employee, contract, 2026, 1)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (765.0, 900.0))
        self.assertEqual(slip.cpf_ordinary_wages, 4500.0)
        _slip, lines = await self._month(employee, contract, 2026, 2, bonus=5000.0)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (765.0 + 850.0, 900.0 + 1000.0))

    async def test_cpfs_example_ow_above_the_ceiling_and_a_large_bonus(self):
        employee, contract = await self._employee(9000.0)
        slip, lines = await self._month(employee, contract, 2026, 1, bonus=100000.0)
        # OW capped at $8,000 → 1,360/1,600; AW ceiling 102,000 − 8,000 × 12 = 6,000 → 1,020/1,200.
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (1360.0 + 1020.0, 1600.0 + 1200.0))
        self.assertEqual((slip.cpf_ordinary_wages, slip.cpf_additional_wages), (8000.0, 6000.0))
        await self._month(employee, contract, 2026, 2)
        _slip, lines = await self._month(employee, contract, 2026, 3, bonus=10000.0)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (1360.0, 1600.0))   # ceiling used up

    async def test_a_first_year_pr_and_a_foreigner(self):
        employee, contract = await self._employee(4000.0, citizen=False, pr_since=date(2026, 5, 1))
        _slip, lines = await self._month(employee, contract, 2026, 11)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (160.0, 200.0))     # 9%: 4% + 5%
        employee, contract = await self._employee(10000.0, citizen=False)
        slip, lines = await self._month(employee, contract, 2026, 11)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"], lines["sdl"]), (0.0, 0.0, 11.25))

    async def test_the_self_help_group_fund_and_the_levy(self):
        employee, contract = await self._employee(4000.0, fund="CDAC")
        slip, lines = await self._month(employee, contract, 2026, 11)
        self.assertEqual((lines["shg"], lines["sdl"]), (1.5, 10.0))
        self.assertEqual(slip.net, 4000.0 - 800.0 - 1.5)

    async def test_a_birth_date_is_needed(self):
        employee, contract = await self._employee(4000.0)
        await employee.update(date_of_birth=None)
        with self.assertRaises(UserError):
            await self._month(employee, contract, 2026, 11)


class CpfFileTest(SingaporePayslipTest):
    async def test_the_ezpay_file_reproduces_cpfs_sample(self):
        """CPF's own sample advice (January 2018, CSN 234567891A-PTE-01, advice 04):
        employees on $3,000 and $4,000 — CPF $1,110 and $1,480 — with CDAC, ECF, SINDA and
        MBMF lines, a leaver and a new joiner."""
        from datetime import datetime
        Config = get_model("CompanyConfig")
        await Config.set_value("sg_cpf_uen", "234567891A", self.company.id)
        Run = get_model("PayslipRun")
        run = (await Run.create(name="January 2018", date_from=date(2018, 1, 1), date_to=date(2018, 1, 31),
                                company=self.company.id))[0]
        people = [("MICKEY TAN AH TAN", "S1122334A", 3000.0, "CDAC"), ("JACKIE JACK", "S2122334B", 3000.0, "ECF"),
                  ("RAVIDAVI SINGH S/O RAVIDAVI SINGH", "S3122334C", 4000.0, "SINDA"),
                  ("MUHAMMED ALI BIN MUHAMMED ALI", "S4122334D", 4000.0, "MBMF")]
        Payslip = get_model("Payslip")
        slips = []
        for name, nric, basic, fund in people:
            employee, contract = await self._employee(basic, fund=fund)
            await employee.update(name=name, national_id=nric)
            if name.startswith("MICKEY"):
                await get_model("Contract").update([contract], date_end=date(2018, 1, 31))
            if name.startswith("JACKIE"):
                await employee.update(hire_date=date(2018, 1, 2))
            slip, _lines = await self._month(employee, contract, 2018, 1)
            await Payslip.update([slip], run=run.id)
            await Payslip.action_lock([await Payslip.filter(id=slip.id).first()])
            slips.append(await Payslip.filter(id=slip.id).first())
        content, filename = await Run._cpf_file(await Run.filter(id=run.id).first(), slips, datetime(2018, 1, 29, 18, 33, 15))
        lines = [line.rstrip() for line in content.split("\r\n") if line]
        key = "234567891APTE01 01"
        self.assertTrue(all(len(line) == 150 for line in content.split("\r\n") if line))
        self.assertEqual(lines[0], f"F {key}20180129183315FTP.DTL")
        self.assertIn(f"F0{key}201801010000005180000000000", lines)       # CPF 1,110 × 2 + 1,480 × 2
        # The sample's own detail lines (its advice code 04 is ours 01).
        for detail in (
            f"F1{key}20180101S1122334A00000011100000003000000000000000LMICKEY TAN AH TAN",
            f"F1{key}20180104S1122334A00000000010000000000000000000000 MICKEY TAN AH TAN",
            f"F1{key}20180101S2122334B00000011100000003000000000000000NJACKIE JACK",
            f"F1{key}20180105S2122334B00000000090000000000000000000000 JACKIE JACK",
            f"F1{key}20180101S3122334C00000014800000004000000000000000ERAVIDAVI SINGH S/O RAVIDAVI SINGH",
            f"F1{key}20180103S3122334C00000000070000000000000000000000 RAVIDAVI SINGH S/O RAVIDAVI SINGH",
            f"F1{key}20180101S4122334D00000014800000004000000000000000EMUHAMMED ALI BIN MUHAMMED ALI",
        ):
            self.assertIn(detail, lines)
        self.assertEqual(filename, "234567891APTE01JAN201801.DTL")
        self.assertTrue(lines[-1].startswith(f"F9{key}{len(lines):07d}"))


class CpfYearToDateOpeningTest(SingaporePayslipTest):
    """A company starting on Fullfinity mid-year records the wages earlier payroll subjected to
    CPF, and the yearly Additional Wage ceiling is measured against them."""

    async def test_an_opening_uses_up_the_ceiling_as_payslips_here_would_have(self):
        # CPF's example above, with January run on the previous payroll.
        employee, contract = await self._employee(9000.0)
        await get_model("PayrollYearOpening").create(
            employee=employee.id, date=date(2026, 1, 31), cpf_ordinary_wages=8000.0,
            cpf_additional_wages=6000.0, cpf_additional_paid=100000.0,
        )
        await self._month(employee, contract, 2026, 2)
        slip, lines = await self._month(employee, contract, 2026, 3, bonus=10000.0)
        self.assertEqual((lines["cpf_er"], lines["cpf_emp"]), (1360.0, 1600.0))   # ceiling used up
        self.assertEqual(slip.cpf_additional_wages, 0.0)

    async def test_without_an_opening_the_bonus_attracts_cpf(self):
        # What #307 reported: January unknown, so the ceiling looks unused.
        employee, contract = await self._employee(9000.0)
        await self._month(employee, contract, 2026, 2)
        _slip, lines = await self._month(employee, contract, 2026, 3, bonus=10000.0)
        self.assertGreater(lines["cpf_emp"], 1600.0)
