import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPayrollAccounting(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        sfx = uuid.uuid4().hex[:5]
        Currency = get_model("Currency"); Company = get_model("Company")
        Account = get_model("Account"); Journal = get_model("Journal"); Sequence = get_model("Sequence")
        CompanyConfig = get_model("CompanyConfig")
        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Pay Co {sfx}", currency=cls.usd.id)
        cls.expense = await Account.create(name="Salary Expense", code=f"6-{sfx}", type="Expense")
        cls.net_payable = await Account.create(name="Net Pay Payable", code=f"21-{sfx}", type="Payable")
        cls.ded_payable = await Account.create(name="Deductions Payable", code=f"22-{sfx}", type="Payable")
        seq = await Sequence.create(identifier=f"pay_{sfx}", prefix="PAY/", size=4, next_number=1)
        cls.journal = await Journal.create(name=f"Payroll {sfx}", type="Miscellaneous", company=cls.company.id, currency=cls.usd.id, numbering_sequence=seq.id)
        await CompanyConfig.set_value("payroll_journal", cls.journal.id, cls.company.id)
        await CompanyConfig.set_value("salary_expense_account", cls.expense.id, cls.company.id)
        await CompanyConfig.set_value("net_pay_payable_account", cls.net_payable.id, cls.company.id)
        await CompanyConfig.set_value("deduction_payable_account", cls.ded_payable.id, cls.company.id)

    async def test_post_locked_run_creates_balanced_entry(self):
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id)
        Run = get_model("PayslipRun"); Payslip = get_model("Payslip")
        run = await Run.create(name="Jan", date_from=date(2024, 1, 1), date_to=date(2024, 1, 31), company=self.company.id)
        slip = await Payslip.create(
            run=run.id, employee=emp.id, date_from=date(2024, 1, 1), date_to=date(2024, 1, 31),
            gross=12500, total_deductions=500, net=12000, state="Locked", company=self.company.id,
        )
        await Run.action_post_to_gl([await Run.filter(id=run.id).first()])
        fresh = await Payslip.filter(id=slip.id).first()
        self.assertIsNotNone(fresh.journal_entry_id)
        je = await get_model("JournalEntry").filter(id=fresh.journal_entry_id).first()
        self.assertEqual(je.state, "Posted")
        self.assertEqual(round(je.total_debit, 2), round(je.total_credit, 2))
        rows = await get_model("JournalEntryLine").filter(entry=je.id).all()
        by = {(r.account_id, round(r.debit or 0, 2), round(r.credit or 0, 2)) for r in rows}
        self.assertIn((self.expense.id, 12500.0, 0.0), by)      # salary expense
        self.assertIn((self.net_payable.id, 0.0, 12000.0), by)  # net pay payable
        self.assertIn((self.ded_payable.id, 0.0, 500.0), by)    # deductions payable

    async def test_unverified_structure_blocks_posting(self):
        S = get_model("SalaryStructure")
        st = await S.create(name=f"Unverified {uuid.uuid4().hex[:4]}")  # verified defaults False
        emp = await get_model("Employee").create(name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id)
        Contract = get_model("Contract")
        c = await Contract.create(employee=emp.id, date_start=date(2023, 1, 1), wage=5000, salary_structure=st.id, company=self.company.id)
        Run = get_model("PayslipRun"); Payslip = get_model("Payslip")
        run = await Run.create(name="Feb", date_from=date(2024, 2, 1), date_to=date(2024, 2, 29), company=self.company.id)
        await Payslip.create(run=run.id, employee=emp.id, contract=c.id, date_from=date(2024, 2, 1), date_to=date(2024, 2, 29), gross=5000, net=5000, state="Locked", company=self.company.id)
        from fullfinity.engine.base import FullfinityError
        with self.assertRaises(FullfinityError):
            await Run.action_post_to_gl([await Run.filter(id=run.id).first()])
