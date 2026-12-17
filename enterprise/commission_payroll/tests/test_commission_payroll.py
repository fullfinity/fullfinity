# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

JAN_FROM = date(2024, 1, 1)
JAN_TO = date(2024, 1, 31)
FEB_FROM = date(2024, 2, 1)
FEB_TO = date(2024, 2, 29)


class CommissionPayrollBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.company = await get_model("Company").filter().first()
        cls.currency = await get_model("Currency").filter().first()

    async def _weekday_schedule(self):
        WS = get_model("WorkSchedule")
        WSL = get_model("WorkScheduleLine")
        sched = await WS.create(name=f"Std {uuid.uuid4().hex[:4]}")
        for day in ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]:
            await WSL.create(schedule=sched.id, day_of_week=day, start_time=8.0, end_time=16.0)
        return sched

    async def _structure(self, with_commission_component=False):
        """A minimal structure: Basic = wage. Optionally a component that pays the
        `commission` input as gross (the tax-aware path)."""
        S = get_model("SalaryStructure")
        C = get_model("SalaryComponent")
        st = await S.create(name=f"Std {uuid.uuid4().hex[:4]}")
        await C.create(structure=st.id, name="Basic", code="basic", component_type="Base",
                       amount_type="Code", formula="wage", sequence=10)
        if with_commission_component:
            await C.create(structure=st.id, name="Commission", code="commission",
                           component_type="Allowance", amount_type="Code",
                           formula="commission", sequence=50)
        return st

    async def _salesperson(self):
        user = await get_model("User").create(
            name=f"Rep {uuid.uuid4().hex[:4]}", email=f"rep_{uuid.uuid4().hex[:6]}@example.com"
        )
        emp = await get_model("Employee").create(
            name=f"Emp {uuid.uuid4().hex[:4]}", user=user.id, company=self.company.id
        )
        return user, emp

    async def _running_contract(self, emp, sched, structure, wage=10000):
        Contract = get_model("Contract")
        c = await Contract.create(
            employee=emp.id, date_start=date(2023, 1, 1), wage=wage,
            work_schedule=sched.id, salary_structure=structure.id, company=self.company.id,
        )
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return await Contract.filter(id=c.id).first()

    async def _commission(self, user, amount=200.0, when=date(2024, 1, 15), confirm=True):
        """A commission earned on `when` (drives invoice_date), for `user`."""
        FinancialDocument = get_model("FinancialDocument")
        customer = await get_model("Contact").create(name=f"Cust {uuid.uuid4().hex[:4]}", is_customer=True)
        sale_journal = await get_model("Journal").filter(type="Sale").first()
        invoice = await FinancialDocument.create(
            type="Customer Invoice", contact=customer.id,
            journal=sale_journal.id if sale_journal else None,
            company=self.company.id, currency=self.currency.id, date=when,
        )
        plan = await get_model("CommissionPlan").create(name=f"Plan {uuid.uuid4().hex[:4]}")
        Commission = get_model("Commission")
        c = await Commission.create(
            invoice=invoice.id, user=user.id, plan=plan.id,
            commission_amount=amount, company=self.company.id,
        )
        if confirm:
            await c.action_confirm()
        return await Commission.filter(id=c.id).first()

    async def _slip(self, emp, contract, date_from=JAN_FROM, date_to=JAN_TO):
        return await get_model("Payslip").create(
            employee=emp.id, contract=contract.id,
            date_from=date_from, date_to=date_to, company=self.company.id,
        )


