# SPDX-License-Identifier: Apache-2.0
import uuid
from datetime import date

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, FullfinityError, AccessError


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
        # `reconcile` is what makes the payable matchable — reimbursement clears it.
        cls.payable_acc = await Account.create(name="Emp Payable", code=f"21-{sfx}", type="Payable", reconcile=True)
        cls.bank_acc = await Account.create(name="Bank", code=f"10-{sfx}", type="Bank and Cash")
        cls.vat_acc = await Account.create(name="Input VAT", code=f"13-{sfx}", type="Current Assets")

        seq_m = await Sequence.create(identifier=f"exp_misc_{sfx}", prefix="MISC-", size=4, next_number=1)
        seq_b = await Sequence.create(identifier=f"exp_bank_{sfx}", prefix="BNK-", size=4, next_number=1)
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
        await get_model("AccountRoleMapping").set_account(
            "employee_payable", cls.payable_acc.id, cls.company.id
        )

        cls.category = await get_model("ExpenseCategory").create(name=f"Travel {sfx}", account=cls.expense_acc.id)
        # A work contact is who the reimbursement is paid to.
        cls.employee = await get_model("Employee").create(
            name=f"Emp {sfx}", work_email=f"emp-{sfx}@exp.test", company=cls.company.id
        )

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


class TestExpenseFreeze(ExpenseBase):
    """Once a report leaves Draft it (and its lines) is frozen via _controlled_edits —
    the approved figure can't drift. Only Reset to Draft reopens it.

    The freeze is bypassed under `elevate()`, and every test method runs inside the
    harness's ambient `elevate()`; `_frozen` turns it off around the write so the check
    actually fires (as it does for a real, non-elevated API call), and asserts on the
    controlled-edits message so a stray ACL/lookup error can't pass for the wrong reason.
    """

    async def _submitted(self):
        report = await self._report([{"description": "Taxi", "category": self.category.id, "amount": 100.0}])
        return await self._advance(report, "action_submit")

    async def _frozen(self, make_coro):
        # Run the write as a real (non-elevated) hr_manager scoped to the test company,
        # exactly as the API would — so _controlled_edits actually fires. Assert on its
        # message so an unrelated ACL/lookup error can't pass for the wrong reason.
        async with self.act_as_role("hr_manager"):
            type(self).env.active_company_ids = [self.company.id]
            raised = None
            try:
                await make_coro()
            except FullfinityError as e:
                raised = e
        self.assertIsNotNone(raised, "expected the frozen record to reject the edit")
        self.assertIn("cannot be modified", str(raised))

    async def test_report_frozen_after_submit(self):
        Report = get_model("ExpenseReport")
        report = await self._submitted()
        self.assertEqual(report.state, "Submitted")
        await self._frozen(lambda: Report.update([report], name="Tampered"))
        await self._frozen(lambda: Report.update([report], date=date(2024, 2, 2)))

    async def test_report_frozen_after_approve(self):
        Report = get_model("ExpenseReport")
        report = await self._advance(await self._submitted(), "action_approve")
        self.assertEqual(report.state, "Approved")
        await self._frozen(lambda: Report.update([report], name="Tampered"))

    async def test_line_frozen_after_submit(self):
        Expense = get_model("Expense")
        report = await self._submitted()
        line = await Expense.filter(report=report.id).first()
        await self._frozen(lambda: Expense.update([line], amount=999.0))

    async def test_state_transition_still_allowed_while_frozen(self):
        # `state` is excluded, so the workflow buttons keep working on a frozen record.
        report = await self._advance(await self._submitted(), "action_approve", "action_post")
        self.assertEqual(report.state, "Posted")

    async def test_reset_to_draft_reopens(self):
        Report = get_model("ExpenseReport")
        report = await self._advance(await self._submitted(), "action_reset_to_draft")
        self.assertEqual(report.state, "Draft")
        await Report.update([report], name="Fixed")
        report = await Report.filter(id=report.id).first()
        self.assertEqual(report.name, "Fixed")


