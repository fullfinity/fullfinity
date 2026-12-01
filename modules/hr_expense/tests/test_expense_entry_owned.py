# SPDX-License-Identifier: Apache-2.0
"""Guard: a posted expense report's entry is cancelled through the report, never by hand.

Cancel Entry on the entry form took the expense and the employee payable out of the books
while the report still read Posted (and owed).

Run: ./fullfinity-server -c config.yaml test --module hr_expense -k test_expense_entry_owned
"""
from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.hr_expense.tests.test_hr_expense import ExpenseBase


class ExpenseEntryOwnedTest(ExpenseBase):
    async def test_entry_refused_and_report_still_cancels(self):
        report = await self._report([{"description": "Taxi", "category": self.category.id, "amount": 20.0}])
        report = await self._advance(report, "action_submit", "action_approve", "action_post")
        JE = get_model("JournalEntry")
        entry = await JE.filter(id=report.journal_entry_id).first()
        self.assertEqual(entry.owner_count, 1)
        with self.assertRaises(UserError):
            await entry.action_cancel()
        self.assertEqual((await JE.filter(id=report.journal_entry_id).first()).state, "Posted")

        report = await self._advance(report, "action_cancel")
        self.assertEqual(report.state, "Cancelled")
        self.assertEqual((await JE.filter(id=report.journal_entry_id).first()).state, "Cancelled")
