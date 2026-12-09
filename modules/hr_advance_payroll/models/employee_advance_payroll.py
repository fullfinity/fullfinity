# SPDX-License-Identifier: Apache-2.0
import math
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.utils import round_money


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _months_through(start, day):
    """How many monthly instalments have fallen due by `day` when the first falls in the
    month of `start`: 0 before that month, 1 in it, 2 in the next, …"""
    start, day = _as_date(start), _as_date(day)
    if not start or not day:
        return 0
    return max(0, (day.year - start.year) * 12 + (day.month - start.month) + 1)


class EmployeeAdvancePayroll(Model):
    """Recovering an advance from pay: one instalment a month, from a chosen month.

    The terms are either a number of instalments (the amount divided evenly, the last one
    taking the rounding) or a fixed amount per month (the last one taking what is left). They
    say how much should have been recovered from pay by any month; each payslip takes the
    difference between that and what payslips have already taken, so an instalment cut back
    by a cap is recovered on the next payslip, and a repayment in between shortens the tail.
    """

    __inherit__ = "EmployeeAdvance"

    _selection_add = {"recovery_method": ["Payroll Deduction"]}
    _selection_ondelete = {"recovery_method": {"Payroll Deduction": "Direct Repayment"}}

    instalment_basis = Selection(
        choices=["Number of Instalments", "Fixed Amount"],
        default="Number of Instalments",
        description="Instalments By",
    )
    instalment_count = Integer(
        default=1,
        description="Instalments",
        hint="How many monthly payslips recover the advance. For an opening balance, the "
        "instalments still left.",
    )
    instalment_amount = Monetary(
        currency_field="currency",
        description="Per Month",
        hint="The amount taken from each payslip; the last one takes whatever is left.",
    )
    recovery_start = Date(
        description="First Deduction",
        hint="The first month a payslip recovers the advance — any day of that month.",
    )
    monthly_instalment = Monetary(
        store=False,
        calculate="compute_monthly_instalment",
        currency_field="currency",
        description="Monthly Instalment",
    )

    @Model.calculate("amount", "instalment_basis", "instalment_count", "instalment_amount", "currency")
    async def compute_monthly_instalment(self):
        await self.fetch_related("currency")
        for record in self:
            schedule = record.instalment_schedule(record.amount)
            record.monthly_instalment = schedule[0] if schedule else 0.0

    async def _default_recovery_method(self, kind):
        if kind in ("Loan", "Salary Advance"):
            return "Payroll Deduction"
        return await super()._default_recovery_method(kind)

    async def _check_terms(self):
        await super()._check_terms()
        if self.recovery_method != "Payroll Deduction":
            return
        if not self.recovery_start:
            raise UserError(t("Choose the month of the first deduction."))
        if self.instalment_basis == "Fixed Amount":
            if not self.instalment_amount or self.instalment_amount <= 0:
                raise UserError(t("Enter the amount to recover from each payslip."))
        elif self.instalment_count < 1:
            raise UserError(t("An advance is recovered in at least one instalment."))

    # ---- the schedule -------------------------------------------------------

    def instalment_schedule(self, principal):
        """The monthly instalments that recover `principal` exactly: equal ones with the
        rounding on the last (by number), or the fixed amount with the remainder last."""
        rounding = self.currency.rounding if self.currency and self.currency.rounding else 0.01
        principal = round_money(principal or 0.0, self.currency)
        if principal <= 0:
            return []
        if self.instalment_basis == "Fixed Amount":
            each = round_money(self.instalment_amount, self.currency)
            if each <= 0:
                return []
            # A ratio, not money: the tolerance keeps 1000 / 250 at exactly four instalments.
            count = max(1, math.ceil(principal / each - 1e-9))
        else:
            count = max(1, self.instalment_count or 1)
            # Rounded DOWN to the currency step, so the last instalment is never smaller than
            # the rest by more than a rounding step.
            each = math.floor(principal / count / rounding + 1e-9) * rounding
            each = round_money(each, self.currency)
        schedule = [each] * (count - 1)
        schedule.append(round_money(principal - each * (count - 1), self.currency))
        return [amount for amount in schedule if amount > 0]

    def scheduled_through(self, principal, day):
        """What the terms say payroll should have recovered by the end of `day`'s month."""
        due = _months_through(self.recovery_start, day)
        return round_money(sum(self.instalment_schedule(principal)[:due]), self.currency)

    async def principal(self):
        """What was put on the advance: the payout, or the opening balance."""
        with elevate():
            rows = await get_model("AdvanceMovement").filter(
                Q(advance__id=self.id) & Q(kind__in=["Opening Balance", "Disbursement"])
            ).all()
        await self.fetch_related("currency")
        return round_money(sum(row.amount for row in rows), self.currency)

    # ---- recovering a cash advance's remainder from pay ---------------------

    @Model.method
    async def action_deduct_from_pay(cls, records):
        """Recover what is left of a cash advance from the employee's next payslip — the
        usual end of one whose expenses came to less than was handed over."""
        cls.require_treasury_role()
        for record in records:
            if record.state != "Open" or record.recovery_method == "Payroll Deduction":
                raise UserError(t("Only an open advance that is not already recovered from pay can be."))
            today = await company_today(record.company_id)
            # The terms of an open advance are frozen against hand edits; switching how its
            # remainder comes back is this action's own decision, so it writes past it.
            with elevate():
                await cls.update(
                    [record], recovery_method="Payroll Deduction", recovery_start=today.replace(day=1),
                    instalment_basis="Number of Instalments", instalment_count=1,
                )