class TestApproverFreeze(ExpenseBase):
    """`manager` (Approver) tracks the employee's current line manager while the report
    is still open, but is frozen as the approver-of-record once Approved/Posted/
    Reimbursed — a later manager reassignment must not rewrite who authorized a posted
    reimbursement (the cross-model employee.manager dependency cascade would otherwise
    re-store it, elevated, past _controlled_edits)."""

    async def _emp(self, name, **vals):
        return await get_model("Employee").create(
            name=f"{name} {uuid.uuid4().hex[:4]}", company=self.company.id, **vals
        )

    async def _report_for(self, emp):
        Report = get_model("ExpenseReport")
        report = await Report.create(
            name="Trip", employee=emp.id, company=self.company.id, date=date(2024, 1, 10)
        )
        await get_model("Expense").create(
            report=report.id, company=self.company.id,
            description="Taxi", category=self.category.id, amount=50.0,
        )
        return await Report.filter(id=report.id).first()

    async def test_posted_report_keeps_original_approver(self):
        boss1 = await self._emp("Boss One")
        boss2 = await self._emp("Boss Two")
        emp = await self._emp("Traveler", manager=boss1.id)
        report = await self._report_for(emp)
        self.assertEqual(report.manager_id, boss1.id)
        report = await self._advance(report, "action_submit", "action_approve", "action_post")
        self.assertEqual(report.state, "Posted")

        await emp.update(manager=boss2.id)  # re-org after posting
        self.assertEqual(
            (await get_model("ExpenseReport").filter(id=report.id).first()).manager_id, boss1.id
        )

    async def test_open_report_tracks_current_manager(self):
        boss1 = await self._emp("Boss One")
        boss2 = await self._emp("Boss Two")
        emp = await self._emp("Traveler", manager=boss1.id)
        report = await self._report_for(emp)  # Draft
        self.assertEqual(report.manager_id, boss1.id)

        await emp.update(manager=boss2.id)  # still open → re-points
        self.assertEqual(
            (await get_model("ExpenseReport").filter(id=report.id).first()).manager_id, boss2.id
        )


class TestExpenseJournalResolution(ExpenseBase):
    """A fresh signup never opens Settings, so the Expense Journal is unset. Posting must
    resolve the company's Miscellaneous journal instead of raising — regression guard for
    the "empty Expense Journal → can't post" landmine (see Journal.resolve_default)."""

    async def test_posts_with_no_journal_configured(self):
        CompanyConfig = get_model("CompanyConfig")
        # Simulate a fresh signup: the journal setting was never chosen.
        await CompanyConfig.set_value("hr_expense_journal", None, self.company.id)
        report = await self._report([{"description": "Taxi", "category": self.category.id, "amount": 100.0}])
        report = await self._advance(report, "action_submit", "action_approve", "action_post")
        # Resolved a Miscellaneous journal belonging to the company live — did not raise.
        self.assertEqual(report.state, "Posted")
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        journal = await get_model("Journal").filter(id=je.journal_id).first()
        self.assertEqual(journal.type, "Miscellaneous")
        self.assertEqual(journal.company_id, self.company.id)

    async def test_resolve_default_priority(self):
        Journal = get_model("Journal")
        CompanyConfig = get_model("CompanyConfig")
        # Configured override wins.
        await CompanyConfig.set_value("hr_expense_journal", self.misc_journal.id, self.company.id)
        j = await Journal.resolve_default(self.company.id, "Miscellaneous", config_key="hr_expense_journal")
        self.assertEqual(j.id, self.misc_journal.id)
        # No config key → a Miscellaneous journal in the company (Company.create provisions one).
        j2 = await Journal.resolve_default(self.company.id, "Miscellaneous")
        self.assertEqual(j2.type, "Miscellaneous")
        self.assertEqual(j2.company_id, self.company.id)
        # Type may be a list (reimbursement resolves Bank or Cash).
        j3 = await Journal.resolve_default(self.company.id, ["Bank", "Cash"])
        self.assertIn(j3.type, ("Bank", "Cash"))
        self.assertEqual(j3.company_id, self.company.id)


