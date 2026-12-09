# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.jinja_filters import ambient_number_locale
from fullfinity.engine.template_compiler import format_monetary
from fullfinity.engine.utils import get_current_user_group_identifiers, round_money


# Who pays an advance out, records money coming back and writes one off: the HR manager
# (Administrator implies it). The methods run their ledger writes elevated, so this check —
# not the button — is what stops an employee disbursing their own approved loan through the
# API.
_TREASURY_GROUPS = {"hr_manager", "core_admin"}

# The states in which the advance is a debt being recovered. Settled and Written Off are
# where it can end; a payslip cancelled after the last deduction reopens a Settled one.
_LIVE = ("Open", "Settled")


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _assert_treasury_role():
    env = env_ctx.get()
    if not (env and env.user_id):
        return  # system / no-user context (cron, migration, tests) is trusted
    if not (get_current_user_group_identifiers() & _TREASURY_GROUPS):
        raise AccessError(t(
            "Only an HR manager can pay out an advance, record a repayment or write one off."
        ))


async def _is_approver(record):
    """True if the current user may approve this advance: an HR manager, or the employee's
    own line manager (the relationship — not a group). Never the employee themselves."""
    env = env_ctx.get()
    uid = env.user_id
    if not uid:
        return True  # system / no-user context is trusted
    if get_current_user_group_identifiers() & _TREASURY_GROUPS:
        return True
    await record.fetch_related("manager", "manager__user")
    return bool(record.manager and record.manager.user and record.manager.user.id == uid)


async def _is_owner(record):
    """True if the current user is the advance's own employee (withdrawing their request)."""
    env = env_ctx.get()
    uid = env.user_id
    if not uid:
        return True
    await record.fetch_related("employee", "employee__user")
    return bool(record.employee and record.employee.user and record.employee.user.id == uid)


