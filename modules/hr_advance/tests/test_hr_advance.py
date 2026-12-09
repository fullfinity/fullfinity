# SPDX-License-Identifier: Apache-2.0
"""Employee advances: the ledger is the one answer to what is owed, and every way money moves
— paying out, repaying, writing off, an opening balance — writes it and the books together.

Run: ./fullfinity-server -c config.yaml test --module hr_advance
"""
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, as_company, FullfinityError, AccessError


class AdvanceBase(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        await cls._books(cls)

    async def _books(cls, name="Adv Co"):
        sfx = uuid.uuid4().hex[:5]
        Currency = get_model("Currency")
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Mapping = get_model("AccountRoleMapping")

        cls.usd = await Currency.filter(name="USD").first()
        cls.company = await Company.create(name=f"{name} {sfx}", currency=cls.usd.id)
        cls.advance_acc = await Account.create(name="Employee Advances", code=f"117-{sfx}", type="Current Assets")
        cls.payable_acc = await Account.create(name="Emp Payable", code=f"21-{sfx}", type="Payable", reconcile=True)
        cls.bank_acc = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        cls.writeoff_acc = await Account.create(name="Write-off", code=f"69-{sfx}", type="Expense")
        cls.expense_acc = await Account.create(name="Travel", code=f"6-{sfx}", type="Expense")
        seq_m = await Sequence.create(identifier=f"adv_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        seq_b = await Sequence.create(identifier=f"adv_bank_{sfx}", prefix="BNK-", size=4, next_number=1)
        cls.misc_journal = await Journal.create(
            name=f"Misc {sfx}", type="Miscellaneous", company=cls.company.id,
            currency=cls.usd.id, numbering_sequence=seq_m.id, default_account=cls.payable_acc.id,
        )
        cls.bank_journal = await Journal.create(
            name=f"Bank {sfx}", type="Bank", company=cls.company.id, currency=cls.usd.id,
            default_account=cls.bank_acc.id, numbering_sequence=seq_b.id,
        )
        await Mapping.set_account("employee_advances", cls.advance_acc.id, cls.company.id)
        await Mapping.set_account("employee_payable", cls.payable_acc.id, cls.company.id)
        await Mapping.set_account("write_off", cls.writeoff_acc.id, cls.company.id)
        cls.employee = await get_model("Employee").create(
            name=f"Emp {sfx}", work_email=f"emp-{sfx}@adv.test", company=cls.company.id,
        )

    async def _advance(self, kind="Loan", amount=1200.0, **vals):
        Advance = get_model("EmployeeAdvance")
        vals.setdefault("recovery_method", "Direct Repayment")
        if kind == "Cash Advance":
            vals.setdefault("due_date", date(2024, 2, 28))
        advance = await Advance.create(
            kind=kind, employee=self.employee.id, amount=amount, date=date(2024, 1, 5), **vals
        )
        return await Advance.filter(id=advance.id).first()

    async def _run(self, advance, *actions):
        Advance = get_model("EmployeeAdvance")
        for action in actions:
            fresh = await Advance.filter(id=advance.id).first()
            await getattr(Advance, action)([fresh])
        return await Advance.filter(id=advance.id).first()

    async def _open(self, **vals):
        return await self._run(await self._advance(**vals), "action_approve", "action_disburse")

    async def _owed(self, advance):
        return await (await get_model("EmployeeAdvance").filter(id=advance.id).first()).balance()

    async def _lines(self, entry_id):
        rows = await get_model("JournalEntryLine").filter(entry=entry_id).all()
        return {(r.account_id, round(r.debit or 0, 2), round(r.credit or 0, 2)) for r in rows}


class TestAdvanceLedger(AdvanceBase):
    async def test_pay_out_books_a_payment_on_the_advance_account(self):
        advance = await self._open(amount=1200.0)
        self.assertEqual(advance.state, "Open")
        self.assertEqual(await self._owed(advance), 1200.0)
        payment = await get_model("Payment").filter(id=advance.disbursement_payment_id).first()
        self.assertEqual(payment.state, "Posted")
        self.assertEqual(payment.type, "Send")
        lines = await self._lines(payment.entry_id)
        self.assertIn((self.advance_acc.id, 1200.0, 0.0), lines)
        # The other side is the bank (or its outstanding-payments leg).
        self.assertEqual(sorted(c for _a, _d, c in lines), [0.0, 1200.0])
        movements = await get_model("AdvanceMovement").filter(advance=advance.id).all()
        self.assertEqual([(m.kind, m.amount) for m in movements], [("Disbursement", 1200.0)])

    async def test_outstanding_is_aggregated_for_the_whole_page(self):
        one = await self._open(amount=500.0)
        two = await self._open(amount=300.0)
        rows = await get_model("EmployeeAdvance").filter(id__in=[one.id, two.id]).all()
        self.assertEqual(sorted(r.outstanding for r in rows), [300.0, 500.0])

    async def test_repayments_settle_it(self):
        advance = await self._open(amount=1000.0)
        await advance.receive_repayment(400.0, date(2024, 2, 1))
        self.assertEqual(await self._owed(advance), 600.0)
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Open")
        movement = await get_model("AdvanceMovement").filter(advance=advance.id, kind="Repayment").first()
        payment = await get_model("Payment").filter(id=movement.payment_id).first()
        self.assertEqual(payment.type, "Receive")
        self.assertIn((self.advance_acc.id, 0.0, 400.0), await self._lines(payment.entry_id))
        with self.assertRaises(FullfinityError):
            await advance.receive_repayment(601.0, date(2024, 2, 2))   # more than owed
        await advance.receive_repayment(600.0, date(2024, 3, 1))
        self.assertEqual((await get_model("EmployeeAdvance").filter(id=advance.id).first()).state, "Settled")

    async def test_the_repayment_dialog_books_the_repayment(self):
        advance = await self._open(amount=250.0)
        result = await get_model("EmployeeAdvance").action_record_repayment([advance])
        self.assertEqual(result["model"], "AdvanceRepayment")
        Dialog = get_model("AdvanceRepayment")
        defaults = await Dialog._default_get(result["ctx"])
        self.assertEqual(defaults["amount"], 250.0)
        dialog = Dialog()
        dialog.advance = advance
        dialog.amount = 100.0
        dialog.date = date(2024, 2, 1)
        await dialog.action_confirm()
        self.assertEqual(await self._owed(advance), 150.0)

    async def test_write_off_expenses_what_is_left_and_ends_it(self):
        advance = await self._open(amount=900.0)
        await advance.receive_repayment(100.0, date(2024, 2, 1))
        advance = await self._run(advance, "action_write_off")
        self.assertEqual(advance.state, "Written Off")
        self.assertEqual(await self._owed(advance), 0.0)
        movement = await get_model("AdvanceMovement").filter(advance=advance.id, kind="Write-off").first()
        self.assertEqual(movement.amount, -800.0)
        lines = await self._lines(movement.journal_entry_id)
        self.assertIn((self.writeoff_acc.id, 800.0, 0.0), lines)
        self.assertIn((self.advance_acc.id, 0.0, 800.0), lines)
        # The entry belongs to the advance: it is not cancelled by hand.
        entry = await get_model("JournalEntry").filter(id=movement.journal_entry_id).first()
        with self.assertRaises(FullfinityError):
            await entry.action_cancel()

    async def test_opening_balance_opens_without_a_payment(self):
        advance = await self._advance(amount=750.0, is_opening_balance=True)
        advance = await self._run(advance, "action_record_opening_balance")
        self.assertEqual(advance.state, "Open")
        self.assertIsNone(advance.disbursement_payment_id)
        movements = await get_model("AdvanceMovement").filter(advance=advance.id).all()
        self.assertEqual([(m.kind, m.amount, m.payment_id) for m in movements], [("Opening Balance", 750.0, None)])
        # It is not an approval request.
        draft = await self._advance(amount=10.0, is_opening_balance=True)
        with self.assertRaises(FullfinityError):
            await get_model("EmployeeAdvance").action_approve([draft])

    async def test_only_an_approved_advance_is_paid_out(self):
        advance = await self._advance()
        with self.assertRaises(FullfinityError):
            await get_model("EmployeeAdvance").action_disburse([advance])

    async def test_amount_must_be_positive(self):
        with self.assertRaises(FullfinityError):
            await self._advance(amount=0.0)

    async def test_an_advance_that_paid_out_is_not_deleted(self):
        advance = await self._open(amount=100.0)
        with self.assertRaises(FullfinityError):
            await get_model("EmployeeAdvance").delete([advance])
        cancelled = await self._run(await self._advance(amount=5.0), "action_cancel")
        await get_model("EmployeeAdvance").delete([cancelled])

    async def test_terms_are_frozen_once_approved(self):
        advance = await self._run(await self._advance(amount=300.0), "action_approve")
        raised = None
        async with self.act_as_role("hr_manager"):
            try:
                await get_model("EmployeeAdvance").update([advance], amount=900.0)
            except FullfinityError as e:
                raised = e
        self.assertIsNotNone(raised, "an approved advance's amount must refuse the edit")

    async def test_an_employee_cannot_pay_out_their_own_advance(self):
        advance = await self._run(await self._advance(amount=300.0), "action_approve")
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await get_model("EmployeeAdvance").action_disburse([advance])


class TestAdvanceFollowsEmployeeCompany(AdvanceBase):
    async def test_advance_takes_the_employees_company_and_pays_from_its_books(self):
        other = await get_model("Company").create(name=f"Other {uuid.uuid4().hex[:4]}", currency=self.usd.id)
        advance = await self._open(amount=200.0)
        self.assertEqual(advance.company_id, self.company.id)
        self.assertNotEqual(advance.company_id, other.id)
        payment = await get_model("Payment").filter(id=advance.disbursement_payment_id).first()
        self.assertEqual(payment.company_id, self.company.id)
        journal = await get_model("Journal").filter(id=payment.journal_id).first()
        self.assertEqual(journal.company_id, self.company.id)
        movement = await get_model("AdvanceMovement").filter(advance=advance.id).first()
        self.assertEqual(movement.company_id, self.company.id)

    async def test_it_never_points_at_another_companys_employee(self):
        Advance = get_model("EmployeeAdvance")
        other = await get_model("Company").create(name=f"Other {uuid.uuid4().hex[:4]}", currency=self.usd.id)
        stranger = await get_model("Employee").create(name="Stranger", company=other.id)
        advance = await self._run(await self._advance(amount=50.0), "action_approve")
        with self.assertRaises(FullfinityError):
            await Advance.update([advance], employee=stranger.id)
        # An advance asked for the other company's employee is that company's, numbered in
        # its own series.
        theirs = await Advance.create(kind="Loan", employee=stranger.id, amount=10.0, recovery_method="Direct Repayment")
        with as_company(other.id):
            theirs = await Advance.filter(id=theirs.id).first()
        self.assertEqual(theirs.company_id, other.id)
