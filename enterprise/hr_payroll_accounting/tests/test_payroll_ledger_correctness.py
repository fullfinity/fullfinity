# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What payroll leaves in the books: converted to the company's currency, reversible only
by cancelling, and carrying the benefits owed (IAS 19) as provisions."""
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import company_today, get_model, FullfinityError


class PayrollLedgerBase(TestCase):
    # The company's own currency. `usd` names it for the classes written against dollars;
    # a subclass sets another (a dinar company) and gets the same fixture in that currency.
    HOME_CURRENCY = "USD"

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        sfx = uuid.uuid4().hex[:5]
        Account = get_model("Account"); Journal = get_model("Journal"); Sequence = get_model("Sequence")
        CompanyConfig = get_model("CompanyConfig"); Mapping = get_model("AccountRoleMapping")
        cls.usd = await get_model("Currency").filter(name=cls.HOME_CURRENCY).include_archived().first()
        if not cls.usd.active:
            await cls.usd.update(active=True)
        cls.eur = await get_model("Currency").filter(name="EUR").include_archived().first()
        cls.company = await get_model("Company").create(name=f"Ledger Co {sfx}", currency=cls.usd.id)
        cls.expense = await Account.create(name="Salary Expense", code=f"6-{sfx}", type="Expense")
        cls.net_payable = await Account.create(name="Net Pay", code=f"21-{sfx}", type="Payable", reconcile=True)
        cls.ded_payable = await Account.create(name="Deductions", code=f"22-{sfx}", type="Current Liability")
        cls.contrib_payable = await Account.create(name="Contributions", code=f"23-{sfx}", type="Current Liability")
        cls.eos_provision = await Account.create(name="EOSB", code=f"26-{sfx}", type="Non-Current Liability")
        cls.leave_provision = await Account.create(name="Leave Liab", code=f"233-{sfx}", type="Current Liability")
        cls.benefit_expense = await Account.create(name="Benefits", code=f"61-{sfx}", type="Expense")
        cls.salary_advance = await Account.create(name="Salary Advances", code=f"118-{sfx}", type="Current Assets")
        cls.fx_gain = await Account.create(name="FX Gain", code=f"7-{sfx}", type="Other Income")
        cls.fx_loss = await Account.create(name="FX Loss", code=f"8-{sfx}", type="Expense")
        for role, acc in (
            ("salary_expense", cls.expense), ("net_pay_payable", cls.net_payable),
            ("deduction_payable", cls.ded_payable), ("contribution_payable", cls.contrib_payable),
            ("end_of_service_provision", cls.eos_provision), ("leave_provision", cls.leave_provision),
            ("employee_benefit_expense", cls.benefit_expense), ("salary_advance", cls.salary_advance),
            ("currency_exchange_gain", cls.fx_gain), ("currency_exchange_loss", cls.fx_loss),
        ):
            await Mapping.set_account(role, acc.id, cls.company.id)
        seq = await Sequence.create(identifier=f"pl_{sfx}", prefix="PL-", size=4, next_number=1)
        cls.journal = await Journal.create(name=f"Payroll {sfx}", type="Miscellaneous", company=cls.company.id,
                                           currency=cls.usd.id, numbering_sequence=seq.id)
        await CompanyConfig.set_value("payroll_journal", cls.journal.id, cls.company.id)
        cls.bank_account = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        bseq = await Sequence.create(identifier=f"plb_{sfx}", prefix="PLB-", size=4, next_number=1)
        cls.bank_journal = await Journal.create(name=f"Bank {sfx}", type="Bank", company=cls.company.id,
                                                currency=cls.usd.id, numbering_sequence=bseq.id,
                                                default_account=cls.bank_account.id)
        await CompanyConfig.set_value("payroll_payment_journal", cls.bank_journal.id, cls.company.id)

    async def _employee(self, **vals):
        return await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id, **vals
        )

    async def _locked(self, gross=1000.0, net=900.0, deductions=100.0, employer=0.0, currency=None,
                      date_to=date(2024, 3, 31), **vals):
        emp = vals.pop("employee", None) or await self._employee()
        P = get_model("Payslip")
        slip = await P.create(
            employee=emp.id, date_from=date_to.replace(day=1), date_to=date_to,
            gross=gross, total_deductions=deductions, net=net, employer_cost=employer,
            state="Locked", company=self.company.id, currency=(currency or self.usd).id, **vals,
        )
        return await P.filter(id=slip.id).first()

    async def _rows(self, entry_id):
        rows = await get_model("JournalEntryLine").filter(entry=entry_id).all()
        return {(r.account_id, round(r.debit or 0, 2), round(r.credit or 0, 2)) for r in rows}


class TestForeignCurrencyPayroll(PayrollLedgerBase):
    async def test_a_foreign_payslip_posts_converted_at_its_period_end(self):
        CurrencyRate = get_model("CurrencyRate")
        await CurrencyRate.create(currency=self.eur.id, company=self.company.id, date=date(2024, 3, 1), rate=1.20)
        P = get_model("Payslip")
        slip = await self._locked(gross=1000, net=900, deductions=100, employer=50, currency=self.eur)
        entry = await P._post_accrual(slip)
        fresh = await P.filter(id=slip.id).first()
        self.assertAlmostEqual(fresh.exchange_rate, 1.20)
        rows = await self._rows(entry.id)
        self.assertIn((self.expense.id, 1260.0, 0.0), rows)       # (1000 + 50) × 1.2
        self.assertIn((self.net_payable.id, 0.0, 1080.0), rows)
        self.assertIn((self.ded_payable.id, 0.0, 120.0), rows)
        self.assertIn((self.contrib_payable.id, 0.0, 60.0), rows)

    async def test_paying_later_at_another_rate_books_the_difference(self):
        CurrencyRate = get_model("CurrencyRate")
        await CurrencyRate.create(currency=self.eur.id, company=self.company.id, date=date(2024, 3, 1), rate=1.20)
        await CurrencyRate.create(currency=self.eur.id, company=self.company.id, date=date(2024, 4, 5), rate=1.25)
        P = get_model("Payslip")
        slip = await self._locked(gross=1000, net=1000, deductions=0, currency=self.eur)
        await P.register_payment([slip], when=date(2024, 4, 5))
        fresh = await P.filter(id=slip.id).first()
        rows = await self._rows(fresh.payment_entry_id)
        self.assertIn((self.net_payable.id, 1200.0, 0.0), rows)   # cleared at the accrued rate
        self.assertIn((self.bank_account.id, 0.0, 1250.0), rows)  # paid at the day's rate
        self.assertIn((self.fx_loss.id, 50.0, 0.0), rows)
        credit = await get_model("JournalEntryLine").filter(
            entry=fresh.journal_entry_id, account=self.net_payable.id
        ).first()
        self.assertTrue(credit.reconciled)

    async def test_a_foreign_payslip_without_a_rate_refuses_to_post(self):
        gbp = await get_model("Currency").filter(name="GBP").include_archived().first()
        slip = await self._locked(currency=gbp, date_to=date(2001, 1, 31))
        with self.assertRaises(FullfinityError):
            await get_model("Payslip")._post_accrual(slip)


class TestPostedPayslipLifecycle(PayrollLedgerBase):
    async def test_a_posted_payslip_cannot_be_deleted_even_once_cancelled(self):
        P = get_model("Payslip")
        slip = await self._locked()
        await P._post_accrual(slip)
        with self.assertRaises(FullfinityError):
            await P.delete([await P.filter(id=slip.id).first()])
        await P.action_cancel([await P.filter(id=slip.id).first()])
        with self.assertRaises(FullfinityError):
            await P.delete([await P.filter(id=slip.id).first()])

    async def test_cancel_cancels_the_accrual_and_a_repost_rematches_the_payment(self):
        P = get_model("Payslip")
        slip = await self._locked(gross=1000, net=900, deductions=100)
        await P.register_payment([slip])
        paid = await P.filter(id=slip.id).first()
        first_entry = paid.journal_entry_id
        await P.action_cancel([paid])
        self.assertEqual((await get_model("JournalEntry").filter(id=first_entry).first()).state, "Cancelled")
        pay_debit = await get_model("JournalEntryLine").filter(
            entry=paid.payment_entry_id, account=self.net_payable.id
        ).first()
        self.assertFalse(pay_debit.reconciled, "the salary already paid is unmatched, not undone")
        # Correct (back to draft, lock again) and repost: the payment settles the new accrual.
        await P.action_reset_to_draft([await P.filter(id=slip.id).first()])
        await P.update([await P.filter(id=slip.id).first()], state="Locked")
        entry = await P._post_accrual(await P.filter(id=slip.id).first())
        self.assertNotEqual(entry.id, first_entry)
        self.assertTrue((await get_model("JournalEntryLine").filter(id=pay_debit.id).first()).reconciled)
        # The superseded accrual stays cancelled: reopened by hand and posted, it would book
        # the payslip twice.
        superseded = await get_model("JournalEntry").filter(id=first_entry).first()
        self.assertEqual(superseded.owner_count, 1)
        with self.assertRaises(FullfinityError):
            await superseded.action_reset_to_draft()
        self.assertEqual((await get_model("JournalEntry").filter(id=first_entry).first()).state, "Cancelled")


class TestBenefitProvisions(PayrollLedgerBase):
    async def _gratuity_contract(self, wage=3000, hire=date(2020, 1, 1)):
        # Isolate from the shipped/demo annual leave (it accrues from every hire date): this
        # test values only the leave types it creates.
        flagged = await get_model("TimeOffType").filter(accrue_liability=True).all()
        if flagged:
            await get_model("TimeOffType").update(flagged, accrue_liability=False)
        S = get_model("SalaryStructure"); C = get_model("SalaryComponent")
        eos = await S.create(name=f"Gratuity {uuid.uuid4().hex[:4]}", verified=True)
        await C.create(structure=eos.id, name="Gratuity", code="gratuity", component_type="Allowance",
                       amount_type="Code", formula="years_of_service * 21 * daily_rate", sequence=10)
        monthly = await S.create(name=f"Monthly {uuid.uuid4().hex[:4]}", verified=True,
                                 end_of_service_structure=eos.id)
        emp = await self._employee(hire_date=hire)
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=hire, wage=wage, salary_structure=monthly.id,
                                  company=self.company.id, currency=self.usd.id)
        await Contract.action_run([await Contract.filter(id=c.id).first()])
        return emp, await Contract.filter(id=c.id).first(), eos

    async def _balance(self, account):
        rows = await get_model("JournalEntryLine").filter(account=account.id, entry__state="Posted").all()
        return round(sum((r.credit or 0) - (r.debit or 0) for r in rows), 2)

    async def test_remeasurement_carries_the_obligation_and_only_ever_posts_the_difference(self):
        P = get_model("Payslip")
        _emp, contract, _eos = await self._gratuity_contract()
        owed = await P.benefit_obligation(contract, "End of Service", date(2024, 1, 1))
        self.assertGreater(owed, 0)
        posted = await P.remeasure_benefit_provisions(self.company.id, date(2024, 1, 1))
        self.assertEqual(len(posted), 1)
        self.assertEqual(await self._balance(self.eos_provision), owed)
        # Same day again: the books already agree, so nothing is booked.
        self.assertEqual(await P.remeasure_benefit_provisions(self.company.id, date(2024, 1, 1)), [])
        # A month on, only the month's growth is added.
        later = await P.benefit_obligation(contract, "End of Service", date(2024, 2, 1))
        await P.remeasure_benefit_provisions(self.company.id, date(2024, 2, 1))
        self.assertEqual(await self._balance(self.eos_provision), later)
        self.assertEqual(await self._balance(self.benefit_expense), -later)  # expensed as earned

    async def test_paying_the_gratuity_draws_down_the_provision_not_salary_expense(self):
        P = get_model("Payslip")
        emp, contract, eos = await self._gratuity_contract()
        await P.remeasure_benefit_provisions(self.company.id, date(2024, 1, 31))
        carried = await self._balance(self.eos_provision)
        slip = await P.create(
            employee=emp.id, contract=contract.id, date_from=date(2024, 1, 31), date_to=date(2024, 1, 31),
            settlement_type="Termination", salary_structure=eos.id, company=self.company.id,
            currency=self.usd.id,
        )
        await P.action_compute([await P.filter(id=slip.id).first()])
        await P.action_lock([await P.filter(id=slip.id).first()])
        entry = await P._post_accrual(await P.filter(id=slip.id).first())
        gratuity = (await P.filter(id=slip.id).first()).gross
        rows = await self._rows(entry.id)
        self.assertIn((self.eos_provision.id, round(gratuity, 2), 0.0), rows)
        self.assertFalse(any(acc == self.expense.id for acc, _d, _c in rows))
        self.assertLess(abs(await self._balance(self.eos_provision) - round(carried - gratuity, 2)), 0.011)
        # The leaver's contract ends: the next remeasurement releases whatever is left.
        await get_model("Contract").update([contract], state="Expired")
        await P.remeasure_benefit_provisions(self.company.id, date(2024, 2, 1))
        self.assertEqual(await self._balance(self.eos_provision), 0.0)

    async def test_a_remeasurement_with_no_date_is_booked_on_the_companys_day(self):
        """The daily remeasurement dates its entry by the company's day, not the server's:
        `move_clock` moves only the company's clock, so a server-date read shows here."""
        P = get_model("Payslip")
        await self._gratuity_contract()
        with self.move_clock(days=40):
            expected = await company_today(self.company.id)
            posted = await P.remeasure_benefit_provisions(self.company.id)
        self.assertEqual(len(posted), 1)
        self.assertEqual(posted[0].date, expected)

    async def test_untaken_liability_leave_is_provided_for(self):
        P = get_model("Payslip")
        emp, contract, _eos = await self._gratuity_contract(wage=3000)
        annual = await get_model("TimeOffType").create(
            name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, accrue_liability=True,
        )
        await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=annual.id, date=date(2024, 1, 1), quantity=10,
            source="Allocation", company=self.company.id,
        )
        # The contract's structure names no leave-salary structure: the shipped Leave
        # Encashment structure values it, with no setup.
        await P.remeasure_benefit_provisions(self.company.id, date(2024, 1, 31))
        self.assertEqual(await self._balance(self.leave_provision), 1000.0)  # 10 days × 3000/30

    async def test_an_employee_with_no_salary_measures_zero(self):
        P = get_model("Payslip")
        emp, contract, _eos = await self._gratuity_contract(wage=0)
        annual = await get_model("TimeOffType").create(
            name=f"Annual {uuid.uuid4().hex[:4]}", unit="Day", is_paid=True, accrue_liability=True,
        )
        await get_model("TimeOffLedger").create(
            employee=emp.id, time_off_type=annual.id, date=date(2024, 1, 1), quantity=10,
            source="Allocation", company=self.company.id,
        )
        self.assertEqual(await P.benefit_obligation(contract, "Leave", date(2024, 1, 31)), 0.0)
        self.assertEqual(await P.benefit_obligation(contract, "End of Service", date(2024, 1, 31)), 0.0)
        self.assertEqual(await P.remeasure_benefit_provisions(self.company.id, date(2024, 1, 31)), [])