class EmployeeAdvance(Model):
    """Money the company gives an employee and is owed back.

    Three kinds: a Loan and a Salary Advance (recovered from pay, when Payroll is installed)
    and a Cash Advance (handed over for a trip or a purchase and settled by the expense claim
    that follows, when Expenses is installed). Interest-free, deliberately.

    What is still owed is ONE answer: the sum of the advance's movements — paid out (+), and
    recovered by payroll, settled by an expense claim, repaid or written off (−). It is never
    stored, so nothing can drift from it. The general ledger is a consequence of the same
    events, where accounting exists; free payroll reduces the advance without posting.
    """

    _verbose_name = "Employee Advance"
    _unique_together = [("company", "reference")]
    _numbering = {
        "reference": {
            "when": "create",
            "sequence": "hr_advance_sequence",
            "date": "date",
        },
    }
    _name_field = "reference"
    _track = True
    _collaborate = True
    _follow_fields = ["employee.work_contact"]
    _order_by = ["date DESC", "id DESC"]

    # An approver approves a figure, and an open advance is a debt: neither changes under
    # them. Only the workflow (`state`) and the links the actions write stay writable.
    # Calculated fields are exempt. Reset to Draft (before anything is paid out) is the only
    # way to reopen one.
    _controlled_edits = [{
        "id": "approved",
        "exclusions": ["state"],
        "condition": "Q(state='Approved')",
        # Its ledger is not frozen with it: paying out writes the first movement.
        "rows": False,
    }, {
        "id": "running",
        "exclusions": ["state", "disbursement_payment"],
        "condition": "Q(state__in=['Open', 'Settled', 'Written Off', 'Cancelled'])",
        # A live debt: payslips, expense claims and repayments keep adding movements, and a
        # cancelled payslip takes its own back out.
        "rows": False,
    }]

    reference = Char(max_length=64, readonly=True, index=True, description="Reference", searchable=True)
    kind = Selection(
        choices=["Loan", "Salary Advance", "Cash Advance"],
        default="Loan",
        required=True,
        description="Kind",
        hint="A loan or salary advance is paid back from pay; a cash advance is spent on the "
        "company's behalf and settled by the expense claim that follows.",
    )
    employee = ManyToOne(
        "Employee",
        related_name="advances",
        required=True,
        on_delete="RESTRICT",
        description="Employee",
        default=lambda self: self._default_employee(),
        searchable=True,
    )
    manager = ManyToOne(
        "Employee",
        related_name="advances_to_approve",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Approver",
    )
    can_approve = Boolean(store=False, calculate="compute_can_approve", description="Can Approve")
    date = Date(
        required=True,
        default=lambda self: company_today(),
        description="Date",
        hint="The day the advance was requested — for an opening balance, the cut-over date "
        "the amount was outstanding on.",
    )
    reason = Text(description="Reason")
    company = ManyToOne(
        "Company",
        related_name="employee_advances",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        # Follows the employee: an HR document belongs to the employee's company.
        calculate="compute_company",
        store=True,
        readonly=False,
        required=True,
        description="Company",
    )
    # The company's currency, always: the advance is paid from the company's books and every
    # recovery is converted into it. Derived, like an expense report's.
    currency = ManyToOne(
        "Currency",
        related_name="employee_advances",
        on_delete="RESTRICT",
        store=True,
        calculate="compute_currency",
        description="Currency",
    )
    amount = Monetary(
        required=True,
        currency_field="currency",
        description="Amount",
        hint="What the employee receives — for an opening balance, what they still owed on "
        "the cut-over date.",
    )
    state = Selection(
        choices=["Draft", "Approved", "Open", "Settled", "Written Off", "Cancelled"],
        default="Draft",
        description="Status",
    )
    # HOW it comes back. Repaying directly is always possible; the Payroll and Expenses
    # bridges add their own way (see `_default_recovery_method`).
    recovery_method = Selection(
        choices=["Direct Repayment"],
        # Room for the ways the bridges add ("Payroll Deduction", "Expense Claim").
        max_length=32,
        description="Recovered By",
        calculate="compute_recovery_method",
        store=True,
        readonly=False,
        required=True,
    )
    due_date = Date(
        description="Due",
        hint="When the cash advance should be accounted for — by an expense claim or a "
        "repayment.",
    )
    # An advance that already existed when the company started using the system. It opens
    # with what was outstanding on the cut-over date and pays nothing out: the money left
    # the bank before, and the company's own opening entry carries it in the books.
    is_opening_balance = Boolean(
        default=False,
        description="Opening Balance",
        hint="An advance that was already outstanding when you started. It opens without a "
        "payment; your opening journal entry carries it in the books.",
    )
    movements = OneToMany("AdvanceMovement", related_name="advance", description="Movements", readonly=True)
    # THE balance: every movement, summed by the database for the whole page.
    outstanding = Monetary(
        store=False,
        aggregate=Sum("movements__amount"),
        currency_field="currency",
        description="Outstanding",
    )
    paid_out = Monetary(
        store=False,
        aggregate=Sum("movements__amount", filter=Q(amount__gt=0)),
        currency_field="currency",
        description="Paid Out",
    )
    disbursement_payment = ManyToOne(
        "Payment",
        related_name="disbursed_advances",
        on_delete="SET NULL",
        description="Disbursement",
        clone=False,
    )

    # ---- calculated ---------------------------------------------------------

    @Model.calculate("employee")
    async def compute_company(self):
        """The employee's company — see `Employee.assign_document_company`."""
        await get_model("Employee").assign_document_company(self)

    @Model.calculate("company", "company__currency")
    async def compute_currency(self):
        await self.fetch_related("company", "company__currency")
        for record in self:
            record.currency = record.company.currency if record.company else None

    @Model.calculate("employee", "employee__manager", "state")
    async def compute_manager(self):
        await self.fetch_related("employee")
        for record in self:
            # Frozen once decided: on an approved advance `manager` is the approver of record.
            if record.state not in ("Draft",) and record.manager_id:
                continue
            record.manager = record.employee.manager if record.employee else None

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state == "Draft" and await _is_approver(record)

    @Model.calculate("kind", "state")
    async def compute_recovery_method(self):
        for record in self:
            # A choice made on a draft follows the kind; past Draft it is the advance's terms.
            if record.state not in (None, "Draft") and record.recovery_method:
                continue
            record.recovery_method = await self._default_recovery_method(record.kind)

    async def _default_recovery_method(self, kind):
        """How an advance of `kind` comes back when nobody says otherwise. Without Payroll or
        Expenses there is one way: the employee pays it back. Each bridge answers for its own
        kinds and passes the rest on (`super()`)."""
        return "Direct Repayment"

    def require_treasury_role(cls):
        """Refuse unless the caller may move money on an advance (see `_TREASURY_GROUPS`).
        On the model so the bridges' own money actions ask the same question."""
        _assert_treasury_role()

    async def _default_employee(self):
        """The signed-in user's own employee record: asking for an advance for yourself is
        the everyday case."""
        env = env_ctx.get()
        if not (env and env.user_id):
            return None
        return await get_model("Employee").filter(user=env.user_id).first()

    async def get_display_name(self):
        for record in self:
            record.display_name = record.reference or t("New Advance")

    # ---- lifecycle ----------------------------------------------------------

    async def create(cls, records):
        Employee = get_model("Employee")
        for record in records:
            amount = record.get("amount")
            if amount is not None and amount <= 0:
                raise ValidationError(t("An advance must be for more than zero."))
            # DERIVED: the company is the employee's (`compute_company`), and it has to be
            # known now — the reference is numbered within the company as the row is
            # created, before the stored compute runs, so a company left to the creator's
            # default numbered from the wrong company's series.
            employee = record.get("employee")
            if employee:
                employee_id = employee if isinstance(employee, int) else employee.id
                with elevate():
                    found = await Employee.filter(id=employee_id).first()
                if found is not None and found.company_id:
                    record["company"] = found.company_id
        return await super().create(records)

    async def update(cls, records, **vals):
        if "amount" in vals and vals["amount"] is not None and vals["amount"] <= 0:
            raise ValidationError(t("An advance must be for more than zero."))
        return await super().update(records, **vals)

    async def delete(cls, records):
        """An advance that has moved money is the record behind that money. Cancel a draft
        or approved one instead; write off one that is open."""
        for record in records:
            if record.state not in ("Draft", "Cancelled") or await get_model("AdvanceMovement").filter(advance=record.id).exists():
                raise UserError(t(
                    "Only a draft or cancelled advance that never paid anything out can be "
                    "deleted."
                ))
        return await super().delete(records)

    # ---- accounts and journals ---------------------------------------------

    async def _advance_account(self):
        """The account advances are carried on: an asset — what employees owe back."""
        return await get_model("Account").resolve_role(
            "employee_advances", company_id=self.company_id, required=True
        )

    async def _payment_journal(self):
        journal = await get_model("Journal").resolve_default(
            self.company_id, ["Bank", "Cash"], config_key="hr_advance_journal"
        )
        if not journal:
            raise UserError(t("No Bank or Cash journal exists to pay the advance from. Add one in Accounting."))
        return journal

    async def _employee_contact_id(self):
        await self.fetch_related("employee", "employee__work_contact")
        contact = self.employee.work_contact if self.employee else None
        if not contact:
            raise UserError(t(
                "The employee needs a work contact before money can be paid to or received "
                "from them."
            ))
        return contact.id

    # ---- the ledger ---------------------------------------------------------

    async def balance(self):
        """What is still owed, read from the movements now (not the page's aggregate, which
        was computed before this call's own writes)."""
        # A fact about the advance, asked on the system's authority: payroll computing a
        # payslip needs it without holding HR's read on the ledger.
        with elevate():
            rows = await get_model("AdvanceMovement").filter(advance=self.id).all()
        await self.fetch_related("currency")
        return round_money(sum(row.amount for row in rows), self.currency)

    async def add_movement(self, kind, amount, when, **links):
        """Record one movement and bring the advance's state in line with the balance.

        The one writer of the ledger: disbursement, repayment and write-off here, and the
        bridges' payroll deductions and expense settlements, all come through it. `amount` is
        positive; the kind decides the sign."""
        AdvanceMovement = get_model("AdvanceMovement")
        await self.fetch_related("currency")
        amount = round_money(amount, self.currency)
        if amount <= 0:
            return None
        signed = amount if kind in AdvanceMovement.INCREASES else -amount
        with elevate():
            movement = await AdvanceMovement.create(
                advance=self.id, kind=kind, amount=signed, date=when, **links
            )
        await self.sync_state()
        return movement

    async def sync_state(self):
        """Open while something is owed, Settled once nothing is. A write-off ends it for good;
        a payslip cancelled after the last deduction reopens a settled advance."""
        with elevate():
            fresh = await get_model("EmployeeAdvance").filter(id=self.id).first()
        if fresh.state not in _LIVE:
            return
        owed = await fresh.balance()
        target = "Open" if owed > 0 else "Settled"
        if fresh.state != target:
            with elevate():
                await get_model("EmployeeAdvance").update([fresh], state=target)

    # ---- workflow -----------------------------------------------------------

    @Model.method
    async def action_approve(cls, records):
        for record in records:
            if record.state != "Draft":
                raise UserError(t("Only a draft advance can be approved."))
            if record.is_opening_balance:
                raise UserError(t(
                    "An opening balance is not approved — it already exists. Use Record "
                    "Opening Balance."
                ))
            if not await _is_approver(record):
                raise AccessError(t("Only the employee's manager or an HR manager can approve this advance."))
            await record._check_terms()
            await cls.update([record], state="Approved")

    async def _check_terms(self):
        """Refuse terms that could never be recovered. Bridges add their own (`super()`)."""
        if self.recovery_method == "Direct Repayment" and self.kind == "Cash Advance" and not self.due_date:
            raise UserError(t("Give the cash advance a due date, so it is clear when it must be accounted for."))

    @Model.method
    async def action_disburse(cls, records):
        """Pay the advance out: a real Payment from the bank or cash journal to the employee,
        on the advance account — and the first movement of its ledger."""
        _assert_treasury_role()
        Payment = get_model("Payment")
        for record in records:
            if record.state != "Approved":
                raise UserError(t("Only an approved advance can be paid out."))
            journal = await record._payment_journal()
            contact_id = await record._employee_contact_id()
            today = await company_today(record.company_id)
            # Paying out writes the general ledger; the HR manager is authorized to disburse
            # but is not an accounting user, so the ledger side runs as a system operation.
            with elevate():
                payment = (await Payment.create(
                    type="Send",
                    partner_type="Advance",
                    contact=contact_id,
                    journal=journal.id,
                    company=record.company_id,
                    currency=record.currency_id,
                    total_amount=record.amount,
                    date=today,
                    # Stored data (the payment's own memo), not UI copy.
                    memo=f"Advance — {record.reference}",
                ))[0]
                await payment.post()
                await cls.update([record], state="Open", disbursement_payment=payment.id)
            await record.add_movement("Disbursement", record.amount, today, payment=payment.id)

    @Model.method
    async def action_record_opening_balance(cls, records):
        """Open an advance that already existed at cut-over: the amount outstanding on that
        date becomes its first movement. No payment — the company's opening entry carries
        the balance in the books."""
        _assert_treasury_role()
        for record in records:
            if record.state != "Draft" or not record.is_opening_balance:
                raise UserError(t("Only a draft opening balance can be recorded."))
            await record._check_terms()
            with elevate():
                await cls.update([record], state="Open")
            await record.add_movement("Opening Balance", record.amount, _as_date(record.date))

    @Model.method
    async def action_record_repayment(cls, records):
        """Open the repayment dialog: money the employee hands back."""
        _assert_treasury_role()
        record = records[0]
        if record.state != "Open":
            raise UserError(t("Only an open advance can be repaid."))
        return {
            "type": "wizard",
            "model": "AdvanceRepayment",
            "title": t("Record Repayment"),
            "ctx": {"advance_id": record.id},
        }

    async def receive_repayment(self, amount, when, journal=None):
        """Money back from the employee: an incoming Payment on the advance account, and a
        Repayment movement. Never more than is owed."""
        _assert_treasury_role()
        if self.state != "Open":
            raise UserError(t("Only an open advance can be repaid."))
        await self.fetch_related("currency")
        owed = await self.balance()
        amount = round_money(amount, self.currency)
        if amount <= 0:
            raise UserError(t("Enter the amount the employee repaid."))
        if amount > owed:
            raise UserError(t(
                "The employee owes {owed} on this advance — a repayment can't be more than that.",
                owed=format_monetary(owed, self.currency, locale=await ambient_number_locale()),
            ))
        journal = journal or await self._payment_journal()
        contact_id = await self._employee_contact_id()
        with elevate():
            payment = (await get_model("Payment").create(
                type="Receive",
                partner_type="Advance",
                contact=contact_id,
                journal=journal.id,
                company=self.company_id,
                currency=self.currency_id,
                total_amount=amount,
                date=when,
                memo=f"Advance repayment — {self.reference}",
            ))[0]
            await payment.post()
        return await self.add_movement("Repayment", amount, when, payment=payment.id)

    @Model.method
    async def action_write_off(cls, records):
        """Give up on what is still owed: a journal entry moving it from the advance account
        to the write-off expense, and a Write-off movement that ends the advance."""
        _assert_treasury_role()
        for record in records:
            if record.state != "Open":
                raise UserError(t("Only an open advance can be written off."))
            owed = await record.balance()
            if owed <= 0:
                raise UserError(t("Nothing is owed on this advance."))
            today = await company_today(record.company_id)
            entry = await record._post_write_off(owed, today)
            await record.add_movement("Write-off", owed, today, journal_entry=entry.id)
            with elevate():
                await cls.update([record], state="Written Off")

    async def _post_write_off(self, amount, when):
        JournalEntry = get_model("JournalEntry")
        journal = await get_model("Journal").resolve_default(self.company_id, "Miscellaneous")
        if not journal:
            raise UserError(t("No Miscellaneous journal exists to post the write-off to. Add one in Accounting."))
        expense = await get_model("Account").resolve_role("write_off", company_id=self.company_id, required=True)
        advance_account = await self._advance_account()
        contact_id = await self._employee_contact_id()
        # Stored labels, read back as ledger content — not UI copy.
        label = f"Advance written off — {self.reference}"
        with elevate():
            entry = await JournalEntry.create(
                date=when, journal=journal.id, state="Draft",
                reference=self.reference, currency=self.currency_id,
            )
            await get_model("JournalEntryLine").create([
                {"entry": entry.id, "account": expense.id, "label": label, "contact": contact_id,
                 "debit": amount, "credit": 0.0, "currency": self.currency_id, "amount_currency": amount},
                {"entry": entry.id, "account": advance_account.id, "label": label, "contact": contact_id,
                 "debit": 0.0, "credit": amount, "currency": self.currency_id, "amount_currency": -amount},
            ])
            await entry.post()
        return entry

    @Model.method
    async def action_cancel(cls, records):
        for record in records:
            if record.state not in ("Draft", "Approved"):
                raise UserError(t(
                    "Only a draft or approved advance can be cancelled. Write off an open one "
                    "instead."
                ))
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError(t("Only the employee, their manager or an HR manager can cancel this advance."))
            await cls.update([record], state="Cancelled")

    @Model.method
    async def action_reset_to_draft(cls, records):
        for record in records:
            if record.state not in ("Approved", "Cancelled"):
                raise UserError(t("Only an approved or cancelled advance can be reset to draft."))
            if not await _is_approver(record):
                raise AccessError(t("Only the employee's manager or an HR manager can reopen this advance."))
            await cls.update([record], state="Draft")

    async def action_view_disbursement(self):
        """Open the payment the advance was paid out with."""
        if not self.disbursement_payment_id:
            raise UserError(t("This advance has not been paid out."))
        return await get_action(model="Payment", record_id=self.disbursement_payment_id)