class TestFindAReportByPerson(ExpenseBase):
    """Searching for a person must find their reports.

    A report's own name is its title ("October travel"), so the default name search — which
    reads only the display name — never matched an employee. The Employee browse facet used
    to cover that, but the facet enumerates one checkbox per person on the payroll and the
    endpoint applies no cap, so it does not survive real headcount. The facet is gone and
    `name_search` was widened instead; if that widening regresses, searching a person's name
    silently returns nothing, so pin it.
    """

    async def test_search_matches_the_employee_name(self):
        Report = get_model("ExpenseReport")
        who = await get_model("Employee").create(
            name=f"Zenobia Quist {uuid.uuid4().hex[:4]}", company=self.company.id)
        mine = await Report.create(name="Trip", employee=who.id, company=self.company.id,
                                   date=date(2024, 2, 1))
        await Report.create(name="Trip", employee=self.employee.id, company=self.company.id,
                            date=date(2024, 2, 1))
        found = await Report.name_search(term="Zenobia")
        ids = {r["id"] if isinstance(r, dict) else r.id for r in found}
        self.assertIn(mine.id, ids, "searching an employee's name must find their report")

    async def test_search_still_matches_the_report_title(self):
        Report = get_model("ExpenseReport")
        r = await Report.create(name=f"Reykjavik summit {uuid.uuid4().hex[:4]}",
                                employee=self.employee.id, company=self.company.id,
                                date=date(2024, 2, 2))
        found = await Report.name_search(term="Reykjavik")
        ids = {x["id"] if isinstance(x, dict) else x.id for x in found}
        self.assertIn(r.id, ids, "widening must not lose the original title search")


