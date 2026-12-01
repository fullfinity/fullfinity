# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action


class TimeOffTypePayroll(Model):
    """Whether the salary for this kind of leave is paid BEFORE the leave starts.

    A legal duty in some countries (Saudi Arabia's "prepaid annual leave") and a company
    policy in others, so it is declared per leave type — and lives here, in payroll, because
    paying salary is payroll's business; the time off app never needs to know it exists."""

    __inherit__ = "TimeOffType"

    leave_salary_advance = Selection(
        choices=["Never", "On Request", "Always"],
        default="Never",
        description="Leave Salary in Advance",
        hint="Pay the salary for the leave days before the leave starts. On Request: only when "
        "the request asks for it. Always: every approved request of this type.",
    )
    leave_advance_min_days = Float(
        default=0.0,
        description="Minimum Days for Advance",
        hint="Only leave of at least this many days is paid in advance. 0 means any length.",
    )

    # ---- pay by length of leave (sick leave) ------------------------------------------
    # The Gulf's sick-leave laws pay the first days in full, the next ones in part, the rest
    # not at all — counted across a year. Declared here, on the leave type, as ordered tiers;
    # payroll reads each day of leave at its tier's pay. A paid type with no tiers is paid in
    # full, as before.
    pay_tiers = OneToMany(
        "TimeOffPayTier",
        related_name="time_off_type",
        description="Pay by Length of Leave",
        hint="In order: so many days at this % of pay, then the next. Days beyond the last tier "
        "are unpaid. Leave empty to pay every day in full.",
    )
    pay_tier_year = Selection(
        choices=["Year of Service", "Calendar Year", "Year From First Day of Leave"],
        default="Year of Service",
        description="Tiers Count Over",
        hint="The year the tiers start again in. Year From First Day of Leave: twelve months from "
        "the first day of this leave, the next year from the first day after that.",
    )
    paid_after_months = Integer(
        default=0,
        description="Paid After (Months of Service)",
        hint="Leave of this type taken before this much service is unpaid. 0 pays it from the start.",
    )
    pay_tier_carry_over = Float(
        default=0.0,
        description="Unused Days Carried Over (Max)",
        hint="Paid days not used in a year are added to the next year's tiers, up to this many "
        "in all. 0 carries nothing over.",
    )


class TimeOffPayTier(Model):
    """So many days of a leave type at so much of the pay — one step of a sick-leave scale.
    Days are calendar days of leave, weekends inside it included, as the laws count them."""

    _verbose_name = "Time Off Pay Tier"
    _order_by = ["sequence ASC", "id ASC"]

    time_off_type = ManyToOne(
        "TimeOffType", related_name="pay_tiers", required=True, on_delete="CASCADE",
        description="Time Off Type",
        searchable=True,
    )
    sequence = Integer(default=10, description="Sequence")
    days = Float(required=True, description="Days", hint="Calendar days of leave at this pay.")
    pay_percent = Float(default=100.0, description="Pay %", hint="Share of the pay these days are paid at.")

    @Model.validate("days", "pay_percent")
    async def _check_tier(self):
        for record in self:
            if record.days <= 0:
                raise ValidationError(t("A pay tier needs a number of days above zero."))
            if not 0 <= record.pay_percent <= 100:
                raise ValidationError(t("A pay tier's pay must be between 0% and 100%."))


class ConfigurationLeaveAdvance(Model):
    """Who is told when a leave-salary advance falls due."""

    __inherit__ = "Configuration"

    payroll_leave_advance_user = ManyToOne(
        "User",
        related_name="config_payroll_leave_advance_user",
        company_scoped=True,
        groups=["payroll_manager"],
        on_delete="SET NULL",
        description="Leave Advances Handled By",
        hint="Gets a to-do, due the day before the leave starts, for every leave salary "
        "advance created when time off is approved.",
    )


class TimeOffRequestPayroll(Model):
    """Approving a request that qualifies creates its leave-salary advance payslip at once —
    the leave's start date decides when the money is due, not the next payroll run, so an
    employee flying out on the 10th is never waiting for the run on the 25th. Taking the
    approval back withdraws an advance that has not been finalised yet."""

    __inherit__ = "TimeOffRequest"

    pay_salary_in_advance = Boolean(
        default=False,
        description="Leave Salary in Advance",
        hint="Ask for the salary for these days to be paid before the leave starts.",
    )
    # The type's policy, mirrored so the form can show the request's own choice only where
    # the policy leaves one to make.
    leave_salary_advance_policy = Selection(
        choices=["Never", "On Request", "Always"],
        related_field="time_off_type__leave_salary_advance",
        store=False,
        description="Leave Salary Advance Policy",
    )
    advance_payslip_count = Integer(
        aggregate=Count("advance_payslips", filter=Q(state__in=["Draft", "Computed", "Locked"])),
        store=False,
        description="Leave Salary Advance",
    )

    async def update(cls, records, **vals):
        """React to the request entering or leaving Approved — the one place both the
        approval paths (manager, HR second step, self-approving types) and the withdrawal
        paths (refuse, reset to draft) pass through."""
        if "state" not in vals:
            return await super().update(records, **vals)
        before = {record.id: record.state for record in records}
        result = await super().update(records, **vals)
        Payslip = get_model("Payslip")
        if vals["state"] == "Approved":
            approved = [r for r in records if before.get(r.id) != "Approved"]
            if approved:
                await Payslip.create_leave_advances(approved)
        elif vals["state"] in ("Draft", "Refused"):
            withdrawn = [r for r in records if before.get(r.id) == "Approved"]
            if withdrawn:
                await Payslip.withdraw_leave_advances(withdrawn)
        return result

    async def action_view_leave_advance(self):
        """Open the leave-salary advance payslip this request was paid by."""
        slip = await get_model("Payslip").filter(
            time_off_request=self.id, state__in=["Draft", "Computed", "Locked"]
        ).order_by("id DESC").first()
        if not slip:
            raise UserError(t("This time off has no leave salary advance."))
        return await get_action(identifier="hr_payslip_action", model="Payslip", record_id=slip.id)
