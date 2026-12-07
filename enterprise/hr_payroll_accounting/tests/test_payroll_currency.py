# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Payroll is worked out in ONE currency and converted at the edges.

A tax bracket's bands, a structure's amounts and a number in a formula are a country's law
written in its money, and carry no currency of their own. A payslip used to be computed in
its contract's currency, so a contract paying in another read all of them in the wrong
money: a euro salary was taxed against bands written in dollars.

Now the payslip is in the company's Payroll Currency. The contract's figures go in at the
period's rate (`Contract.payroll_rate`), and the net comes back out in the contract's
currency (`Payslip.pay_amount`).

Here rather than in hr_payroll: exchange rates belong to invoicing, which payroll alone does
not install, and without rates there is nothing to convert at.

Run with:
    ./fullfinity-server -c config.yaml test --module hr_payroll_accounting -k test_payroll_currency
"""

import uuid
from datetime import date

from fullfinity.engine.base import elevate, get_model, get_user_company
from fullfinity.engine.reports import generate_pdf_bytes

from fullfinity.modules.hr_payroll.tests.test_payslip_lifecycle import JAN_FROM, JAN_TO, LifecycleBase


class PayrollCurrencyBase(LifecycleBase):
    async def setUp(self):
        await super().setUp()
        self.company = await get_user_company(None)
        await self.company.fetch_related("currency")
        Currency = get_model("Currency")
        with elevate():
            self.foreign = await (
                Currency.filter(name__neq=self.company.currency.name).include_archived().first()
            )
            if not self.foreign.active:
                await self.foreign.update(active=True)
            # 1 foreign unit = 2 home units, from before the pay period.
            await get_model("CurrencyRate").create(
                currency=self.foreign.id, company=self.company.id, rate=2.0, date=date(2023, 12, 1),
            )
        # Whatever country the test company is in, its payroll here is in its own currency.
        await self._set_payroll_currency(self.company.currency.id)

    async def _set_payroll_currency(self, currency_id):
        CompanyConfig = get_model("CompanyConfig")
        if currency_id is None:   # never set: the resolver answers
            await CompanyConfig.delete_value("payroll_currency", self.company.id)
        else:
            await CompanyConfig.set_value("payroll_currency", currency_id, self.company.id)

    async def _contract_in(self, currency, structure, wage=9000):
        employee = await get_model("Employee").create(name=f"Emp {uuid.uuid4().hex[:4]}", hire_date=date(2020, 1, 1))
        Contract = get_model("Contract")
        contract = await Contract.create(
            employee=employee.id, company=self.company.id, currency=currency.id,
            date_start=date(2020, 1, 1), wage=wage, work_schedule=(await self._schedule()).id,
            salary_structure=structure.id,
        )
        contract = await Contract.filter(id=contract.id).first()
        self.assertEqual(contract.currency_id, currency.id)
        await Contract.action_run([contract])
        return employee, await Contract.filter(id=contract.id).first()

    async def _computed_slip(self, employee, contract):
        P = get_model("Payslip")
        slip = await P.create(employee=employee.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO)
        await P.action_compute([await P.filter(id=slip.id).first()])
        return await P.filter(id=slip.id).first()

    async def _lines(self, slip):
        return {line.code: line.amount for line in await get_model("PayslipLine").filter(payslip=slip.id).all()}

    async def _structure_with_tax(self):
        """Basic, a $500 housing allowance, and income tax of 10% above $10,000 — every
        amount in the payroll currency, as a country's law states it."""
        structure = await self._structure()
        table = (await get_model("TaxBracketTable").create(
            name="Test Income Tax", code=f"tax_{uuid.uuid4().hex[:6]}",
        ))[0]
        Bracket = get_model("TaxBracket")
        await Bracket.create(table=table.id, from_amount=0, to_amount=10000, rate=0, sequence=10)
        await Bracket.create(table=table.id, from_amount=10000, to_amount=0, rate=10, sequence=20)
        C = get_model("SalaryComponent")
        await C.create(structure=structure.id, name="Housing", code="housing", component_type="Allowance",
                       amount_type="Fixed", default_amount=500.0, sequence=20)
        await C.create(structure=structure.id, name="Income Tax", code="income_tax", component_type="Deduction",
                       amount_type="Bracket", bracket_table=table.id, base_code="basic", sequence=30)
        return structure


