# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float, round_money


class ExpenseReportAdvance(Model):
    """An expense report that accounts for a cash advance.

    Posting it sets what the employee spent against what they were handed: the employee
    payable the expenses raised is matched against the advance (an Expense Settlement
    movement, and an entry moving the amount from the payable to the advance account), so
    only the difference is reimbursed. Spent less than the advance → nothing to reimburse
    and the rest stays outstanding on the advance; spent more → the excess is reimbursed.
    """

    __inherit__ = "ExpenseReport"

    advance = ManyToOne(
        "EmployeeAdvance",
        related_name="expense_reports",
        on_delete="RESTRICT",
        description="Cash Advance",
        hint="The employee's open cash advance these expenses were paid from. Posting the "
        "report settles it, and only what the advance did not cover is reimbursed.",
        filter="Q(kind='Cash Advance') & Q(state='Open') & Q(employee=employee)",
    )
    advance_settled = Monetary(
        default=0.0,
        currency_field="currency",
        readonly=True,
        description="Covered by Advance",
        clone=False,
    )
    advance_settlement_entry = ManyToOne(
        "JournalEntry",
        related_name="advance_settled_expense_reports",
        on_delete="SET NULL",
        description="Advance Settlement Entry",
        clone=False,
    )

    @Model.calculate(
        "expense_lines",
        "expense_lines__amount_company_currency",
        "expense_lines__tax_company_currency",
        "expense_lines__payment_mode",
        "currency",
        "advance_settled",
    )
    async def compute_totals(self):
        """Re-declared so what is reimbursed follows the advance: the employee is owed what
        they paid themselves, less what their cash advance already covered."""
        await super().compute_totals()
        for record in self:
            if record.advance_settled:
                rounding = record.currency.rounding if record.currency and record.currency.rounding else 0.01
                record.amount_to_reimburse = round_float(
                    record.amount_to_reimburse - record.advance_settled, rounding=rounding
                )

    async def _post_entry(self):
        await self._check_advance()
        await super()._post_entry()
        if self.advance_id:
            fresh = await get_model("ExpenseReport").filter(id=self.id).first()
            await fresh._settle_advance()

    async def _check_advance(self):
        if not self.advance_id:
            return
        with elevate():
            advance = await get_model("EmployeeAdvance").filter(id=self.advance_id).first()
        if advance.employee_id != self.employee_id or advance.kind != "Cash Advance":
            raise UserError(t("The cash advance on this report belongs to another employee."))
        if advance.state != "Open":
            raise UserError(t(
                "The cash advance {advance} is no longer open. Remove it from the report, or "
                "choose the employee's open one.",
                advance=advance.reference,
            ))

    async def _settle_advance(self):
        """Set the report's payable against the cash advance, for as much as both allow."""
        JournalEntry = get_model("JournalEntry")
        JournalEntryLine = get_model("JournalEntryLine")
        await self.fetch_related("currency")
        payable = await self._payable_account()
        # Bridging into the employee's advance and the books is part of posting the report —
        # which the accounting team is doing — so it runs on the system's authority.
        with elevate():
            advance = await get_model("EmployeeAdvance").filter(id=self.advance_id).first()
            credit = await JournalEntryLine.filter(
                entry=self.journal_entry_id, account=payable.id, credit__gt=0
            ).first()
        if credit is None:
            return   # every expense was company-paid: nothing was owed to set against it
        owed = round_money(abs(credit.amount_residual), self.currency)
        amount = round_money(min(owed, await advance.balance()), self.currency)
        if amount <= 0:
            return
        advance_account = await advance._advance_account()
        contact_id = await self._employee_contact_id()
        journal = await self._expense_journal()
        when = self.accounting_date
        # Stored ledger labels, not UI copy.
        label = f"Cash advance {advance.reference} — {self.report_ref}"
        with elevate():
            entry = await JournalEntry.create(
                date=when, journal=journal.id, state="Draft",
                reference=self.report_ref, currency=self.currency_id,
            )
            lines = await JournalEntryLine.create([
                {"entry": entry.id, "account": payable.id, "label": label, "contact": contact_id,
                 "debit": amount, "credit": 0.0, "currency": self.currency_id, "amount_currency": amount},
                {"entry": entry.id, "account": advance_account.id, "label": label, "contact": contact_id,
                 "debit": 0.0, "credit": amount, "currency": self.currency_id, "amount_currency": -amount},
            ])
            await entry.post()
            # The employee's payable is cleared by the advance as far as it reaches — the
            # same matching a reimbursement does for the rest.
            await get_model("Reconciliation").create(
                debit_line=lines[0].id, credit_line=credit.id, amount=amount,
                currency=self.currency_id, date=when,
            )
            await get_model("ExpenseReport").update(
                [self], advance_settled=amount, advance_settlement_entry=entry.id,
            )
        await advance.add_movement(
            "Expense Settlement", amount, when, journal_entry=entry.id, expense_report=self.id,
        )
        fresh = await get_model("ExpenseReport").filter(id=self.id).first()
        if fresh.amount_to_reimburse <= 0 and fresh.state == "Posted":
            # Nothing left to pay the employee: the advance covered the whole claim.
            with elevate():
                await get_model("ExpenseReport").update([fresh], state="Reimbursed")

    @Model.method
    async def action_cancel(cls, records):
        """Cancelling the report also takes its expenses back off the advance: the
        settlement entry is cancelled and the movement removed, so what the advance covered
        is owed again."""
        result = await super().action_cancel(records)
        Movement = get_model("AdvanceMovement")
        for report in records:
            with elevate():
                movements = await Movement.filter(
                    Q(expense_report__id=report.id) & Q(kind="Expense Settlement")
                ).all()
                if not (movements or report.advance_settlement_entry_id or report.advance_settled):
                    continue
                if report.advance_settlement_entry_id:
                    entry = await get_model("JournalEntry").filter(id=report.advance_settlement_entry_id).first()
                    if entry and entry.state == "Posted":
                        await entry.cancel()
                advance_ids = {m.advance_id for m in movements}
                if movements:
                    await Movement.delete(movements)
                await cls.update([report], advance_settled=0.0, advance_settlement_entry=None)
                advances = await get_model("EmployeeAdvance").filter(id__in=list(advance_ids)).all() if advance_ids else []
            for advance in advances:
                await advance.sync_state()
        return result

    async def action_view_advance(self):
        """Open the cash advance this report settles."""
        if not self.advance_id:
            raise UserError(t("This report is not linked to a cash advance."))
        return await get_action(model="EmployeeAdvance", record_id=self.advance_id)
