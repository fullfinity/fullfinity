from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers
from fullfinity.engine.context import env_ctx
from datetime import date


async def _is_approver(record):
    """True if the current user may approve this overtime: an HR Manager (governs all)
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
    """True if the current user is the overtime's own employee, or a trusted
    system/no-user context."""
    env = env_ctx.get()
    uid = getattr(env, "user_id", None)
    if not uid:
        return True
    await record.fetch_related("employee")
    if not record.employee:
        return False
    await record.employee.fetch_related("user")
    return bool(record.employee.user and record.employee.user.id == uid)


class OvertimeCategory(Model):
    """A company-defined overtime tier. The `multiplier` is applied to the employee's
    hourly rate when payroll values approved overtime, so each company sets its own
    scale (normal 1.25×, weekend 1.5×, public holiday 2.5×, …) — not a statutory
    constant. The category flagged `is_default` is assigned to overtime auto-drafted
    from attendance, for the reviewer to confirm or change."""

    _verbose_name = "Overtime Category"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Category")
    code = Char(max_length=64, description="Code", hint="Optional stable handle for reporting.")
    multiplier = Float(
        default=1.0,
        required=True,
        description="Rate Multiplier",
        hint="Factor applied to the hourly rate, e.g. 1.25 for time-and-a-quarter.",
    )
    is_default = Boolean(
        default=False,
        description="Default",
        hint="Overtime auto-drafted from attendance uses the default category.",
    )
    active = Boolean(default=True, description="Active")
    company = ManyToOne(
        "Company",
        related_name="overtime_categories",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )


class Overtime(Model):
    """An overtime claim for extra work in a period — auto-drafted from attendance
    (time worked beyond the schedule) or filed manually, then submitted and approved.
    Only Approved overtime is valued and paid by payroll: hours × the category
    multiplier × the employee's hourly rate."""

    _verbose_name = "Overtime"
    _track = True
    _order_by = ["date DESC", "id DESC"]

    employee = ManyToOne("Employee", related_name="overtimes", required=True, on_delete="CASCADE", description="Employee")
    date = Date(required=True, default=lambda self: date.today(), description="Date")
    hours = Float(default=0.0, required=True, description="Hours")
    category = ManyToOne(
        "OvertimeCategory",
        related_name="overtimes",
        on_delete="RESTRICT",
        description="Category",
    )
    state = Selection(
        choices=["Draft", "To Approve", "Approved", "Refused"],
        default="Draft",
        description="Status",
    )
    source = Selection(
        choices=["Manual", "Attendance"],
        default="Manual",
        description="Source",
        hint="Attendance: auto-drafted from a check-out that exceeded the schedule.",
    )
    attendance = ManyToOne("Attendance", related_name="overtimes", on_delete="SET NULL", description="Attendance")
    manager = ManyToOne(
        "Employee",
        related_name="overtimes_to_approve",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Approver",
    )
    can_approve = Boolean(default=False, store=False, calculate="compute_can_approve", description="Can Approve")
    reason = Text(description="Reason")
    company = ManyToOne(
        "Company",
        related_name="overtimes",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state == "To Approve" and await _is_approver(record)

    @Model.calculate("employee", "employee__manager")
    async def compute_manager(self):
        for record in self:
            await record.fetch_related("employee")
            if record.employee:
                await record.employee.fetch_related("manager")
                record.manager = record.employee.manager
            else:
                record.manager = None

    # ---- auto-draft from attendance -----------------------------------------

    async def draft_from_attendance(cls, attendance):
        """Create a Draft overtime claim for an attendance's overtime hours, if any.
        Idempotent (one claim per attendance) and never auto-approves — the employee or
        manager reviews it, sets/confirms the category, and submits. Picks the company's
        default category as a starting point."""
        ot_hours = attendance.overtime_hours or 0.0
        if ot_hours <= 0:
            return None
        existing = await cls.filter(attendance=attendance.id).first()
        if existing:
            return None
        OvertimeCategory = get_model("OvertimeCategory")
        default_cat = await OvertimeCategory.filter(
            is_default=True, active=True, company=attendance.company_id
        ).first()
        ci = attendance.check_in
        d = ci.date() if hasattr(ci, "date") else date.fromisoformat(str(ci)[:10])
        return await cls.create(
            employee=attendance.employee_id,
            date=d,
            hours=round(ot_hours, 2),
            category=default_cat.id if default_cat else None,
            state="Draft",
            source="Attendance",
            attendance=attendance.id,
            company=attendance.company_id,
        )

    # ---- workflow -----------------------------------------------------------

    @Model.method
    async def action_submit(cls, records):
        for record in records:
            if record.state != "Draft":
                raise UserError("Only a draft overtime can be submitted.")
            if not record.hours or record.hours <= 0:
                raise UserError("Overtime hours must be greater than zero.")
            await record.fetch_related("category")
            if not record.category:
                raise UserError("Select an overtime category before submitting.")
            await cls.update([record], state="To Approve")

    @Model.method
    async def action_approve(cls, records):
        for record in records:
            if record.state not in ("Draft", "To Approve"):
                raise UserError("Only a draft or pending overtime can be approved.")
            if not await _is_approver(record):
                raise AccessError("Only the employee's manager or HR can approve this overtime.")
            if not record.hours or record.hours <= 0:
                raise UserError("Overtime hours must be greater than zero.")
            await record.fetch_related("category")
            if not record.category:
                raise UserError("Select an overtime category before approving.")
            await cls.update([record], state="Approved")

    @Model.method
    async def action_refuse(cls, records):
        for record in records:
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can refuse this overtime.")
        await cls.update(records, state="Refused")

    @Model.method
    async def action_reset_to_draft(cls, records):
        for record in records:
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can reset this overtime.")
        await cls.update(records, state="Draft")