class TestPayrollRunsInThePayrollCurrency(PayrollCurrencyBase):
    async def test_a_foreign_contract_is_computed_and_taxed_in_the_payroll_currency(self):
        employee, contract = await self._contract_in(self.foreign, await self._structure_with_tax())
        slip = await self._computed_slip(employee, contract)

        self.assertEqual(slip.currency_id, self.company.currency.id)
        lines = await self._lines(slip)
        # 9,000 foreign is 18,000 home: taxed 10% on the 8,000 above the band. Computed in
        # the contract's money it was 9,000 — inside the 0% band, and no tax at all.
        self.assertAlmostEqual(lines["basic"], 18000.0, places=2)
        self.assertAlmostEqual(lines["income_tax"], 800.0, places=2)
        # The structure's $500 is $500: it is already in the payroll currency.
        self.assertAlmostEqual(lines["housing"], 500.0, places=2)
        self.assertAlmostEqual(slip.net, 18000.0 + 500.0 - 800.0, places=2)

    async def test_the_net_comes_out_in_the_contracts_currency(self):
        employee, contract = await self._contract_in(self.foreign, await self._structure_with_tax())
        slip = await self._computed_slip(employee, contract)

        self.assertEqual(slip.pay_currency_id, self.foreign.id)
        self.assertAlmostEqual(slip.pay_rate, 0.5, places=6)
        self.assertAlmostEqual(slip.pay_amount, slip.net / 2, places=2)
        self.assertTrue(slip.paid_in_other_currency)

    async def test_a_figure_the_contract_states_goes_in_at_the_rate(self):
        employee, contract = await self._contract_in(self.foreign, await self._structure_with_tax())
        await contract.fetch_related("salary_lines", "salary_lines__component")
        housing = next(line for line in contract.salary_lines if line.component.code == "housing")
        # The contract's grid shows the structure's $500 in its own money...
        self.assertAlmostEqual(housing.amount, 250.0, places=2)
        # ...and a figure agreed for this employee goes in at the period's rate.
        await housing.update(amount=300.0)

        lines = await self._lines(await self._computed_slip(employee, contract))
        self.assertAlmostEqual(lines["housing"], 600.0, places=2)

    async def test_a_contract_in_the_payroll_currency_is_unchanged(self):
        employee, contract = await self._contract_in(self.company.currency, await self._structure_with_tax())
        slip = await self._computed_slip(employee, contract)

        lines = await self._lines(slip)
        self.assertAlmostEqual(lines["basic"], 9000.0, places=2)
        self.assertAlmostEqual(lines["housing"], 500.0, places=2)
        self.assertEqual(slip.pay_currency_id, slip.currency_id)
        self.assertAlmostEqual(slip.pay_amount, slip.net, places=2)
        self.assertFalse(slip.paid_in_other_currency)

    async def test_the_payslip_prints_the_net_in_the_contracts_currency(self):
        employee, contract = await self._contract_in(self.foreign, await self._structure_with_tax())
        slip = await self._computed_slip(employee, contract)
        report = await get_model("ReportAction").filter(identifier="payslip_print").first()
        await report.update(report_type="HTML")  # inspect HTML directly; rolled back
        content, _fn, _mt = await generate_pdf_bytes(report_id=report.id, model="Payslip", instance_ids=[slip.id])
        html = content.decode()
        self.assertIn("Net Pay in Contract Currency", html)
        self.assertIn(f"{slip.pay_amount:,.2f}", html)


class TestPayrollCurrencySetting(PayrollCurrencyBase):
    async def _resolved(self):
        return await get_model("Configuration").get_config("payroll_currency", self.company.id)

    async def test_blank_resolves_to_the_countrys_currency(self):
        await self._set_payroll_currency(None)
        Country = get_model("Country")
        with elevate():
            country = await Country.filter(currency=self.foreign.id).first()
            if country is None:
                country = (await Country.create(name="Testland", code="TST", currency=self.foreign.id))[0]
            await self.company.update(country=country.id)
        self.assertEqual(await self._resolved(), self.foreign.id)

    async def test_a_country_currency_not_in_use_falls_back_to_the_companys(self):
        await self._set_payroll_currency(None)
        Country = get_model("Country")
        with elevate():
            dormant = await get_model("Currency").filter(
                id__nin=[self.company.currency.id, self.foreign.id]
            ).include_archived().first()
            await dormant.update(active=False)
            country = (await Country.create(name="Dormantland", code="DMT", currency=dormant.id))[0]
            await self.company.update(country=country.id)
        self.assertEqual(await self._resolved(), self.company.currency.id)

    async def test_a_payslip_follows_the_setting(self):
        await self._set_payroll_currency(self.foreign.id)
        employee, contract = await self._contract_in(self.company.currency, await self._structure_with_tax())
        slip = await self._computed_slip(employee, contract)

        self.assertEqual(slip.currency_id, self.foreign.id)
        # 9,000 home is 4,500 foreign; the payslip's net goes back out as home money.
        self.assertAlmostEqual((await self._lines(slip))["basic"], 4500.0, places=2)
        self.assertEqual(slip.pay_currency_id, self.company.currency.id)
        self.assertAlmostEqual(slip.pay_amount, slip.net * 2, places=2)
