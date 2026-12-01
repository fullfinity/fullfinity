# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers, round_float
from fullfinity.engine.context import env_ctx
from datetime import date


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


async def _is_approver(record):
    """True if the current user may approve this report: an HR Manager (governs all)
    or the employee's own line manager (the relationship — not a group)."""
    env = env_ctx.get()
    uid = env.user_id
    if not uid:
        return True  # system / no-user context (cron, migration, tests) is trusted
    if get_current_user_group_identifiers() & {"hr_manager", "core_admin"}:
        return True
    await record.fetch_related("manager")
    if not record.manager:
        return False
    await record.manager.fetch_related("user")
    return bool(record.manager.user and record.manager.user.id == uid)


async def _is_owner(record):
    """True if the current user is the report's own employee (self-withdraw), or a
    trusted system/no-user context."""
    env = env_ctx.get()
    uid = env.user_id
    if not uid:
        return True
    await record.fetch_related("employee")
    if not record.employee:
        return False
    await record.employee.fetch_related("user")
    return bool(record.employee.user and record.employee.user.id == uid)


# Who may move a report through the books: the accounting team (Invoicing Bookkeeper —
# Administrator implies it), who also see every report (security.yaml). The methods run their
# ledger writes elevated, so this check — not the button — is what stops an employee posting
# or paying out their own approved report through the API.
_ACCOUNTING_GROUPS = {"invoicing_bookkeeper", "core_admin"}


def _assert_accounting_role(groups):
    env = env_ctx.get()
    if not (env and env.user_id):
        return  # system / no-user context (cron, migration, tests) is trusted
    if not (get_current_user_group_identifiers() & groups):
        raise AccessError(t(
            "Only your accounting team can post, reimburse or cancel an expense report."
        ))


