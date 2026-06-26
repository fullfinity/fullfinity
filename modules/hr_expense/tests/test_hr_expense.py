import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError


class ExpenseBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        sfx = uuid.uuid4().hex[:5]
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Tax = get_model("Tax")

        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"Exp Co {sfx}", currency=cls.usd.id)
        cls.expense_acc = await Account.create(name="Travel", code=f"6-{sfx}", type="Expense")
        cls.payable_acc = await Account.create(name="Emp Payable", code=f"21-{sfx}", type="Payable")
        cls.bank_acc = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        cls.vat_acc = await Account.create(name="Input VAT", code=f"13-{sfx}", type="Current Assets")

        seq_m = await Sequence.create(identifier=f"exp_misc_{sfx}", prefix="MISC/", size=4, next_number=1)
        seq_b = await Sequence.create(identifier=f"exp_bank_{sfx}", prefix="BNK/", size=4, next_number=1)
        cls.misc_journal = await Journal.create(
            name=f"Misc {sfx}", type="Miscellaneous", company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=seq_m.id, default_account=cls.payable_acc.id,
        )
        cls.bank_journal = await Journal.create(
            name=f"Bank {sfx}", type="Bank", company=cls.company.id, currency=cls.usd.id,
            default_account=cls.bank_acc.id, numbering_sequence=seq_b.id,
        )
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("hr_expense_journal", cls.misc_journal.id, cls.company.id)
        await CompanyConfig.set_value("hr_reimburse_journal", cls.bank_journal.id, cls.company.id)
        await CompanyConfig.set_value("employee_payable_account", cls.payable_acc.id, cls.company.id)

        cls.category = await get_model("ExpenseCategory").create(name=f"Travel {sfx}", account=cls.expense_acc.id)
        cls.employee = await get_model("Employee").create(name=f"Emp {sfx}", company=cls.company.id)

        cls.vat5 = await Tax.create(name=f"VAT 5 {sfx}", rate=5.0, computation_method="Exclusive")
        await get_model("TaxDistribution").create(tax=cls.vat5.id, account=cls.vat_acc.id, refund_account=cls.vat_acc.id, percentage=100.0)

    async def _report(self, lines):
        Report = get_model("ExpenseReport")
        Expense = get_model("Expense")
        report = await Report.create(
            name="Trip", employee=self.employee.id, company=self.company.id, date=date(2024, 1, 10)
        )
        for ln in lines:
            await Expense.create(report=report.id, company=self.company.id, **ln)
        return await Report.filter(id=report.id).first()

    async def _je_lines(self, entry_id):
        rows = await get_model("JournalEntryLine").filter(entry=entry_id).all()
        return {(await self._acc(r), round(r.debit or 0, 2), round(r.credit or 0, 2)) for r in rows}

    async def _acc(self, line):
        return line.account_id

    async def _advance(self, report, *actions):
        Report = get_model("ExpenseReport")
        for a in actions:
            fresh = await Report.filter(id=report.id).first()
            await getattr(Report, a)([fresh])
        return await Report.filter(id=report.id).first()


class TestExpenseFlow(ExpenseBase):
    async def test_full_flow_no_tax(self):
        report = await self._report([{"description": "Taxi", "category": self.category.id, "amount": 100.0}])
        self.assertEqual(report.total, 100.0)
        report = await self._advance(report, "action_submit", "action_approve", "action_post")
        self.assertEqual(report.state, "Posted")
        self.assertIsNotNone(report.journal_entry_id)
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        self.assertEqual(je.state, "Posted")
        self.assertEqual(round(je.total_debit, 2), round(je.total_credit, 2))
        lines = await self._je_lines(report.journal_entry_id)
        self.assertIn((self.expense_acc.id, 100.0, 0.0), lines)
        self.assertIn((self.payable_acc.id, 0.0, 100.0), lines)
        # Reimburse clears the payable against the bank.
        report = await self._advance(report, "action_reimburse")
        self.assertEqual(report.state, "Reimbursed")
        rlines = await self._je_lines(report.reimburse_entry_id)
        self.assertIn((self.payable_acc.id, 100.0, 0.0), rlines)
        self.assertIn((self.bank_acc.id, 0.0, 100.0), rlines)

    async def test_full_flow_with_vat(self):
        report = await self._report([
            {"description": "Hotel", "category": self.category.id, "amount": 100.0, "tax": self.vat5.id},
        ])
        self.assertEqual(report.untaxed_total, 100.0)
        self.assertEqual(report.tax_total, 5.0)
        self.assertEqual(report.total, 105.0)
        report = await self._advance(report, "action_submit", "action_approve", "action_post")
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        self.assertEqual(round(je.total_debit, 2), round(je.total_credit, 2))
        lines = await self._je_lines(report.journal_entry_id)
        self.assertIn((self.expense_acc.id, 100.0, 0.0), lines)   # net expense
        self.assertIn((self.vat_acc.id, 5.0, 0.0), lines)         # recoverable input VAT
        self.assertIn((self.payable_acc.id, 0.0, 105.0), lines)   # gross payable

    async def test_cannot_post_before_approve(self):
        report = await self._report([{"description": "X", "category": self.category.id, "amount": 10.0}])
        Report = get_model("ExpenseReport")
        with self.assertRaises(FullfinityError):
            await Report.action_post([report])

    async def test_submit_requires_a_line(self):
        Report = get_model("ExpenseReport")
        report = await Report.create(name="Empty", employee=self.employee.id, company=self.company.id)
        with self.assertRaises(FullfinityError):
            await Report.action_submit([await Report.filter(id=report.id).first()])
