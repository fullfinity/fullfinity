from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers
from fullfinity.engine.context import env_ctx
from datetime import date


async def _is_approver(record):
    """True if the current user may approve this report: an HR Manager (governs all)
    or the employee's own line manager (the relationship — not a group)."""
    env = env_ctx.get()
    uid = getattr(env, "user_id", None)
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
    uid = getattr(env, "user_id", None)
    if not uid:
        return True
    await record.fetch_related("employee")
    if not record.employee:
        return False
    await record.employee.fetch_related("user")
    return bool(record.employee.user and record.employee.user.id == uid)


class ExpenseReport(Model):
    """A submission of one or more expenses. Workflow: Draft → Submitted → Approved
    → Posted → Reimbursed. Posting and reimbursement build balanced JournalEntries
    via the invoicing primitive — no bespoke accounting here."""

    _verbose_name = "Expense Report"
    _track = True
    _order_by = ["date DESC", "id DESC"]

    name = Char(max_length=255, description="Title")
    report_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    employee = ManyToOne(
        "Employee",
        related_name="expense_reports",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    date = Date(default=lambda self: date.today(), description="Date")
    state = Selection(
        choices=["Draft", "Submitted", "Approved", "Posted", "Reimbursed"],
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
    expense_lines = OneToMany("Expense", related_name="report", description="Expenses")
    currency = ManyToOne("Currency", related_name="expense_reports", on_delete="RESTRICT", description="Currency")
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
    company = ManyToOne(
        "Company",
        related_name="expense_reports",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state == "Submitted" and await _is_approver(record)

    @Model.calculate("employee", "employee__manager")
    async def compute_manager(self):
        for record in self:
            await record.fetch_related("employee")
            if record.employee:
                await record.employee.fetch_related("manager")
                record.manager = record.employee.manager
            else:
                record.manager = None

    @Model.calculate("expense_lines", "expense_lines__amount", "expense_lines__tax_amount")
    async def compute_totals(self):
        for record in self:
            await record.fetch_related("expense_lines")
            lines = record.expense_lines or []
            record.untaxed_total = round(sum(l.amount or 0.0 for l in lines), 2)
            record.tax_total = round(sum(l.tax_amount or 0.0 for l in lines), 2)
            record.total = round(record.untaxed_total + record.tax_total, 2)

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("report_ref"):
                d = record.get("date") or date.today()
                record["report_ref"] = await Sequence.get_next("hr_expense_sequence", d)
        return await super().create(records)

    # ---- account / journal resolution --------------------------------------

    async def _config(self, key):
        CompanyConfig = get_model("CompanyConfig")
        return await CompanyConfig.get_value(key, self.company_id)

    async def _expense_journal(self):
        jid = await self._config("hr_expense_journal")
        if not jid:
            raise UserError("Configure the Expense Journal in Settings → Expenses.")
        return await get_model("Journal").filter(id=jid).first()

    async def _bank_journal(self):
        jid = await self._config("hr_reimburse_journal")
        if not jid:
            raise UserError("Configure the Reimbursement Journal in Settings → Expenses.")
        return await get_model("Journal").filter(id=jid).first()

    async def _payable_account(self):
        aid = await self._config("employee_payable_account")
        if not aid:
            raise UserError("Configure the Employee Payable Account in Settings → Expenses.")
        return await get_model("Account").filter(id=aid).first()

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
            if record.state not in ("Submitted", "Approved"):
                raise UserError("Only a submitted or approved report can be reset.")
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can reset this report.")
            await cls.update([record], state="Draft")

    @Model.method
    async def action_post(cls, records):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        Tax = get_model("Tax")
        for report in records:
            if report.state != "Approved":
                raise UserError("Only an approved report can be posted.")
            await report.fetch_related("expense_lines", "employee")
            lines = report.expense_lines or []
            if not lines:
                raise UserError("There are no expenses to post.")

            journal = await report._expense_journal()
            payable = await report._payable_account()
            contact_id = await report._employee_contact_id()

            entry = await JournalEntry.create(
                number="Draft",
                date=report.date,
                journal=journal.id,
                state="Draft",
                reference=report.report_ref,
            )

            je_lines = []
            gross_total = 0.0
            for line in lines:
                await line.fetch_related("category", "tax")
                account_id = line.category.account_id if line.category else None
                if not account_id:
                    raise UserError(f"Expense category for '{line.description}' has no account.")
                net = round(line.amount or 0.0, 2)
                # Net expense → the category's expense account.
                je_lines.append({
                    "entry": entry.id,
                    "account": account_id,
                    "label": line.description or report.report_ref,
                    "debit": net,
                    "credit": 0.0,
                    "contact": contact_id,
                })
                gross_total += net
                # Recoverable input tax → the tax's distribution account(s).
                if line.tax:
                    result = await Tax.compute_tax(
                        [line.tax], line.amount or 0.0, company_id=report.company_id
                    )
                    for tl in result["lines"]:
                        amt = round(tl["amount"], 2)
                        if tl["account"] and amt:
                            je_lines.append({
                                "entry": entry.id,
                                "account": tl["account"],
                                "label": f"{tl['label']} — {line.description or report.report_ref}",
                                "debit": amt,
                                "credit": 0.0,
                                "contact": contact_id,
                            })
                            gross_total += amt

            gross_total = round(gross_total, 2)
            if gross_total <= 0:
                raise UserError("The report total must be positive to post.")

            # Amount owed to the employee → payable.
            je_lines.append({
                "entry": entry.id,
                "account": payable.id,
                "label": f"Payable — {report.report_ref}",
                "debit": 0.0,
                "credit": gross_total,
                "contact": contact_id,
            })
            await JournalEntryLine.create(je_lines)
            await entry.post()
            await cls.update([report], state="Posted", journal_entry=entry.id)

    @Model.method
    async def action_reimburse(cls, records):
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        for report in records:
            if report.state != "Posted":
                raise UserError("Only a posted report can be reimbursed.")
            total = round(report.total or 0.0, 2)
            journal = await report._bank_journal()
            await journal.fetch_related("default_account")
            bank_account = journal.default_account
            if not bank_account:
                raise UserError("The Bank/Cash journal has no default account.")
            payable = await report._payable_account()
            contact_id = await report._employee_contact_id()

            entry = await JournalEntry.create(
                number="Draft",
                date=date.today(),
                journal=journal.id,
                state="Draft",
                reference=f"Reimbursement — {report.report_ref}",
            )
            await JournalEntryLine.create([
                {
                    "entry": entry.id,
                    "account": payable.id,
                    "label": f"Reimbursement — {report.report_ref}",
                    "debit": total,
                    "credit": 0.0,
                    "contact": contact_id,
                },
                {
                    "entry": entry.id,
                    "account": bank_account.id,
                    "label": f"Reimbursement — {report.report_ref}",
                    "debit": 0.0,
                    "credit": total,
                    "contact": contact_id,
                },
            ])
            await entry.post()
            await cls.update([report], state="Reimbursed", reimburse_entry=entry.id)