class ExpenseReport(Model):
    """A submission of one or more expenses. Workflow: Draft → Submitted → Approved
    → Posted → Reimbursed, and Cancelled (which takes the report back off the books).
    Posting builds a balanced JournalEntry and reimbursement a Payment, both through the
    invoicing primitives — no bespoke accounting here.

    Every figure on the report is in the COMPANY's currency: each expense is converted at
    the rate of the day it was spent, and the employee is reimbursed the converted total.
    """

    _verbose_name = "Expense Report"
    # Unique within the COMPANY, matching how it is numbered: each company
    # counts its own, so two may hold the same reference.
    _unique_together = [("company", "report_ref")]
    # Numbered from the documents that exist, not a stored counter — see
    # `_numbering`. Scope is stated rather than assumed.
    _numbering = {
        "report_ref": {
            "when": "create",
            "sequence": "hr_expense_sequence",
            "date": "date",
        },
    }
    _track = True
    _collaborate = True
    _order_by = ["date DESC", "id DESC"]

    # Freeze the report once it leaves Draft — an approver reviews a fixed figure and
    # the amount can't drift after submission/approval/posting. Only `state` (the
    # workflow transitions) stays writable, plus — while the report waits to be posted —
    # its accounting date, which decides WHEN the cost lands, never how much. Once booked,
    # only the ledger links that posting/reimbursing write remain. Computed fields are
    # auto-exempt. Reset to Draft (before posting) and Cancel (after) are the only ways to
    # reopen it. Enforced backend + UI.
    _controlled_edits = [{
        "id": "under_review",
        "exclusions": ["state", "accounting_date"],
        "condition": "Q(state__in=['Submitted', 'Approved'])",
    }, {
        "id": "booked",
        "exclusions": ["state", "journal_entry", "reimburse_entry", "reimburse_payment"],
        "condition": "Q(state__in=['Posted', 'Reimbursed', 'Cancelled'])",
    }]

    name = Char(max_length=255, description="Title")
    # Unique: this is the document's identity. Nothing refused a second row carrying
    # the same number, so a concurrency bug in the generator went unnoticed until two
    # orders turned up as SO-2026-00022. The number is assigned in create(), so the
    # "Draft" placeholder is never what lands in the column.
    report_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    employee = ManyToOne(
        "Employee",
        related_name="expense_reports",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        # Claiming your own expenses is the everyday case: a new report starts as the
        # signed-in user's own (someone filing for a report of theirs just changes it).
        default=lambda self: self._default_employee(),
        searchable=True,
    )
    date = Date(default=lambda self: company_today(), description="Date")
    # WHEN the cost lands in the books. An expense is recognised in the period it was
    # incurred, not on the day somebody filed the claim (nor the day it was approved), so a
    # blank date posts on the latest expense on the report — the day the whole claim had been
    # incurred — and posting stamps the date it used here.
    accounting_date = Date(
        description="Accounting Date",
        hint="The date the expenses post on. Leave blank to post on the date of the latest "
        "expense on the report.",
    )
    state = Selection(
        choices=["Draft", "Submitted", "Approved", "Posted", "Reimbursed", "Cancelled"],
        default="Draft",
        description="Status",
    )
    manager = ManyToOne(
        "Employee",
        related_name="expense_reports_to_approve",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Approver",
    )
    can_approve = Boolean(
        default=False,
        store=False,
        calculate="compute_can_approve",
        description="Can Approve",
    )
    expense_lines = OneToMany("Expense", related_name="report", description="Expenses", clone=True)
    # The company's currency, always: every total below is the expenses converted into it,
    # and it is what the employee is reimbursed in. Derived rather than chosen — a report
    # "in" another currency would only put the wrong symbol on company-currency figures.
    currency = ManyToOne(
        "Currency",
        related_name="expense_reports",
        on_delete="RESTRICT",
        store=True,
        calculate="compute_currency",
        description="Currency",
    )
    untaxed_total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_totals",
        description="Untaxed",
    )
    tax_total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_totals",
        description="Tax",
    )
    total = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_totals",
        description="Total",
    )
    # What the company owes the EMPLOYEE — only what they paid themselves. Expenses charged
    # to a company card or account are settled by that account and never owed to anyone.
    amount_to_reimburse = Monetary(
        default=0.0,
        currency_field="currency",
        store=True,
        calculate="compute_totals",
        description="To Reimburse",
    )
    journal_entry = ManyToOne(
        "JournalEntry",
        related_name="expense_reports",
        on_delete="SET NULL",
        description="Posted Entry",
    )
    reimburse_entry = ManyToOne(
        "JournalEntry",
        related_name="reimbursed_expense_reports",
        on_delete="SET NULL",
        description="Reimbursement Entry",
    )
    reimburse_payment = ManyToOne(
        "Payment",
        related_name="reimbursed_expense_reports",
        on_delete="SET NULL",
        description="Reimbursement",
        clone=False,
    )
    company = ManyToOne(
        "Company",
        related_name="expense_reports",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        # Follows the employee: an HR record belongs to the employee's company, not to
        # whoever happened to create it.
        calculate="compute_company",
        store=True,
        readonly=False,
        description="Company",
        required=True,
    )

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)

    @Model.calculate("company", "company__currency")
    async def compute_currency(self):
        for record in self:
            await record.fetch_related("company", "company__currency")
            record.currency = record.company.currency if record.company else None

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state == "Submitted" and await _is_approver(record)

    @Model.calculate("employee", "employee__manager", "state")
    async def compute_manager(self):
        for record in self:
            # Freeze the approver once the report is decided: on an Approved/Posted/
            # Reimbursed record `manager` is the approver of record (who authorized the
            # reimbursement). The `_controlled_edits` lock above cannot protect it —
            # computed fields are auto-exempt, and the recompute is triggered by the
            # inverse dependency on `employee.manager` and runs elevated. So a later
            # manager reassignment would rewrite the approver on already-posted financial
            # records. While still Submitted it tracks the current line manager (routing).
            if record.state in ("Approved", "Posted", "Reimbursed", "Cancelled") and record.manager_id:
                continue
            if record.employee:
                record.manager = record.employee.manager
            else:
                record.manager = None

    @Model.calculate(
        "expense_lines",
        "expense_lines__amount_company_currency",
        "expense_lines__tax_company_currency",
        "expense_lines__payment_mode",
        "currency",
    )
    async def compute_totals(self):
        for record in self:
            rounding = record.currency.rounding if record.currency and record.currency.rounding else 0.01
            lines = record.expense_lines or []
            record.untaxed_total = round_float(
                sum(l.amount_company_currency for l in lines), rounding=rounding
            )
            record.tax_total = round_float(sum(l.tax_company_currency for l in lines), rounding=rounding)
            record.total = round_float(record.untaxed_total + record.tax_total, rounding=rounding)
            record.amount_to_reimburse = round_float(
                sum(
                    l.amount_company_currency + l.tax_company_currency
                    for l in lines
                    if l.payment_mode != "Company"
                ),
                rounding=rounding,
            )

    async def _default_employee(self):
        """The signed-in user's own employee record, or None when they have none (the
        field stays required and the form asks for one)."""
        env = env_ctx.get()
        if not (env and env.user_id):
            return None
        return await get_model("Employee").filter(user=env.user_id).first()

    # `create` is not overridden: its only job was numbering, which the model
    # now declares in `_numbering` and the engine fills.

    async def delete(cls, records):
        """A report that has reached the books stays: its entry (posted or cancelled) points
        back at it, and the report is that entry's audit trail. Cancel it instead."""
        for record in records:
            if record.journal_entry_id or record.state in ("Posted", "Reimbursed", "Cancelled"):
                raise UserError(t(
                    "An expense report that has been posted can't be deleted. Cancel it to "
                    "take it back off the books instead."
                ))
        return await super().delete(records)

    # ---- account / journal resolution --------------------------------------

    async def _config(self, key):
        CompanyConfig = get_model("CompanyConfig")
        return await CompanyConfig.get_value(key, self.company_id)

    async def _expense_journal(self):
        # Resolve the accrual (Miscellaneous) journal without forcing setup: the configured
        # override → the company's first Miscellaneous journal → any. Only raise if the DB
        # genuinely has no such journal at all.
        journal = await get_model("Journal").resolve_default(
            self.company_id, "Miscellaneous", config_key="hr_expense_journal"
        )
        if not journal:
            raise UserError("No Miscellaneous journal exists to post the expense to. Add one in Accounting.")
        return journal

    async def _bank_journal(self):
        # Reimbursement source: configured override → the company's first Bank/Cash journal.
        journal = await get_model("Journal").resolve_default(
            self.company_id, ["Bank", "Cash"], config_key="hr_reimburse_journal"
        )
        if not journal:
            raise UserError("No Bank or Cash journal exists to reimburse from. Add one in Accounting.")
        return journal

    async def _company_paid_account(self, line, cache):
        """The account a company-paid expense is credited to: the card or bank it was
        charged to — the line's own journal, else the Company-Paid Expenses setting, else
        the company's first Bank/Cash journal.

        The cash side follows the company's payment flow exactly as a Payment's does:
        straight to the journal's account, or to its Outstanding Payments leg when the
        company books money in transit first — so the card or bank statement line later
        reconciles against it like any other outgoing payment."""
        Journal = get_model("Journal")
        journal = None
        if line.payment_journal_id:
            journal = await Journal.filter(id=line.payment_journal_id).first()
        if journal is None:
            journal = await Journal.resolve_default(
                self.company_id, ["Bank", "Cash"], config_key="hr_company_paid_journal"
            )
        if not journal:
            raise UserError(t(
                "No Bank or Cash journal exists for the company-paid expenses. Add one in "
                "Accounting, or choose the account each expense was paid from."
            ))
        if journal.id in cache:
            return cache[journal.id]
        if await get_model("Configuration").use_outstanding_for(self.company_id):
            account = await journal.resolve_outstanding_account("Send")
        else:
            await journal.fetch_related("default_account")
            account = journal.default_account
        if not account:
            raise UserError(t(
                "The journal '{name}' has no default account to credit the company-paid "
                "expenses to.",
                name=journal.name,
            ))
        cache[journal.id] = account
        return account

    async def _payable_account(self):
        # The account playing the employee-payable role for this company (raises a clear
        # posting error, pointing at Setup → Key Accounts, if unresolvable).
        return await get_model("Account").resolve_role(
            "employee_payable", company_id=self.company_id, required=True
        )

    async def _employee_contact_id(self):
        await self.fetch_related("employee")
        if self.employee:
            await self.employee.fetch_related("work_contact")
            if self.employee.work_contact:
                return self.employee.work_contact.id
        return None

    # ---- workflow -----------------------------------------------------------

    @Model.method
    async def action_submit(cls, records):
        for record in records:
            if record.state != "Draft":
                raise UserError("Only a draft report can be submitted.")
            await record.fetch_related("expense_lines")
            if not record.expense_lines:
                raise UserError("Add at least one expense before submitting.")
            # Posting refuses a report that adds up to nothing or less; say so to the person
            # who can fix it, now, rather than to accounting after it has been approved.
            if record.total <= 0:
                raise UserError(t(
                    "This report adds up to nothing. Enter the amount of each expense before "
                    "submitting — a report must total more than zero."
                ))
            await get_model("Expense").refresh_exchange_rates(list(record.expense_lines))
            await cls.update([record], state="Submitted")

    @Model.method
    async def action_approve(cls, records):
        for record in records:
            if record.state != "Submitted":
                raise UserError("Only a submitted report can be approved.")
            if not await _is_approver(record):
                raise AccessError("Only the employee's manager or HR can approve this report.")
            await cls.update([record], state="Approved")

    @Model.method
    async def action_reset_to_draft(cls, records):
        for record in records:
            if record.state not in ("Submitted", "Approved", "Cancelled"):
                raise UserError(t("Only a submitted, approved or cancelled report can be reset."))
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can reset this report.")
            await cls.update([record], state="Draft")

    @Model.method
    async def action_post(cls, records):
        _assert_accounting_role(_ACCOUNTING_GROUPS)
        for report in records:
            if report.state != "Approved":
                raise UserError("Only an approved report can be posted.")
            await report._post_entry()

    async def _post_entry(self):
        """Book the report.

        Each expense's net goes to its category's expense account and its reclaimable tax
        to the tax's accounts — carrying `tax` and `tax_base`, so it reaches the tax return
        — every amount converted at the rate of the day it was spent. The credit side is the
        employee payable for what they paid themselves, and the card or bank account for
        what the company paid directly (never the employee: they are owed nothing for it).
        """
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Tax = get_model("Tax")
        Account = get_model("Account")
        await self.fetch_related("expense_lines", "employee", "company", "company__currency")
        lines = self.expense_lines or []
        if not lines:
            raise UserError("There are no expenses to post.")
        company_currency = self.company.currency
        company_currency_id = company_currency.id if company_currency else None
        rounding = company_currency.rounding if company_currency and company_currency.rounding else 0.01

        journal = await self._expense_journal()
        contact_id = await self._employee_contact_id()
        payable = None
        if self.amount_to_reimburse:
            payable = await self._payable_account()
            if not contact_id:
                raise UserError(t(
                    "The employee needs a work contact before their expenses can be posted — "
                    "the reimbursement is owed to it."
                ))

        dates = [_as_date(line.date) for line in lines if line.date]
        posting_date = _as_date(self.accounting_date) or (max(dates) if dates else _as_date(self.date))

        def _line(account_id, label, amount, currency_id, amount_currency, **extra):
            vals = {
                "account": account_id,
                "label": label,
                "debit": amount if amount > 0 else 0.0,
                "credit": -amount if amount < 0 else 0.0,
                "contact": contact_id,
                "currency": currency_id,
                "amount_currency": amount_currency,
                # Carried on every line: a bulk create derives its column set from the first
                # row, which would drop a key only the tax lines have.
                "tax": None,
                "tax_base": 0.0,
                "tax_side": None,
            }
            vals.update(extra)
            return vals

        je_lines = []
        owed_to_employee = 0.0
        company_credits = {}  # account id → company-paid amount charged to it
        account_cache = {}
        for line in lines:
            await line.fetch_related("category", "tax", "currency")
            rate = line.exchange_rate or 1.0
            currency_id = line.currency_id or company_currency_id
            account_id = line.category.account_id if line.category else None
            if not account_id:
                # Category has no explicit expense account — fall back to the account
                # playing the default-expense role for this company.
                account_id = (await Account.resolve_role(
                    "default_expense", company_id=self.company_id, required=True
                )).id
            label = line.description or self.report_ref
            # Net expense → the category's expense account, at the line's own rate.
            net_company = line.amount_company_currency
            je_lines.append(_line(account_id, label, net_company, currency_id, line.amount))

            # Reclaimable input tax → the tax's distribution account(s). Split in the
            # expense's own currency to the cent (what the line shows), then each part is
            # converted; any rounding drift between the converted parts and the line's
            # converted tax goes onto the largest part, so the entry equals the report.
            tax_company = 0.0
            # A self-assessed tax (a service bought from abroad) charges nothing, so its
            # `tax_amount` is 0 — it still books its recoverable and owed halves.
            if line.tax:
                tax_company = line.tax_company_currency
                split = await Tax.split_tax(
                    [line.tax], line.amount, line.tax_amount,
                    currency=line.currency, company_id=self.company_id,
                )
                parts = []
                for tl in split:
                    if not tl["amount"]:
                        continue
                    if not tl["account"]:
                        raise UserError(t(
                            "The tax '{tax}' has no account to post the reclaimable tax to. "
                            "Set its distribution accounts first.",
                            tax=tl["display"],
                        ))
                    parts.append(_line(
                        tl["account"],
                        f"{tl['display']} — {label}",
                        round_float(tl["amount"] * rate, rounding=rounding),
                        currency_id,
                        tl["amount"],
                        # Tax-return linkage: which tax this is and the base it was levied
                        # on, in company currency — a purchase, so the base is positive.
                        tax=tl["tax_id"],
                        tax_base=round_float(tl["base"] * rate, rounding=rounding),
                        # INPUT tax: the company bought this — except the owed half of a
                        # self-assessed tax, which split_tax marks as Sale. Stated on the line,
                        # because the expense journal (Miscellaneous) cannot say which side
                        # of the return it belongs to, and a tax that applies to both would
                        # otherwise be read as tax collected.
                        tax_side=tl["tax_side"] or "Purchase",
                    ))
                if parts:
                    drift = round_float(
                        tax_company - sum(p["debit"] - p["credit"] for p in parts), rounding=rounding
                    )
                    if drift:
                        largest = max(parts, key=lambda p: abs(p["debit"] - p["credit"]))
                        largest["debit"] = round_float(largest["debit"] + drift, rounding=rounding)
                je_lines.extend(parts)

            gross_company = round_float(net_company + tax_company, rounding=rounding)
            if line.payment_mode == "Company":
                account = await self._company_paid_account(line, account_cache)
                company_credits[account.id] = round_float(
                    company_credits.get(account.id, 0.0) + gross_company, rounding=rounding
                )
            else:
                owed_to_employee = round_float(owed_to_employee + gross_company, rounding=rounding)

        if round_float(owed_to_employee + sum(company_credits.values()), rounding=rounding) <= 0:
            raise UserError("The report total must be positive to post.")

        # Charged to a company card/account → that account. No employee on the line: the
        # employee is owed nothing for it.
        for account_id, amount in company_credits.items():
            je_lines.append(_line(
                account_id, f"Company-paid — {self.report_ref}", -amount,
                company_currency_id, -amount, contact=None,
            ))
        # Owed to the employee → their payable.
        if owed_to_employee:
            je_lines.append(_line(
                payable.id, f"Payable — {self.report_ref}", -owed_to_employee,
                company_currency_id, -owed_to_employee,
            ))
        # Double entry has no negative amounts: a negative expense (a refund on the claim)
        # is the same posting written on the other column.
        for vals in je_lines:
            net = round_float(vals["debit"] - vals["credit"], rounding=rounding)
            vals["debit"] = net if net > 0 else 0.0
            vals["credit"] = -net if net < 0 else 0.0

        # Posting to the GL creates system-maintained JournalEntry/Line records
        # (invoicing_admin/bookkeeper only). The actor here is authorized for this
        # action but isn't an accounting user, so post the ledger as a system op.
        with elevate():
            entry = await JournalEntry.create(
                date=posting_date,
                journal=journal.id,
                state="Draft",
                reference=self.report_ref,
                currency=company_currency_id,
            )
            for vals in je_lines:
                vals["entry"] = entry.id
            await JournalEntryLine.create(je_lines)
            await entry.post()
            await get_model("ExpenseReport").update(
                [self], state="Posted", journal_entry=entry.id, accounting_date=posting_date,
            )
        # A reimbursement paid before the report was cancelled and re-posted is still money
        # the employee has had: settle the new payable against it.
        if self.reimburse_payment_id and owed_to_employee:
            fresh = await get_model("ExpenseReport").filter(id=self.id).first()
            await fresh._match_reimbursement()

    @Model.method
    async def action_reimburse(cls, records):
        """Pay the employee what they are owed — a real Payment out of the bank, matched
        against the payable the posting raised, so the employee's balance is cleared rather
        than left as two unrelated lines on the control account."""
        _assert_accounting_role(_ACCOUNTING_GROUPS)
        Payment = get_model("Payment")
        for report in records:
            if report.state != "Posted":
                raise UserError("Only a posted report can be reimbursed.")
            if not report.amount_to_reimburse:
                raise UserError(t(
                    "Nothing on this report is owed to the employee — every expense was "
                    "paid by the company."
                ))
            if report.reimburse_payment_id:
                raise UserError(t("This report has already been reimbursed."))
            journal = await report._bank_journal()
            contact_id = await report._employee_contact_id()
            # Posting the payment writes the GL; the actor is authorized to reimburse but
            # isn't an accounting user, so the ledger side runs as a system op.
            with elevate():
                payment = (await Payment.create(
                    type="Send",
                    partner_type="Employee",
                    contact=contact_id,
                    journal=journal.id,
                    company=report.company_id,
                    currency=report.currency_id,
                    total_amount=report.amount_to_reimburse,
                    date=await company_today(report.company_id),
                    # Stored data (the payment's own memo), not UI copy.
                    memo=f"Reimbursement — {report.report_ref}",
                ))[0]
                await payment.post()
                await cls.update(
                    [report], reimburse_payment=payment.id, reimburse_entry=payment.entry_id,
                )
            fresh = await cls.filter(id=report.id).first()
            await fresh._match_reimbursement()

    async def _match_reimbursement(self):
        """Reconcile the reimbursement Payment's payable debit against the payable credit
        this report's entry raised, and mark the report Reimbursed once nothing is left
        owing on it. Matching is what clears the employee's balance on the control account;
        two unmatched lines would read as a debt and an advance that cancel only by luck."""
        Reconciliation = get_model("Reconciliation")
        JournalEntryLine = get_model("JournalEntryLine")
        payment = await get_model("Payment").filter(id=self.reimburse_payment_id).first()
        if not payment or payment.state != "Posted" or not self.journal_entry_id or not payment.entry_id:
            return
        payable = await self._payable_account()
        credits = await JournalEntryLine.filter(
            entry=self.journal_entry_id, account=payable.id, credit__gt=0
        ).all()
        debits = await JournalEntryLine.filter(
            entry=payment.entry_id, account=payable.id, debit__gt=0
        ).all()
        if not credits or not debits:
            raise InternalError("The reimbursement and the expense entry have no payable to match.")
        await self.fetch_related("currency")
        rounding = self.currency.rounding if self.currency and self.currency.rounding else 0.01
        # Residuals tracked locally: they are stored calculated fields, so the in-memory
        # copies go stale the moment the first Reconciliation lands.
        residual = {line.id: abs(line.amount_residual) for line in credits + debits}
        # Reconciliation is a cross-domain write the actor may not hold — a trusted side
        # effect of reimbursing; elevate it.
        with elevate():
            for credit in credits:
                for debit in debits:
                    amount = round_float(min(residual[credit.id], residual[debit.id]), rounding=rounding)
                    if amount <= 0:
                        continue
                    await Reconciliation.create(
                        debit_line=debit.id,
                        credit_line=credit.id,
                        amount=amount,
                        currency=self.currency_id,
                        date=payment.date,
                    )
                    residual[credit.id] = round_float(residual[credit.id] - amount, rounding=rounding)
                    residual[debit.id] = round_float(residual[debit.id] - amount, rounding=rounding)
            if all(residual[credit.id] <= rounding / 2 for credit in credits):
                await get_model("ExpenseReport").update([self], state="Reimbursed")

    @Model.method
    async def action_cancel(cls, records):
        """Cancel a posted report, and with it its effect on the books.

        Its journal entry is cancelled, so the expense, the reclaimed tax and the payable
        leave every report. A reimbursement already paid is unmatched, not undone: that money
        really left the bank, so it stays posted as an amount the employee has received —
        and is matched again when the corrected report is posted.
        """
        _assert_accounting_role(_ACCOUNTING_GROUPS)
        Reconciliation = get_model("Reconciliation")
        for report in records:
            if report.state not in ("Posted", "Reimbursed"):
                raise UserError(t("Only a posted or reimbursed report can be cancelled."))
            await report.fetch_related("journal_entry", "journal_entry__lines")
            entry = report.journal_entry
            # Unmatching and cancelling the entry are trusted side effects of cancelling the
            # report — writes the actor can't make by hand — so they are elevated.
            with elevate():
                if entry:
                    line_ids = [line.id for line in (entry.lines or [])]
                    if line_ids:
                        for reconciliation in await Reconciliation.filter(
                            Q(debit_line__in=line_ids) | Q(credit_line__in=line_ids)
                        ).all():
                            await reconciliation.unlink()
                    if entry.state == "Posted":
                        await entry.cancel()
                await cls.update([report], state="Cancelled")

    async def action_view_journal_entry(self):
        """Open the journal entry this report was posted to."""
        await self.fetch_related("journal_entry")
        if not self.journal_entry:
            raise UserError("No journal entry linked to this report.")
        return await get_action(model="JournalEntry", record_id=self.journal_entry.id)

    async def action_view_reimburse_entry(self):
        """Open the reimbursement entry recorded when the employee was paid back."""
        await self.fetch_related("reimburse_entry")
        if not self.reimburse_entry:
            raise UserError("No reimbursement entry linked to this report.")
        return await get_action(model="JournalEntry", record_id=self.reimburse_entry.id)

