# SPDX-License-Identifier: Apache-2.0
"""A cash advance settled by the expense report that follows it: only what the advance did
not cover is reimbursed, an under-spend stays owed on the advance, and cancelling the report
puts the advance back.

Run: ./fullfinity-server -c config.yaml test --module hr_advance_expense
"""
import uuid
from datetime import date

from fullfinity.engine.base import get_model, FullfinityError
from fullfinity.modules.hr_advance.tests.test_hr_advance import AdvanceBase


class CashAdvanceBase(AdvanceBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("hr_expense_journal", cls.misc_journal.id, cls.company.id)
        await CompanyConfig.set_value("hr_reimburse_journal", cls.bank_journal.id, cls.company.id)
        cls.category = await get_model("ExpenseCategory").create(
            name=f"Travel {uuid.uuid4().hex[:4]}", account=cls.expense_acc.id,
        )

    async def _cash_advance(self, amount):
        return await self._open(kind="Cash Advance", amount=amount, recovery_method="Expense Claim")

    async def _report(self, advance, *amounts):
        Report = get_model("ExpenseReport")
        report = await Report.create(
            name="Trip", employee=self.employee.id, company=self.company.id, date=date(2024, 1, 20),
            advance=advance.id if advance else None,
        )
        for amount in amounts:
            await get_model("Expense").create(
                report=report.id, company=self.company.id, description="Hotel",
                category=self.category.id, amount=amount, date=date(2024, 1, 20),
            )
        return await Report.filter(id=report.id).first()

    async def _through(self, report, *actions):
        Report = get_model("ExpenseReport")
        for action in actions:
            await getattr(Report, action)([await Report.filter(id=report.id).first()])
        return await Report.filter(id=report.id).first()


class TestCashAdvanceSettlement(CashAdvanceBase):
    async def test_cash_advance_defaults_to_expense_claim(self):
        advance = await get_model("EmployeeAdvance").create(
            kind="Cash Advance", employee=self.employee.id, amount=10.0, due_date=date(2024, 1, 31),
        )
        self.assertEqual(advance.recovery_method, "Expense Claim")

    async def test_under_spend_reimburses_nothing_and_stays_owed(self):
        advance = await self._cash_advance(500.0)
        report = await self._report(advance, 300.0)
        report = await self._through(report, "action_submit", "action_approve", "action_post")
        self.assertEqual(report.advance_settled, 300.0)
        self.assertEqual(report.amount_to_reimburse, 0.0)
        self.assertEqual(report.state, "Reimbursed")   # nothing left to pay the employee
        self.assertEqual(await self._owed(advance), 200.0)
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Open")
        # The payable the expenses raised is matched against the advance.
        lines = await self._lines(report.advance_settlement_entry_id)
        self.assertIn((self.payable_acc.id, 300.0, 0.0), lines)
        self.assertIn((self.advance_acc.id, 0.0, 300.0), lines)
        credit = await get_model("JournalEntryLine").filter(
            entry=report.journal_entry_id, account=self.payable_acc.id, credit__gt=0
        ).first()
        self.assertEqual(round(credit.amount_residual, 2), 0.0)
        # The rest is repaid.
        await (await get_model("EmployeeAdvance").filter(id=advance.id).first()).receive_repayment(200.0, date(2024, 2, 1))
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Settled")

    async def test_over_spend_is_reimbursed(self):
        advance = await self._cash_advance(500.0)
        report = await self._report(advance, 600.0, 200.0)
        report = await self._through(report, "action_submit", "action_approve", "action_post")
        self.assertEqual(report.advance_settled, 500.0)
        self.assertEqual(report.amount_to_reimburse, 300.0)
        self.assertEqual(report.state, "Posted")
        self.assertEqual(await self._owed(advance), 0.0)
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Settled")
        report = await self._through(report, "action_reimburse")
        self.assertEqual(report.state, "Reimbursed")
        payment = await get_model("Payment").filter(id=report.reimburse_payment_id).first()
        self.assertEqual(payment.total_amount, 300.0)

    async def test_cancelling_the_report_puts_the_advance_back(self):
        advance = await self._cash_advance(500.0)
        report = await self._report(advance, 300.0)
        report = await self._through(report, "action_submit", "action_approve", "action_post")
        entry_id = report.advance_settlement_entry_id
        report = await self._through(report, "action_cancel")
        self.assertEqual(report.state, "Cancelled")
        self.assertEqual(report.advance_settled, 0.0)
        self.assertEqual(await self._owed(advance), 500.0)
        self.assertEqual((await get_model("JournalEntry").filter(id=entry_id).first()).state, "Cancelled")
        self.assertEqual(
            await get_model("AdvanceMovement").filter(advance=advance.id, kind="Expense Settlement").count(), 0
        )

    async def test_the_settlement_entry_is_not_cancelled_by_hand(self):
        advance = await self._cash_advance(500.0)
        report = await self._through(await self._report(advance, 100.0), "action_submit", "action_approve", "action_post")
        entry = await get_model("JournalEntry").filter(id=report.advance_settlement_entry_id).first()
        with self.assertRaises(FullfinityError):
            await entry.action_cancel()

    async def test_a_report_without_an_advance_is_unchanged(self):
        report = await self._through(await self._report(None, 120.0), "action_submit", "action_approve", "action_post")
        self.assertEqual(report.amount_to_reimburse, 120.0)
        self.assertIsNone(report.advance_settlement_entry_id)

    async def test_a_closed_advance_is_refused_at_posting(self):
        advance = await self._cash_advance(100.0)
        report = await self._through(await self._report(advance, 50.0), "action_submit", "action_approve")
        await get_model("EmployeeAdvance").action_write_off([await get_model("EmployeeAdvance").filter(id=advance.id).first()])
        with self.assertRaises(FullfinityError):
            await get_model("ExpenseReport").action_post([report])