class TestExpenseAccountingCorrectness(ExpenseBase):
    """The books an expense report produces: who is owed, in which currency, on which date,
    with which tax linkage — and how a posted report is undone."""

    async def _posted(self, lines, **report_vals):
        report = await self._report(lines)
        if report_vals:
            await get_model("ExpenseReport").update([report], **report_vals)
        return await self._advance(report, "action_submit", "action_approve", "action_post")

    async def _rows(self, entry_id):
        return await get_model("JournalEntryLine").filter(entry=entry_id).all()

    # ---- company-paid expenses are never owed to the employee ----------------

    async def test_company_paid_expense_credits_the_card_not_the_employee(self):
        Account = get_model("Account")
        sfx = uuid.uuid4().hex[:5]
        card_acc = await Account.create(name="Company Card", code=f"25-{sfx}", type="Credit Card")
        seq = await get_model("Sequence").create(identifier=f"card_{sfx}", prefix="CRD-", size=4, next_number=1)
        card = await get_model("Journal").create(
            name=f"Card {sfx}", type="Bank", company=self.company.id,
            currency=self.usd.id, default_account=card_acc.id, numbering_sequence=seq.id,
        )
        report = await self._posted([
            {"description": "Flight", "category": self.category.id, "amount": 300.0,
             "payment_mode": "Company", "payment_journal": card.id},
            {"description": "Taxi", "category": self.category.id, "amount": 40.0},
        ])
        self.assertEqual(report.total, 340.0)
        self.assertEqual(report.amount_to_reimburse, 40.0)
        lines = await self._je_lines(report.journal_entry_id)
        self.assertIn((card_acc.id, 0.0, 300.0), lines)          # the card carries the charge
        self.assertIn((self.payable_acc.id, 0.0, 40.0), lines)   # only the taxi is owed
        rows = await self._rows(report.journal_entry_id)
        card_row = next(r for r in rows if r.account_id == card_acc.id)
        self.assertIsNone(card_row.contact_id, "a company-paid charge is owed to no employee")

    async def test_fully_company_paid_report_has_nothing_to_reimburse(self):
        await get_model("CompanyConfig").set_value("hr_company_paid_journal", self.bank_journal.id, self.company.id)
        report = await self._posted([
            {"description": "Hotel", "category": self.category.id, "amount": 200.0, "payment_mode": "Company"},
        ])
        self.assertEqual(report.amount_to_reimburse, 0.0)
        lines = await self._je_lines(report.journal_entry_id)
        # No journal named on the line → the Company-Paid Expenses journal's account.
        self.assertIn((self.bank_acc.id, 0.0, 200.0), lines)
        self.assertFalse(any(acc == self.payable_acc.id for acc, _d, _c in lines))
        with self.assertRaises(FullfinityError):
            await get_model("ExpenseReport").action_reimburse([report])

    # ---- foreign currency converts at the expense date's rate ----------------

    async def _eur(self):
        return await get_model("Currency").filter(name="EUR").include_archived().first()

    async def test_foreign_expense_converts_at_its_own_date(self):
        eur = await self._eur()
        CurrencyRate = get_model("CurrencyRate")
        await CurrencyRate.create(currency=eur.id, company=self.company.id, date=date(2024, 1, 1), rate=1.10)
        await CurrencyRate.create(currency=eur.id, company=self.company.id, date=date(2024, 1, 20), rate=1.30)
        report = await self._posted([
            {"description": "Paris hotel", "category": self.category.id, "amount": 100.0,
             "tax": self.vat5.id, "currency": eur.id, "date": date(2024, 1, 5)},
        ])
        line = await get_model("Expense").filter(report=report.id).first()
        self.assertAlmostEqual(line.exchange_rate, 1.10)       # the rate ON the expense date
        self.assertEqual(report.untaxed_total, 110.0)
        self.assertEqual(report.tax_total, 5.5)
        self.assertEqual(report.total, 115.5)
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        self.assertEqual(round(je.total_debit, 2), round(je.total_credit, 2))
        lines = await self._je_lines(report.journal_entry_id)
        self.assertIn((self.expense_acc.id, 110.0, 0.0), lines)
        self.assertIn((self.vat_acc.id, 5.5, 0.0), lines)
        self.assertIn((self.payable_acc.id, 0.0, 115.5), lines)
        net_row = next(r for r in await self._rows(je.id) if r.account_id == self.expense_acc.id)
        self.assertEqual(net_row.currency_id, eur.id)
        self.assertEqual(round(net_row.amount_currency, 2), 100.0)

    async def test_foreign_expense_without_a_rate_refuses(self):
        eur = await self._eur()
        report = await self._report([])
        with self.assertRaises(FullfinityError):
            await get_model("Expense").create(
                report=report.id, company=self.company.id, description="No rate",
                category=self.category.id, amount=10.0, currency=eur.id, date=date(2001, 1, 1),
            )

    # ---- expense VAT reaches the tax return ----------------------------------

    async def test_tax_line_carries_tax_and_base(self):
        report = await self._posted([
            {"description": "Hotel", "category": self.category.id, "amount": 200.0, "tax": self.vat5.id},
        ])
        tax_rows = [r for r in await self._rows(report.journal_entry_id) if r.tax_id]
        self.assertEqual(len(tax_rows), 1)
        self.assertEqual(tax_rows[0].tax_id, self.vat5.id)
        self.assertEqual(round(tax_rows[0].tax_base, 2), 200.0)
        self.assertEqual(round(tax_rows[0].debit, 2), 10.0)

    async def test_a_both_way_tax_on_the_misc_journal_is_input_tax_on_the_return(self):
        """An expense's tax is always reclaimable input tax. Posted on the Miscellaneous
        journal with a tax that applies to both sales and purchases, nothing on the journal
        or the tax says which side it is — so the posting states it, and the return reads it."""
        both = await get_model("Tax").create(
            name=f"VAT Both {uuid.uuid4().hex[:4]}", rate=10.0, computation_method="Exclusive",
            applies_on="Both",
        )
        await get_model("TaxDistribution").create(
            tax=both.id, account=self.vat_acc.id, refund_account=self.vat_acc.id, percentage=100.0,
        )
        report = await self._posted([
            {"description": "Supplies", "category": self.category.id, "amount": 300.0,
             "tax": both.id, "date": date(2024, 5, 10)},
        ])
        tax_row = next(r for r in await self._rows(report.journal_entry_id) if r.tax_id == both.id)
        self.assertEqual(tax_row.tax_side, "Purchase")
        wizard = await get_model("TaxReturnWizard").new({
            "date_from": date(2024, 5, 1), "date_to": date(2024, 5, 31), "company": self.company.id,
        })
        data = await wizard._get_report_data()
        mine = [line for line in data["input_lines"] if line["tax_name"] == both.name]
        self.assertEqual(len(mine), 1, "the expense's tax must land in input tax")
        self.assertAlmostEqual(mine[0]["tax_amount"], 30.0, places=2)
        self.assertAlmostEqual(mine[0]["base"], 300.0, places=2)
        self.assertFalse([line for line in data["output_lines"] if line["tax_name"] == both.name])
        self.assertFalse([line for line in data["other_lines"] if line["tax_name"] == both.name])

    # ---- the reimbursement settles the employee payable -----------------------

    async def test_reimbursement_is_a_payment_matched_to_the_payable(self):
        report = await self._posted([{"description": "Taxi", "category": self.category.id, "amount": 80.0}])
        report = await self._advance(report, "action_reimburse")
        self.assertEqual(report.state, "Reimbursed")
        payment = await get_model("Payment").filter(id=report.reimburse_payment_id).first()
        self.assertEqual(payment.state, "Posted")
        self.assertEqual(payment.partner_type, "Employee")
        self.assertEqual(payment.entry_id, report.reimburse_entry_id)
        payable_credit = await get_model("JournalEntryLine").filter(
            entry=report.journal_entry_id, account=self.payable_acc.id
        ).first()
        self.assertTrue(payable_credit.reconciled, "the employee's payable must be cleared, not left open")
        pay_debit = await get_model("JournalEntryLine").filter(
            entry=payment.entry_id, account=self.payable_acc.id
        ).first()
        self.assertTrue(pay_debit.reconciled)

    # ---- posted reports are cancelled, never deleted -------------------------

    async def test_posted_report_cannot_be_deleted(self):
        report = await self._posted([{"description": "Taxi", "category": self.category.id, "amount": 20.0}])
        with self.assertRaises(FullfinityError):
            await get_model("ExpenseReport").delete([report])
        self.assertIsNotNone(await get_model("ExpenseReport").filter(id=report.id).first())

    async def test_cancel_reverses_the_entry_and_repost_rematches_the_payment(self):
        Report = get_model("ExpenseReport")
        report = await self._posted([{"description": "Taxi", "category": self.category.id, "amount": 60.0}])
        report = await self._advance(report, "action_reimburse")
        first_entry = report.journal_entry_id
        report = await self._advance(report, "action_cancel")
        self.assertEqual(report.state, "Cancelled")
        self.assertEqual((await get_model("JournalEntry").filter(id=first_entry).first()).state, "Cancelled")
        # The money really left the bank: the payment stays posted, now unmatched.
        payment = await get_model("Payment").filter(id=report.reimburse_payment_id).first()
        self.assertEqual(payment.state, "Posted")
        pay_debit = await get_model("JournalEntryLine").filter(
            entry=payment.entry_id, account=self.payable_acc.id
        ).first()
        self.assertFalse(pay_debit.reconciled)
        # Correct and re-post: the new payable is settled by the payment already made.
        report = await self._advance(
            report, "action_reset_to_draft", "action_submit", "action_approve", "action_post"
        )
        self.assertNotEqual(report.journal_entry_id, first_entry)
        self.assertEqual(report.state, "Reimbursed")
        pay_debit = await get_model("JournalEntryLine").filter(id=pay_debit.id).first()
        self.assertTrue(pay_debit.reconciled)
        with self.assertRaises(FullfinityError):
            await Report.delete([report])

    # ---- the entry is dated when the cost was incurred -----------------------

    async def test_posts_on_the_latest_expense_date_not_today(self):
        report = await self._posted([
            {"description": "Taxi", "category": self.category.id, "amount": 20.0, "date": date(2024, 1, 3)},
            {"description": "Lunch", "category": self.category.id, "amount": 15.0, "date": date(2024, 1, 8)},
        ])
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        self.assertEqual(je.date, date(2024, 1, 8))
        self.assertEqual(report.accounting_date, date(2024, 1, 8))

    async def test_an_accounting_date_set_by_the_accountant_wins(self):
        report = await self._posted(
            [{"description": "Taxi", "category": self.category.id, "amount": 20.0, "date": date(2024, 1, 3)}],
            accounting_date=date(2024, 2, 1),
        )
        je = await get_model("JournalEntry").filter(id=report.journal_entry_id).first()
        self.assertEqual(je.date, date(2024, 2, 1))