class TestLeaveLiabilityOutOfTheBox(TestCase):
    """A fresh install with no country leave pack and no settings opened still carries the
    leave liability: hr_timeoff ships an accruing Annual type in data/, the provision and
    expense accounts resolve through their roles, and the journal through its type."""

    async def test_the_standard_annual_leave_is_provided_for_with_nothing_configured(self):
        TimeOffType = get_model("TimeOffType")
        annual = await TimeOffType.filter(identifier="hr_timeoff_type_annual").include_archived().first()
        self.assertIsNotNone(annual, "hr_timeoff ships Annual leave on every install")
        # As a fresh install with no pack and no demo stands: the standard Annual is the only
        # type accruing a liability (the demo's replaces it here, and is set aside).
        others = await TimeOffType.filter(accrue_liability=True).all()
        others = [t for t in others if t.id != annual.id]
        if others:
            await TimeOffType.update(others, accrue_liability=False)
        if not annual.active:
            await TimeOffType.update([annual], active=True)

        sfx = uuid.uuid4().hex[:5]
        usd = await get_model("Currency").filter(name="USD").first()
        # A new company: no Key Accounts mapped by hand, no payroll journal chosen.
        company = await get_model("Company").create(name=f"Fresh Co {sfx}", currency=usd.id)
        employee = await get_model("Employee").create(name=f"E {sfx}", company=company.id)
        structure = await get_model("SalaryStructure").create(name=f"Monthly {sfx}", verified=True)
        Contract = get_model("Contract")
        contract = await Contract.create(
            employee=employee.id, date_start=date(2023, 1, 1), wage=3000, salary_structure=structure.id,
            company=company.id, currency=usd.id,
        )
        await Contract.action_run([await Contract.filter(id=contract.id).first()])
        await get_model("TimeOffLedger").create(
            employee=employee.id, time_off_type=annual.id, date=date(2024, 1, 1), quantity=10,
            source="Allocation", company=company.id,
        )

        P = get_model("Payslip")
        posted = await P.remeasure_benefit_provisions(company.id, date(2024, 1, 31))
        self.assertEqual(len(posted), 1, "only the leave liability is owed")
        provision, _role = await P._provision_account("leave_provision", company.id)
        self.assertIsNotNone(provision)
        lines = await get_model("JournalEntryLine").filter(
            account=provision.id, entry__state="Posted", company=company.id
        ).all()
        # 10 untaken days × 3000/30, carried as owed.
        self.assertEqual(round(sum(l.credit - l.debit for l in lines), 2), 1000.0)
        # Running it again books nothing: the books already agree.
        self.assertEqual(await P.remeasure_benefit_provisions(company.id, date(2024, 1, 31)), [])