class TestCommissionPayroll(CommissionPayrollBase):
    async def test_commission_paid_as_gross_line_then_settled(self):
        """No commission component in the structure → the bridge adds a gross
        allowance line, and locking settles the commission to Paid."""
        sched = await self._weekday_schedule()
        st = await self._structure()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, st)
        commission = await self._commission(user, amount=200.0)

        P = get_model("Payslip")
        slip = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=slip.id).first()])

        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.gross, 10200.0)   # basic 10000 + commission 200
        self.assertEqual(fresh.net, 10200.0)
        await fresh.fetch_related("lines")
        self.assertIn("commission", {l.code for l in fresh.lines})

        # Linked but not yet paid.
        c = await get_model("Commission").filter(id=commission.id).first()
        self.assertEqual(c.state, "Confirmed")
        self.assertEqual(c.payslip_id, slip.id)

        # Locking settles it.
        await P.update([fresh], state="Locked")
        c = await get_model("Commission").filter(id=commission.id).first()
        self.assertEqual(c.state, "Paid")
        self.assertEqual(c.payment_reference, f"Payslip #{slip.id}")
        self.assertEqual(c.payment_date, JAN_TO)

    async def test_structure_component_consumes_input_no_double_pay(self):
        """A structure component reading the `commission` input pays it — the
        bridge must NOT also add its own line (no double count)."""
        sched = await self._weekday_schedule()
        st = await self._structure(with_commission_component=True)
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, st)
        await self._commission(user, amount=300.0)

        P = get_model("Payslip")
        slip = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=slip.id).first()])

        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        commission_lines = [l for l in fresh.lines if l.code == "commission"]
        self.assertEqual(len(commission_lines), 1)          # exactly one
        self.assertEqual(commission_lines[0].amount, 300.0)
        self.assertEqual(fresh.gross, 10300.0)              # basic 10000 + commission 300 (once)

    async def test_only_confirmed_in_period_are_pulled(self):
        """Draft commissions and out-of-period commissions are ignored."""
        sched = await self._weekday_schedule()
        st = await self._structure()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, st)
        await self._commission(user, amount=200.0, when=date(2024, 1, 15))          # in period, confirmed
        await self._commission(user, amount=99.0, when=date(2024, 1, 20), confirm=False)  # draft
        await self._commission(user, amount=77.0, when=date(2024, 2, 10))            # next month

        P = get_model("Payslip")
        slip = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=slip.id).first()])

        fresh = await P.filter(id=slip.id).first()
        self.assertEqual(fresh.gross, 10200.0)  # only the confirmed in-period 200

    async def test_settlement_slip_pulls_nothing(self):
        """A settlement (termination) payslip never pulls commissions."""
        sched = await self._weekday_schedule()
        st = await self._structure()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, st)
        await self._commission(user, amount=500.0)

        P = get_model("Payslip")
        slip = await P.create(
            employee=emp.id, contract=contract.id, date_from=JAN_FROM, date_to=JAN_TO,
            company=self.company.id, settlement_type="Termination", salary_structure=st.id,
        )
        await P.action_compute([await P.filter(id=slip.id).first()])
        fresh = await P.filter(id=slip.id).first()
        await fresh.fetch_related("lines")
        self.assertNotIn("commission", {l.code for l in fresh.lines})


class TestCommissionInPayslipCurrency(CommissionPayrollBase):
    async def test_a_commission_is_paid_in_the_payslips_currency(self):
        """A commission is held in its company's currency; this company's payroll is worked
        out in another. The period's commissions were summed as plain numbers onto the
        payslip — $200 paid as €200."""
        await self.company.fetch_related("currency")
        foreign = await (
            get_model("Currency").filter(name__neq=self.company.currency.name).include_archived().first()
        )
        if not foreign.active:
            await foreign.update(active=True)
        # 1 foreign unit = 2 home units: a home commission halves on a foreign payslip.
        await get_model("CurrencyRate").create(
            currency=foreign.id, company=self.company.id, rate=2.0, date=date(2023, 12, 1),
        )
        sched = await self._weekday_schedule()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, await self._structure())
        await get_model("CompanyConfig").set_value("payroll_currency", foreign.id, self.company.id)
        await self._commission(user, amount=200.0)

        P = get_model("Payslip")
        slip = await self._slip(emp, contract)
        slip = await P.filter(id=slip.id).first()
        self.assertEqual(slip.currency_id, foreign.id)
        await P.action_compute([slip])

        lines = {line.code: line.amount for line in await get_model("PayslipLine").filter(payslip=slip.id).all()}
        self.assertAlmostEqual(lines["commission"], 100.0, places=2)


class TestCancelReleasesCommissions(CommissionPayrollBase):
    async def test_a_cancelled_payslip_hands_its_commissions_to_the_one_that_redoes_it(self):
        sched = await self._weekday_schedule()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, await self._structure())
        commission = await self._commission(user, amount=200.0)
        P = get_model("Payslip")
        Commission = get_model("Commission")

        first = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=first.id).first()])
        await P.action_lock([await P.filter(id=first.id).first()])
        self.assertEqual((await Commission.filter(id=commission.id).first()).state, "Paid")

        await P.action_cancel([await P.filter(id=first.id).first()])
        c = await Commission.filter(id=commission.id).first()
        self.assertEqual(c.state, "Confirmed")
        self.assertIsNone(c.payslip_id)
        self.assertIsNone(c.payment_date)
        self.assertFalse(c.payment_reference)

        redo = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=redo.id).first()])
        self.assertEqual((await P.filter(id=redo.id).first()).gross, 10200.0)
        self.assertEqual((await Commission.filter(id=commission.id).first()).payslip_id, redo.id)

    async def test_a_commission_on_one_draft_is_not_taken_by_another(self):
        sched = await self._weekday_schedule()
        user, emp = await self._salesperson()
        contract = await self._running_contract(emp, sched, await self._structure())
        commission = await self._commission(user, amount=200.0)
        P = get_model("Payslip")

        first = await self._slip(emp, contract)
        second = await self._slip(emp, contract)
        await P.action_compute([await P.filter(id=second.id).first()])
        self.assertEqual((await P.filter(id=second.id).first()).gross, 10000.0)
        self.assertEqual((await get_model("Commission").filter(id=commission.id).first()).payslip_id, first.id)
