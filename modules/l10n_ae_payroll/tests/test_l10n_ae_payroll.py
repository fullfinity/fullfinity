# SPDX-License-Identifier: Apache-2.0
"""UAE payroll against GPSSA's, the Abu Dhabi Pension Fund's and the labour law's rules.

- GPSSA, new law (first entered work from 31 Oct 2023): 11% employee, 15% employer of which
  the government pays 2.5% below AED 20,000; salary AED 3,000-70,000. The AED 15,000,
  25,000 and 80,000 cases are the published worked examples.
- GPSSA, 1999 law: 5% employee, 12.5% employer, salary up to AED 50,000.
- Abu Dhabi Pension Fund: 11% (from 1 Dec 2023) or 5% employee, 15% employer, salary at
  least AED 6,000, at most 100,000 (new) or 150,000 (in service).
- Gratuity (Decree-Law 33/2021 art. 51), expats only: 21 days' basic a year for five years,
  30 after, after a full year's service, at most two years' total wage.
- The SIF: an EDR reproducing the bank-published sample line, EVP for variable pay, SCR
  last, and the file name the spec gives.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_ae_payroll
"""

import uuid
from datetime import date, datetime

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class UaePayrollTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.uae = await get_model("Country").filter(code="ARE").first()
        self.india = await get_model("Country").filter(code="IND").first()
        self.aed = await get_model("Currency").filter(name="AED").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"Dubai Co {uuid.uuid4().hex[:4]}", country=self.uae.id, currency=self.aed.id,
        ))[0]
        self.schedule = (await get_model("WorkSchedule").create(name=f"Mon-Fri {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await get_model("WorkScheduleLine").create(schedule=self.schedule.id, day_of_week=day, start_time=8.0, end_time=16.0)
        self.gratuity = await get_model("SalaryStructure").filter(identifier="l10n_ae_gratuity_structure").first()

    async def _structure(self, identifier):
        return await get_model("SalaryStructure").filter(identifier=identifier).prefetch_related("components").first()

    async def _employee(self, structure, *, emirati=True, basic=10000.0, housing=5000.0, transport=0.0, other=0.0,
                        registered=None, hire=date(2020, 1, 1)):
        employee = (await get_model("Employee").create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=hire, company=self.company.id,
            nationality=(self.uae if emirati else self.india).id, social_insurance_date=registered,
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.aed.id, date_start=hire,
            wage=basic + housing + transport + other, work_schedule=self.schedule.id, salary_structure=structure.id,
        ))[0]
        components = {c.code: c for c in structure.components}
        for code, amount in (("basic", basic), ("housing", housing), ("transport", transport), ("other_allowances", other)):
            if code in components:
                await get_model("ContractSalaryLine").create(contract=contract.id, component=components[code].id, amount=amount)
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _compute(self, employee, contract, start=date(2026, 11, 1), end=date(2026, 11, 30), **vals):
        Payslip = get_model("Payslip")
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=start, date_to=end, **vals))[0]
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}

    async def _gpssa(self, total, registered):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, basic=total, housing=0.0, registered=registered)
        _slip, lines = await self._compute(employee, contract)
        return lines["gpssa_ee"], lines["gpssa_er"]

    async def test_gpssa_new_law_the_published_examples(self):
        self.assertEqual(await self._gpssa(15000.0, date(2024, 1, 1)), (1650.0, 1875.0))   # employer 12.5% below 20,000
        self.assertEqual(await self._gpssa(25000.0, date(2024, 1, 1)), (2750.0, 3750.0))
        self.assertEqual(await self._gpssa(80000.0, date(2024, 1, 1)), (7700.0, 10500.0))  # capped at 70,000
        self.assertEqual(await self._gpssa(2000.0, date(2024, 1, 1)), (330.0, 375.0))      # floor 3,000

    async def test_gpssa_1999_law(self):
        self.assertEqual(await self._gpssa(15000.0, date(2015, 6, 1)), (750.0, 1875.0))
        self.assertEqual(await self._gpssa(60000.0, None), (2500.0, 6250.0))               # capped at 50,000

    async def test_housing_counts_in_the_contribution_salary(self):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, basic=10000.0, housing=5000.0, registered=date(2024, 1, 1))
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual(lines["gpssa_ee"], 1650.0)                     # 11% of 15,000

    async def test_the_abu_dhabi_pension_fund(self):
        structure = await self._structure("l10n_ae_payroll_structure_adpf")
        employee, contract = await self._employee(structure, basic=15000.0, housing=0.0, registered=date(2024, 2, 1))
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["adpf_ee"], lines["adpf_er"]), (1650.0, 2250.0))
        employee, contract = await self._employee(structure, basic=4000.0, housing=0.0, registered=date(2010, 1, 1))
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["adpf_ee"], lines["adpf_er"]), (300.0, 900.0))           # in service, floor 6,000

    async def test_an_expat_pays_no_pension(self):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, emirati=False)
        slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["gpssa_ee"], lines["gpssa_er"], slip.net), (0.0, 0.0, 15000.0))

    async def _gratuity(self, hire, basic, total, emirati=False, leave=date(2026, 1, 1)):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, emirati=emirati, basic=basic, housing=total - basic, hire=hire)
        _slip, lines = await self._compute(employee, contract, leave, leave, settlement_type="Termination",
                                           salary_structure=self.gratuity.id)
        return lines["gratuity"]

    async def test_the_gratuity(self):
        # 1 Jan 2020 - 1 Jan 2026 is 2,192 days; a year is 365 days (art. 67), a day's
        # wage basic / 30: (5 × 21 + (2,192/365 - 5) × 30) × 200.
        years = 2192 / 365
        self.assertEqual(await self._gratuity(date(2020, 1, 1), 6000.0, 10000.0),
                         round((5 * 21 + (years - 5) * 30) * 200, 2))
        self.assertEqual(await self._gratuity(date(2025, 6, 1), 6000.0, 10000.0), 0.0)      # under a year
        self.assertEqual(await self._gratuity(date(1996, 1, 1), 9000.0, 9000.0), 216000.0)  # capped at 24 months
        self.assertEqual(await self._gratuity(date(2020, 1, 1), 6000.0, 10000.0, emirati=True), 0.0)

    async def test_the_salary_information_file(self):
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        structure = (await S.create(name=f"SIF {uuid.uuid4().hex[:4]}"))[0]
        await C.create(structure=structure.id, name="Basic", code="basic", component_type="Base", amount_type="Fixed", sequence=10)
        await C.create(structure=structure.id, name="Overtime", code="overtime", component_type="Allowance",
                       amount_type="Code", formula="2500", sequence=20)
        structure = await S.filter(id=structure.id).prefetch_related("components").first()
        employee, contract = await self._employee(structure, emirati=False, basic=4000.0, housing=0.0)
        await employee.update(wps_personal_id="915012345663", wps_routing_code="802420101",
                              iban="AE16 0240 0435 2012 3456 701")
        Config = get_model("CompanyConfig")
        await Config.set_value("wps_employer_id", "123456", self.company.id)
        await Config.set_value("wps_bank_routing", "802420101", self.company.id)
        Run = get_model("PayslipRun")
        run = (await Run.create(name="January 2016", date_from=date(2016, 1, 1), date_to=date(2016, 1, 31),
                                company=self.company.id))[0]
        slip, _lines = await self._compute(employee, contract, date(2016, 1, 1), date(2016, 1, 31), run=run.id)
        sif, filename = await Run._wps_records(await Run.filter(id=run.id).first(), [slip], datetime(2016, 1, 26, 11, 30))
        self.assertEqual(sif.split("\r\n")[:-1], [
            "EDR,00915012345663,802420101,AE160240043520123456701,2016-01-01,2016-01-31,31,4000.00,2500.00,0",
            "EVP,00915012345663,802420101,0.00,0.00,0.00,0.00,2500.00,0.00,0.00",
            "SCR,0000000123456,802420101,2016-01-26,1130,012016,1,6500.00,AED,January 2016",
        ])
        self.assertEqual(filename, "0000000123456160126113000.SIF")

        await employee.update(wps_routing_code="12")
        with self.assertRaises(UserError):
            await Run._wps_records(await Run.filter(id=run.id).first(), [slip], datetime(2016, 1, 26, 11, 30))

    async def test_pensions_follow_the_salary_registered_in_january(self):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, basic=15000.0, housing=0.0, registered=date(2024, 1, 1))
        await get_model("Contract").update([contract], social_insurance_wage=12000.0)  # before July's raise
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["gpssa_ee"], lines["gpssa_er"]), (1320.0, 1500.0))

    async def test_unpaid_absence_is_not_service(self):
        structure = await self._structure("l10n_ae_payroll_structure")
        employee, contract = await self._employee(structure, emirati=False, basic=6000.0, housing=4000.0,
                                                  hire=date(2020, 1, 1))
        unpaid = (await get_model("TimeOffType").create(name=f"Unpaid {uuid.uuid4().hex[:4]}", unit="Day",
                                                         is_paid=False, allow_negative=True))[0]
        Request = get_model("TimeOffRequest")
        request = (await Request.create(employee=employee.id, time_off_type=unpaid.id, company=self.company.id,
                                        date_from=date(2023, 3, 6), date_to=date(2023, 3, 10)))[0]   # Mon-Fri
        await Request.action_approve([await Request.filter(id=request.id).first()])
        _slip, lines = await self._compute(employee, contract, date(2026, 1, 1), date(2026, 1, 1),
                                           settlement_type="Termination", salary_structure=self.gratuity.id)
        years = (2192 - 5) / 365
        self.assertEqual(lines["gratuity"], round((5 * 21 + (years - 5) * 30) * 200, 2))