class TestClaimingYourOwnExpenses(ExpenseBase):
    async def test_new_report_defaults_to_the_users_own_employee(self):
        user = await get_model("User").create(
            name="Claimant", email=f"claim-{uuid.uuid4().hex[:6]}@exp.test",
            default_company=self.company.id)
        me = await get_model("Employee").create(name="Claimant", user=user.id, company=self.company.id)
        self.act_as(user)
        report = await get_model("ExpenseReport").create(name="Taxi", company=self.company.id)
        await report.fetch_related("employee")
        self.assertEqual(report.employee.id, me.id)

    async def test_a_report_that_adds_up_to_nothing_cannot_be_submitted(self):
        report = await self._report([{"description": "Forgot the amount", "category": self.category.id}])
        with self.assertRaises(FullfinityError):
            await self._advance(report, "action_submit")
        self.assertEqual(
            (await get_model("ExpenseReport").filter(id=report.id).first()).state, "Draft")


class TestWithdrawingAReport(ExpenseBase):
    async def test_reset_to_draft_is_offered_to_the_owner_and_their_manager(self):
        """The method lets the employee and their line manager reset a report; the button
        must not be hidden from them behind an HR-only group."""
        view = await get_model("UiView").filter(identifier="expense_report_form_view").get()
        buttons = [n for n in view.arch if n.get("anchor") == "action_reset_to_draft"]
        self.assertEqual(len(buttons), 1)
        self.assertFalse((buttons[0].get("properties") or {}).get("groups"))

    async def test_owner_can_withdraw_a_submitted_report(self):
        user = await get_model("User").create(
            name="Owner", email=f"own-{uuid.uuid4().hex[:6]}@exp.test", default_company=self.company.id)
        await get_model("Employee").update([self.employee], user=user.id)
        report = await self._report([{"description": "Taxi", "category": self.category.id, "amount": 20.0}])
        report = await self._advance(report, "action_submit")
        self.act_as(user)
        report = await self._advance(report, "action_reset_to_draft")
        self.assertEqual(report.state, "Draft")