class TestLeaveSalaryAdvanceLedger(PayrollLedgerBase):
    """Leave salary paid in advance is an ASSET until the payslips covering the leave take it
    back — never salary expense twice, and never a payable owed to someone else."""

    async def test_an_advance_is_carried_as_an_asset_not_expensed(self):
        P = get_model("Payslip")
        adv = await self._locked(gross=2000.0, net=2000.0, deductions=0.0, settlement_type="Leave Advance")
        entry = await P._post_accrual(adv)
        self.assertEqual(await self._rows(entry.id), {
            (self.salary_advance.id, 2000.0, 0.0),
            (self.net_payable.id, 0.0, 2000.0),
        })

    async def test_recovering_it_clears_the_asset_and_leaves_only_real_deductions_payable(self):
        P = get_model("Payslip")
        emp = await self._employee()
        adv = await self._locked(gross=2000.0, net=2000.0, deductions=0.0, settlement_type="Leave Advance",
                                 employee=emp)
        await P._post_accrual(adv)
        # The month: 5,000 gross, 250 pension, and the 2,000 advance taken back.
        month = await self._locked(gross=5000.0, net=2750.0, deductions=2250.0, employee=emp)
        await get_model("PayslipLine").create(
            payslip=month.id, code="leave_advance_recovery", name="Leave salary paid in advance",
            component_type="Deduction", amount=2000.0, leave_advance=adv.id,
        )
        entry = await P._post_accrual(month)
        self.assertEqual(await self._rows(entry.id), {
            (self.expense.id, 5000.0, 0.0),
            (self.net_payable.id, 0.0, 2750.0),
            (self.ded_payable.id, 0.0, 250.0),
            (self.salary_advance.id, 0.0, 2000.0),
        })
        rows = await get_model("JournalEntryLine").filter(account=self.salary_advance.id, entry__state="Posted").all()
        self.assertEqual(round(sum((r.debit or 0) - (r.credit or 0) for r in rows), 2), 0.0)

    async def test_an_advance_handed_back_goes_back_onto_the_asset_not_salary_expense(self):
        P = get_model("Payslip")
        emp = await self._employee()
        adv = await self._locked(gross=2000.0, net=2000.0, deductions=0.0, settlement_type="Leave Advance",
                                 employee=emp)
        month = await self._locked(gross=7000.0, net=6750.0, deductions=250.0, employee=emp)
        await get_model("PayslipLine").create(
            payslip=month.id, code="leave_advance_return", name="Leave salary advance returned",
            component_type="Allowance", amount=2000.0, leave_advance=adv.id,
        )
        entry = await P._post_accrual(month)
        self.assertEqual(await self._rows(entry.id), {
            (self.expense.id, 5000.0, 0.0),
            (self.salary_advance.id, 2000.0, 0.0),
            (self.net_payable.id, 0.0, 6750.0),
            (self.ded_payable.id, 0.0, 250.0),
        })


