# SPDX-License-Identifier: Apache-2.0
"""Qatar payroll against the Labour Law, the Social Insurance Law and the WPS specification.

- GRSIA (Social Insurance Law 1/2022), Qataris only: 7% employee, 14% employer, on basic +
  social allowance + housing (housing counting up to QAR 6,000), at most QAR 100,000.
- Gratuity (Labour Law Art. 54): three weeks' last basic wage per year, from one year of
  service, part years in proportion — owed to Qataris too.
- Leave pay on the basic wage (Art. 72).
- The SIF: header titles, header values, record titles, then one record per employee, in
  the layout and file name the specification gives.

Run with:
    ./fullfinity-server -c config.yaml test --module l10n_qa_payroll
"""

import uuid
from datetime import date, datetime

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase

IBAN = "QA58DOHB00001234567890ABCDEFG"  # 29 characters, as a Qatar IBAN is


class QatarPayrollTest(TestCase):
    async def setUp(self):
        await super().setUp()
        self.qatar = await get_model("Country").filter(code="QAT").first()
        self.india = await get_model("Country").filter(code="IND").first()
        self.qar = await get_model("Currency").filter(name="QAR").include_archived().first()
        self.company = (await get_model("Company").create(
            name=f"Doha Co {uuid.uuid4().hex[:4]}", country=self.qatar.id, currency=self.qar.id,
        ))[0]
        self.schedule = (await get_model("WorkSchedule").create(name=f"Sun-Thu {uuid.uuid4().hex[:4]}"))[0]
        for day in ["Sunday", "Monday", "Tuesday", "Wednesday", "Thursday"]:
            await get_model("WorkScheduleLine").create(
                schedule=self.schedule.id, day_of_week=day, start_time=7.0, end_time=15.0,
            )
        self.standard = await get_model("SalaryStructure").filter(
            identifier="l10n_qa_payroll_structure"
        ).prefetch_related("components").first()

    async def _employee(self, *, qatari=True, basic=10000.0, social=0.0, housing=0.0, transport=0.0,
                        hire=date(2020, 1, 1)):
        employee = (await get_model("Employee").create(
            name=f"Employee {uuid.uuid4().hex[:4]}", hire_date=hire, company=self.company.id,
            nationality=(self.qatar if qatari else self.india).id, work_schedule=self.schedule.id,
        ))[0]
        Contract = get_model("Contract")
        contract = (await Contract.create(
            employee=employee.id, company=self.company.id, currency=self.qar.id, date_start=hire,
            wage=basic + social + housing + transport, work_schedule=self.schedule.id,
            salary_structure=self.standard.id,
        ))[0]
        components = {c.code: c for c in self.standard.components}
        for code, amount in (("basic", basic), ("social_allowance", social), ("housing", housing),
                             ("transport", transport)):
            await get_model("ContractSalaryLine").create(
                contract=contract.id, component=components[code].id, amount=amount, amount_type="Fixed",
            )
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        return employee, await Contract.filter(id=contract.id).first()

    async def _compute(self, employee, contract, start=date(2026, 11, 1), end=date(2026, 11, 30), **vals):
        Payslip = get_model("Payslip")
        slip = (await Payslip.create(employee=employee.id, contract=contract.id, company=self.company.id,
                                     date_from=start, date_to=end, **vals))[0]
        await Payslip.action_compute([await Payslip.filter(id=slip.id).first()])
        slip = await Payslip.filter(id=slip.id).prefetch_related("lines").first()
        return slip, {line.code: line.amount for line in slip.lines}

    async def test_the_standard_structure_names_its_settlements(self):
        await self.standard.fetch_related("end_of_service_structure", "leave_salary_structure")
        self.assertEqual(self.standard.end_of_service_structure.identifier, "l10n_qa_gratuity_structure")
        self.assertEqual(self.standard.leave_salary_structure.identifier, "l10n_qa_leave_salary_structure")
        self.assertTrue(self.standard.is_system)

    async def test_grsia_on_basic_social_and_housing_up_to_six_thousand(self):
        employee, contract = await self._employee(basic=20000.0, social=5000.0, housing=8000.0, transport=1500.0)
        _slip, lines = await self._compute(employee, contract)
        # 20,000 + 5,000 + 6,000 (housing capped) = 31,000; transport does not count.
        self.assertEqual((lines["grsia_ee"], lines["grsia_er"]), (2170.0, 4340.0))

    async def test_grsia_stops_at_one_hundred_thousand(self):
        employee, contract = await self._employee(basic=120000.0)
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["grsia_ee"], lines["grsia_er"]), (7000.0, 14000.0))

    async def test_a_non_qatari_pays_no_social_insurance(self):
        employee, contract = await self._employee(qatari=False, basic=20000.0, housing=5000.0)
        _slip, lines = await self._compute(employee, contract)
        self.assertEqual((lines["grsia_ee"], lines["grsia_er"]), (0.0, 0.0))

    async def _gratuity(self, hire, basic, *, qatari=False, on=date(2026, 1, 1)):
        employee, contract = await self._employee(qatari=qatari, basic=basic, housing=4000.0, hire=hire)
        gratuity = await get_model("SalaryStructure").filter(identifier="l10n_qa_gratuity_structure").first()
        _slip, lines = await self._compute(employee, contract, on, on, settlement_type="Termination",
                                           salary_structure=gratuity.id)
        return lines["gratuity"]

    async def test_the_gratuity(self):
        # 1 Jan 2020 - 1 Jan 2026 is six years: 6 × 21 days of basic / 30, allowances aside.
        self.assertEqual(await self._gratuity(date(2020, 1, 1), 9000.0), 37800.0)
        self.assertEqual(await self._gratuity(date(2025, 6, 1), 9000.0), 0.0)          # under a year
        self.assertEqual(await self._gratuity(date(2020, 1, 1), 9000.0, qatari=True), 37800.0)

    async def test_a_company_can_count_housing_and_transport_as_basic_wage(self):
        components = {c.code: c for c in self.standard.components}
        await get_model("SalaryStructure").update(
            [self.standard],
            extra_basic_wage_components=[["set", [components["housing"].id, components["transport"].id]]],
        )
        employee, contract = await self._employee(qatari=False, basic=9000.0, housing=4000.0, transport=1000.0)
        gratuity = await get_model("SalaryStructure").filter(identifier="l10n_qa_gratuity_structure").first()
        _slip, lines = await self._compute(employee, contract, date(2026, 1, 1), date(2026, 1, 1),
                                           settlement_type="Termination", salary_structure=gratuity.id)
        self.assertEqual(lines["gratuity"], 6 * 21 * 14000 / 30)  # six years on 9,000 + 4,000 + 1,000

    async def test_leave_is_paid_on_the_basic_wage(self):
        employee, contract = await self._employee(qatari=False, basic=9000.0, housing=4000.0, transport=1000.0)
        leave = await get_model("SalaryStructure").filter(identifier="l10n_qa_leave_salary_structure").first()
        _slip, lines = await self._compute(employee, contract, date(2026, 11, 30), date(2026, 11, 30),
                                           settlement_type="Leave Encashment", salary_structure=leave.id,
                                           time_off_days=10)
        self.assertEqual(lines["leave_salary"], 3000.0)  # 10 days × 9,000 / 30

    async def _sif_ready(self, employee):
        await employee.update(national_id="27822001001", bank_account=IBAN, qa_wps_bank="DBQ")
        Config = get_model("CompanyConfig")
        await Config.set_value("qa_wps_employer_eid", "10007230", self.company.id)
        await Config.set_value("qa_wps_bank", "CBQ", self.company.id)
        await Config.set_value("qa_wps_iban", IBAN, self.company.id)

    async def test_the_salary_information_file(self):
        employee, contract = await self._employee(qatari=False, basic=15000.0, housing=2500.0)
        await self._sif_ready(employee)
        slip, _lines = await self._compute(employee, contract)
        sif, filename = await get_model("Payslip").qatar_sif([slip], self.company.id, datetime(2026, 11, 26, 9, 52))
        self.assertEqual(sif.split("\r\n")[:-1], [
            "Employer EID,File Creation Date,File Creation Time,Payer EID,Payer QID,Payer Bank Short Name,"
            "Payer IBAN,Salary Year and Month,Total Salaries,Total Records,SIF Version",
            f"10007230,20261126,0952,10007230,,CBQ,{IBAN},202611,17500.00,1,",
            "Record Sequence,Employee QID,Employee Visa ID,Employee Name,Employee Bank Short Name,"
            "Employee Account,Salary Frequency,Number of Working days,Net Salary,Basic Salary,Extra hours,"
            "Extra income,Deductions,Payment Type,Notes / Comments,Housing Allowance,Food Allowance,"
            "Transportation Allowance,Over Time Allowance,Deduction Reason Code,Extra Field 1,Extra Field 2",
            f"000001,27822001001,,{employee.name},DBQ,{IBAN},M,30,17500.00,15000.00,0,2500.00,0.00,"
            "Normal Payment,,2500.00,0.00,0.00,0.00,,,",
        ])
        self.assertEqual(filename, "SIF_10007230_CBQ_20261126_0952.csv")

    async def test_each_deduction_names_its_reason(self):
        employee, contract = await self._employee(qatari=True, basic=15000.0)
        await self._sif_ready(employee)
        slip, _lines = await self._compute(employee, contract)
        sif, _name = await get_model("Payslip").qatar_sif([slip], self.company.id, datetime(2026, 11, 26, 9, 52))
        record = sif.split("\r\n")[3].split(",")
        # Social insurance is no WPS category of its own: "other", and the notes say what.
        self.assertEqual((record[12], record[19]), ("1050.00", "99"))
        self.assertIn("GRSIA", record[14])

    async def test_a_record_needs_the_employees_wps_details(self):
        employee, contract = await self._employee(qatari=False, basic=15000.0)
        await self._sif_ready(employee)
        await employee.update(qa_wps_bank=None)
        slip, _lines = await self._compute(employee, contract)
        with self.assertRaises(UserError):
            await get_model("Payslip").qatar_sif([slip], self.company.id, datetime(2026, 11, 26, 9, 52))
