from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers
from fullfinity.engine.context import env_ctx
from datetime import date, timedelta


async def _is_approver(record):
    """True if the current user may approve this request: an HR Manager (governs all)
    or the requesting employee's own line manager (the relationship — not a group)."""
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
    """True if the current user is the request's own employee (self-withdraw), or a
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


class LeaveRequest(Model):
    """A request for personal leave. Duration is computed from the employee's
    WorkSchedule and excludes company holidays (WorkScheduleHoliday); approval posts
    a negative LeaveLedger entry, and refusing/resetting an approved request removes it."""

    _verbose_name = "Leave Request"
    _track = True
    _order_by = ["date_from DESC", "id DESC"]

    employee = ManyToOne(
        "Employee",
        related_name="leave_requests",
        required=True,
        on_delete="CASCADE",
        description="Employee",
    )
    leave_type = ManyToOne(
        "LeaveType",
        related_name="requests",
        required=True,
        on_delete="RESTRICT",
        description="Leave Type",
    )
    date_from = Date(required=True, description="From")
    date_to = Date(required=True, description="To")
    half_day = Boolean(
        default=False,
        description="Half Day",
        hint="For a single-day request measured in days — counts as 0.5.",
    )
    duration = Float(
        default=0.0,
        store=True,
        calculate="compute_duration",
        description="Duration",
        hint="Working days (or hours) requested, excluding weekends and company holidays.",
    )
    state = Selection(
        choices=["Draft", "To Approve", "Approved", "Refused"],
        default="Draft",
        description="Status",
    )
    manager = ManyToOne(
        "Employee",
        related_name="leave_requests_to_approve",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Approver",
    )
    reason = Text(description="Reason")
    can_approve = Boolean(
        default=False,
        store=False,
        calculate="compute_can_approve",
        description="Can Approve",
    )
    company = ManyToOne(
        "Company",
        related_name="leave_requests",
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

    @Model.calculate("date_from", "date_to", "half_day", "employee", "leave_type")
    async def compute_duration(self):
        for record in self:
            await record.fetch_related("employee", "leave_type")
            emp, ltype = record.employee, record.leave_type
            d_from, d_to = record.date_from, record.date_to
            if not (emp and ltype and d_from and d_to):
                record.duration = 0.0
                continue
            if isinstance(d_from, str):
                d_from = date.fromisoformat(d_from)
            if isinstance(d_to, str):
                d_to = date.fromisoformat(d_to)
            unit = ltype.unit

            await emp.fetch_related("work_schedule", "company")
            schedule = emp.work_schedule
            if not schedule:
                # No schedule assigned: fall back to a plain calendar-day count
                # (can't be precise about working hours without a calendar).
                days = (d_to - d_from).days + 1
                if unit == "Hour":
                    record.duration = 0.0
                else:
                    record.duration = 0.5 if (record.half_day and days == 1) else float(days)
                continue

            await schedule.fetch_related("lines")
            lines = schedule.lines or []
            holidays = await schedule.get_applicable_holidays(emp.company)

            total_minutes = 0.0
            working_days = 0
            d = d_from
            while d <= d_to:
                minutes = schedule.get_available_minutes_on_date(lines, d, holidays=holidays)
                if minutes > 0:
                    working_days += 1
                total_minutes += minutes
                d += timedelta(days=1)

            if unit == "Hour":
                record.duration = round(total_minutes / 60.0, 2)
            elif record.half_day and working_days == 1:
                record.duration = 0.5
            else:
                record.duration = float(working_days)

    # ---- workflow -----------------------------------------------------------

    @Model.method
    async def action_submit(cls, records):
        for record in records:
            if record.state != "Draft":
                raise UserError("Only a draft request can be submitted.")
            await record.fetch_related("leave_type")
            if record.leave_type and not record.leave_type.requires_approval:
                await cls._approve_one(record)
            else:
                await cls.update([record], state="To Approve")

    @Model.method
    async def action_approve(cls, records):
        for record in records:
            if record.state not in ("Draft", "To Approve"):
                raise UserError("Only a draft or pending request can be approved.")
            if not await _is_approver(record):
                raise AccessError("Only the employee's manager or HR can approve this request.")
            await cls._approve_one(record)

    @Model.method
    async def action_refuse(cls, records):
        for record in records:
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can refuse this request.")
            await cls._clear_ledger_entries(record)
        await cls.update(records, state="Refused")

    @Model.method
    async def action_reset_to_draft(cls, records):
        for record in records:
            if not (await _is_approver(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can reset this request.")
            await cls._clear_ledger_entries(record)
        await cls.update(records, state="Draft")

    async def _approve_one(cls, record):
        """Post the negative ledger entry and mark approved (guarding balance)."""
        LeaveLedger = get_model("LeaveLedger")
        await record.fetch_related("leave_type", "employee")
        if not record.duration:
            raise UserError("This request has no duration to approve.")
        if not record.leave_type.allow_negative:
            # Earned-only: balance available as of the leave's start date (GCC practice).
            balance = await record.leave_type.balance_for(record.employee, as_of=record.date_from)
            if balance - record.duration < 0:
                raise UserError(
                    f"Insufficient {record.leave_type.name} balance: {balance} available, "
                    f"{record.duration} requested."
                )
        await LeaveLedger.create(
            employee=record.employee.id,
            leave_type=record.leave_type.id,
            date=record.date_from,
            quantity=-abs(record.duration),
            source="Request",
            leave_request=record.id,
            company=record.company_id,
        )
        await cls.update([record], state="Approved")

    async def _clear_ledger_entries(cls, record):
        """Remove a request's ledger entries when it leaves the Approved state,
        so the balance reflects only live (approved) leave."""
        LeaveLedger = get_model("LeaveLedger")
        entries = await LeaveLedger.filter(leave_request=record.id).all()
        if entries:
            await LeaveLedger.delete(entries)
