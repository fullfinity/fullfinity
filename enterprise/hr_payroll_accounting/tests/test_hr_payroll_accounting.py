# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import company_today, get_model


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
        # `reconcile` is what makes a residual computable — without it every line on the
        # account reads a residual of zero, so the control account would look fully cleared
        # the moment anything was posted to it. The shipped charts all set it on this role.
        cls.net_payable = await Account.create(name="Net Pay Payable", code=f"21-{sfx}", type="Payable", reconcile=True)
        cls.ded_payable = await Account.create(name="Deductions Payable", code=f"22-{sfx}", type="Payable")
        seq = await Sequence.create(identifier=f"pay_{sfx}", prefix="PAY-", size=4, next_number=1)
        cls.journal = await Journal.create(name=f"Payroll {sfx}", type="Miscellaneous", company=cls.company.id, currency=cls.usd.id, numbering_sequence=seq.id)
        await CompanyConfig.set_value("payroll_journal", cls.journal.id, cls.company.id)
        Mapping = get_model("AccountRoleMapping")
        await Mapping.set_account("salary_expense", cls.expense.id, cls.company.id)
        await Mapping.set_account("net_pay_payable", cls.net_payable.id, cls.company.id)
        await Mapping.set_account("deduction_payable", cls.ded_payable.id, cls.company.id)
        # The bank side, for the payment half of the story: salaries leave from here.
        cls.bank_account = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        bank_seq = await Sequence.create(identifier=f"paybank_{sfx}", prefix="BNK-", size=4, next_number=1)
        cls.bank_journal = await Journal.create(
            name=f"Payroll Bank {sfx}", type="Bank", company=cls.company.id, currency=cls.usd.id,
            numbering_sequence=bank_seq.id, default_account=cls.bank_account.id,
        )
        await CompanyConfig.set_value("payroll_payment_journal", cls.bank_journal.id, cls.company.id)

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

    async def test_payroll_lines_carry_no_employee_partner(self):
        """Payroll aggregates on the way to the ledger.

        A partner on these lines would put every person's net pay in the aged payables
        report under their own name, for everyone with accounting access — the GL has a
        far wider audience than payroll does. The per-person detail is the payslip, which
        has its own permissions. Nothing raises if a partner is set, which is why this is
        pinned: it would simply start leaking salaries.
        """
        # The employee has a work contact (every one does now), so a partner is available
        # to set — the point is that posting deliberately does not use it.
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", work_email=f"{uuid.uuid4().hex[:6]}@pay.test",
            company=self.company.id,
        )
        fresh_emp = await get_model("Employee").filter(id=emp[0].id).first()
        self.assertIsNotNone(fresh_emp.work_contact_id)

        Run = get_model("PayslipRun"); Payslip = get_model("Payslip")
        run = await Run.create(name="Feb", date_from=date(2024, 2, 1), date_to=date(2024, 2, 29), company=self.company.id)
        slip = await Payslip.create(
            run=run.id, employee=fresh_emp.id, date_from=date(2024, 2, 1), date_to=date(2024, 2, 29),
            gross=9000, total_deductions=400, net=8600, state="Locked", company=self.company.id,
        )
        await Run.action_post_to_gl([await Run.filter(id=run.id).first()])

        posted = await Payslip.filter(id=slip.id).first()
        rows = await get_model("JournalEntryLine").filter(entry=posted.journal_entry_id).all()
        self.assertTrue(rows)
        for line in rows:
            self.assertIsNone(
                line.contact_id,
                "a payroll journal line named an employee — salary detail belongs in the "
                "payslip, not the general ledger.",
            )


    # ---- payment: the ledger side of "has this person actually been paid" ----

    async def _posted_slip(self, net=12000, gross=12500, deductions=500):
        """A locked payslip whose run has been posted to the GL."""
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id,
        )
        Run = get_model("PayslipRun"); Payslip = get_model("Payslip")
        run = await Run.create(
            name=f"Run {uuid.uuid4().hex[:4]}", date_from=date(2024, 3, 1),
            date_to=date(2024, 3, 31), company=self.company.id,
        )
        slip = await Payslip.create(
            run=run.id, employee=emp.id, date_from=date(2024, 3, 1), date_to=date(2024, 3, 31),
            gross=gross, total_deductions=deductions, net=net, state="Locked",
            company=self.company.id, currency=self.usd.id,
        )
        await Run.action_post_to_gl([await Run.filter(id=run.id).first()])
        return run, await Payslip.filter(id=slip.id).first()

    async def test_paying_a_payslip_books_the_bank_movement(self):
        Payslip = get_model("Payslip")
        _run, slip = await self._posted_slip()
        await Payslip.register_payment([slip], reference="BANK-2024-03")

        fresh = await Payslip.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Paid")
        self.assertIsNotNone(fresh.payment_entry_id)

        entry = await get_model("JournalEntry").filter(id=fresh.payment_entry_id).first()
        self.assertEqual(entry.state, "Posted")
        self.assertEqual(round(entry.total_debit, 2), round(entry.total_credit, 2))
        rows = await get_model("JournalEntryLine").filter(entry=entry.id).all()
        by = {(r.account_id, round(r.debit or 0, 2), round(r.credit or 0, 2)) for r in rows}
        self.assertIn((self.net_payable.id, 12000.0, 0.0), by)   # payable cleared
        self.assertIn((self.bank_account.id, 0.0, 12000.0), by)  # money out of the bank

    async def test_the_payment_line_names_no_employee(self):
        """Same rule as the posting entry: salary detail never reaches the ledger.

        Nothing raises if a contact is set, which is exactly why this is pinned — a
        partner here would put each person's net pay in the aged payables report under
        their own name, for everyone with accounting access.
        """
        Payslip = get_model("Payslip")
        _run, slip = await self._posted_slip()
        await Payslip.register_payment([slip])
        fresh = await Payslip.filter(id=slip.id).first()
        rows = await get_model("JournalEntryLine").filter(entry=fresh.payment_entry_id).all()
        self.assertTrue(rows)
        for line in rows:
            self.assertIsNone(line.contact_id)

    async def test_a_payment_with_no_date_is_booked_on_the_companys_day(self):
        """Mark Paid with no date books the bank movement on the company's day, not the
        server's — `move_clock` moves only the company's clock."""
        Payslip = get_model("Payslip")
        _run, slip = await self._posted_slip()
        with self.move_clock(days=40):
            expected = await company_today(self.company.id)
            await Payslip.register_payment([slip])
        fresh = await Payslip.filter(id=slip.id).first()
        entry = await get_model("JournalEntry").filter(id=fresh.payment_entry_id).first()
        self.assertEqual(entry.date, expected)

    async def test_the_payment_clears_this_payslip_s_own_payable(self):
        """Per-payslip matching is what makes a partly-paid run legible in the books:
        the unmatched credits on the control account ARE the people still owed."""
        Payslip = get_model("Payslip")
        _run, slip = await self._posted_slip()
        await Payslip.register_payment([slip])
        fresh = await Payslip.filter(id=slip.id).first()

        posting_credit = await get_model("JournalEntryLine").filter(
            entry=fresh.journal_entry_id, account=self.net_payable.id,
        ).first()
        recon = await get_model("Reconciliation").filter(credit_line=posting_credit.id).all()
        self.assertEqual(len(recon), 1)
        self.assertEqual(round(recon[0].amount, 2), 12000.0)
        # Residual is the whole point — the control account no longer shows this person.
        cleared = await get_model("JournalEntryLine").filter(id=posting_credit.id).first()
        self.assertTrue(cleared.reconciled)

    async def test_a_part_payment_leaves_the_rest_outstanding_in_the_ledger(self):
        Payslip = get_model("Payslip")
        _run, slip = await self._posted_slip()
        await Payslip.register_payment([slip], amount=5000.0)

        fresh = await Payslip.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Partially Paid")
        posting_credit = await get_model("JournalEntryLine").filter(
            entry=fresh.journal_entry_id, account=self.net_payable.id,
        ).first()
        cleared = await get_model("JournalEntryLine").filter(id=posting_credit.id).first()
        self.assertFalse(cleared.reconciled)
        self.assertEqual(round(abs(cleared.amount_residual), 2), 7000.0)

    async def test_paying_an_unposted_payslip_accrues_it_first(self):
        """Paying must not depend on somebody else having posted the run.

        Post to GL is an invoicing_admin button; Mark Paid is any payroll user's. Refusing
        to pay an unposted payslip therefore told the person paying to do something they
        generally cannot do. The accrual is mechanical — it is the double entry a locked
        payslip already implies — so it is raised here, and the payment matched against it,
        leaving the books coherent either way round.
        """
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id,
        )
        Payslip = get_model("Payslip")
        slip = await Payslip.create(
            employee=emp.id, date_from=date(2024, 4, 1), date_to=date(2024, 4, 30),
            gross=5000, net=5000, state="Locked", company=self.company.id, currency=self.usd.id,
        )
        await Payslip.register_payment([await Payslip.filter(id=slip.id).first()])

        fresh = await Payslip.filter(id=slip.id).first()
        self.assertEqual(fresh.payment_status, "Paid")
        self.assertIsNotNone(fresh.journal_entry_id, "the accrual should have been raised")
        self.assertIsNotNone(fresh.payment_entry_id)

        # Both halves are real and they cancel: the payable is not left showing a residue.
        accrual_credit = await get_model("JournalEntryLine").filter(
            entry=fresh.journal_entry_id, account=self.net_payable.id,
        ).first()
        self.assertTrue((await get_model("JournalEntryLine").filter(id=accrual_credit.id).first()).reconciled)

    async def test_an_unverified_structure_still_blocks_paying(self):
        """Accruing on demand must not smuggle unverified payroll into the books —
        the guard belongs to the accrual, so it fires from whichever door reaches it."""
        from fullfinity.engine.base import FullfinityError
        S = get_model("SalaryStructure")
        st = await S.create(name=f"Unverified {uuid.uuid4().hex[:4]}")  # verified defaults False
        emp = await get_model("Employee").create(
            name=f"E {uuid.uuid4().hex[:4]}", company=self.company.id,
        )
        Contract = get_model("Contract")
        c = await Contract.create(
            employee=emp.id, date_start=date(2023, 1, 1), wage=5000,
            salary_structure=st.id, company=self.company.id,
        )
        Payslip = get_model("Payslip")
        slip = await Payslip.create(
            employee=emp.id, contract=c.id, date_from=date(2024, 4, 1), date_to=date(2024, 4, 30),
            gross=5000, net=5000, state="Locked", company=self.company.id, currency=self.usd.id,
        )
        with self.assertRaises(FullfinityError):
            await Payslip.register_payment([await Payslip.filter(id=slip.id).first()])
        self.assertEqual((await Payslip.filter(id=slip.id).first()).payment_status, "Unpaid")

    # ---- the entries are the payslip's: they change only through it ----

    async def test_payslip_entries_are_refused_from_the_entry_and_cancel_through_the_payslip(self):
        """Cancel Entry on the accrual took the salary expense and payable out of the books
        while the payslip still read posted; cancelling the payment entry un-paid someone
        the payslip says was paid."""
        from fullfinity.engine.base import UserError

        Payslip = get_model("Payslip")
        JE = get_model("JournalEntry")
        _run, slip = await self._posted_slip()
        await Payslip.register_payment([slip])
        slip = await Payslip.filter(id=slip.id).first()
        for entry_id in (slip.journal_entry_id, slip.payment_entry_id):
            entry = await JE.filter(id=entry_id).first()
            self.assertEqual(entry.owner_count, 1)
            with self.assertRaises(UserError):
                await entry.action_cancel()
            self.assertEqual((await JE.filter(id=entry_id).first()).state, "Posted")

        await Payslip.action_cancel([slip])
        self.assertEqual((await JE.filter(id=slip.journal_entry_id).first()).state, "Cancelled")