class TestDinarPayrollKeepsItsFils(PayrollLedgerBase):
    """A Bahraini payslip is paid in dinars, three decimals. Posting rounded every figure to
    two first, so 1,000.125 of salary reached the ledger as 1,000.12 — the slip said one
    thing and the books another, by a fils on every line."""

    HOME_CURRENCY = "BHD"

    async def test_the_accrual_carries_the_slips_exact_fils_and_balances(self):
        P = get_model("Payslip")
        slip = await self._locked(gross=1000.125, net=900.12, deductions=100.005, employer=16.853)
        entry = await P._post_accrual(slip)
        rows = await get_model("JournalEntryLine").filter(entry=entry.id).all()
        by_account = {r.account_id: (r.debit, r.credit) for r in rows}
        self.assertEqual(by_account[self.expense.id], (1016.978, 0.0))         # 1,000.125 + 16.853
        self.assertEqual(by_account[self.net_payable.id], (0.0, 900.12))
        self.assertEqual(by_account[self.ded_payable.id], (0.0, 100.005))
        self.assertEqual(by_account[self.contrib_payable.id], (0.0, 16.853))
        self.assertEqual(round(sum(r.debit for r in rows) - sum(r.credit for r in rows), 9), 0.0)


class TestDeductionsThatSettleABalance(PayrollLedgerBase):
    """A deduction that takes back money the employee owes the company (an employee advance)
    names the account role it settles: credited there, never to Deductions Payable, because
    nobody else is owed it."""

    async def test_a_role_tagged_deduction_credits_its_role(self):
        P = get_model("Payslip"); Line = get_model("PayslipLine")
        slip = await self._locked(gross=1000, net=900, deductions=100)
        await Line.create(payslip=slip.id, code="pension", name="Pension", component_type="Deduction", amount=40.0)
        await Line.create(payslip=slip.id, code="advance_recovery", name="Loan recovery",
                          component_type="Deduction", amount=60.0, settles_account_role="salary_advance")
        entry = await P._post_accrual(slip)
        rows = await self._rows(entry.id)
        self.assertIn((self.expense.id, 1000.0, 0.0), rows)
        self.assertIn((self.net_payable.id, 0.0, 900.0), rows)
        self.assertIn((self.ded_payable.id, 0.0, 40.0), rows)
        self.assertIn((self.salary_advance.id, 0.0, 60.0), rows)