class TestOnlyAccountingBooksAReport(ExpenseBase):
    """Posting, reimbursing and cancelling run their ledger writes elevated, so the role check
    lives in the methods — an employee cannot book or pay out an approved report via the API."""

    async def _approved(self):
        report = await self._report([{"description": "Hotel", "category": self.category.id, "amount": 80.0}])
        return await self._advance(report, "action_submit", "action_approve")

    async def test_an_employee_cannot_post_or_reimburse(self):
        Report = get_model("ExpenseReport")
        report = await self._approved()
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await Report.action_post([report])
        posted = await self._advance(report, "action_post")
        async with self.act_as_role("hr_user"):
            with self.assertRaises(AccessError):
                await Report.action_reimburse([posted])
            with self.assertRaises(AccessError):
                await Report.action_cancel([posted])

    async def test_a_bookkeeper_sees_and_posts_anyones_report(self):
        Report = get_model("ExpenseReport")
        report = await self._approved()
        # An accountant of the report's company (the role user is otherwise in the first one).
        accountant = await self.role_user("hr_user", "invoicing_bookkeeper")
        await accountant.update(
            allowed_companies=[["link", [self.company.id]]], default_company=self.company.id)
        async with self.act_as_role("hr_user", "invoicing_bookkeeper"):
            mine = await Report.filter(id=report.id).first()
            self.assertIsNotNone(mine)
            await Report.action_post([mine])
        self.assertEqual((await Report.filter(id=report.id).first()).state, "Posted")