class AdvanceMovement(Model):
    """One line of an advance's ledger. The sum of an advance's movements is what the
    employee still owes. Written only by the advance's own actions and the bridges that
    recover it — never by hand."""

    _verbose_name = "Advance Movement"
    _order_by = ["date ASC", "id ASC"]
    _name_field = "kind"

    # The kinds that add to the debt; every other kind reduces it.
    INCREASES = ("Opening Balance", "Disbursement")

    advance = ManyToOne(
        "EmployeeAdvance", related_name="movements", required=True, on_delete="CASCADE",
        description="Advance",
    )
    company = ManyToOne(
        "Company", related_name="advance_movements", on_delete="CASCADE",
        related_field="advance__company", store=True, description="Company",
    )
    currency = ManyToOne(
        "Currency", related_name="advance_movements", on_delete="SET NULL",
        related_field="advance__currency", store=False, description="Currency",
    )
    date = Date(required=True, description="Date")
    kind = Selection(
        choices=["Opening Balance", "Disbursement", "Payroll Deduction", "Expense Settlement",
                 "Repayment", "Write-off"],
        required=True,
        description="Movement",
    )
    amount = Monetary(currency_field="currency", description="Amount")
    payment = ManyToOne("Payment", related_name="advance_movements", on_delete="SET NULL", description="Payment")
    journal_entry = ManyToOne(
        "JournalEntry", related_name="advance_movements", on_delete="SET NULL", description="Journal Entry",
    )
