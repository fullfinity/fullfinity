# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import get_current_user_group_identifiers
from fullfinity.engine.context import env_ctx
from datetime import date, datetime


async def _is_approver(record):
    """True if the current user may approve this overtime: an HR Manager (governs all)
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
    """True if the current user is the overtime's own employee, or a trusted
    system/no-user context."""
    env = env_ctx.get()
    uid = env.user_id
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
        required=True,
    )


class Overtime(Model):
    """An overtime claim for extra work in a period — auto-drafted from attendance
    (time worked beyond the schedule) or filed manually, then submitted and approved.
    Only Approved overtime is valued and paid by payroll: hours × the category
    multiplier × the employee's hourly rate."""

    _verbose_name = "Overtime"
    _track = True
    _order_by = ["date DESC", "id DESC"]

    # Freeze an approved/refused claim — only Approved overtime is valued and paid by
    # payroll (hours × multiplier × rate), so hours/category/date can't drift after the
    # figure was approved. Only `state` stays writable (refuse / reset-to-draft flip it
    # on an already-frozen record); computed fields (manager/can_approve) are auto-exempt.
    # Reopen via reset-to-draft. Enforced backend + UI.
    _controlled_edits = [{
        "exclusions": ["state"],
        "condition": "Q(state__in=['Approved', 'Refused'])",
    }]
    _collaborate = True
    _follow_fields = ["employee.work_contact", "manager.work_contact"]

    employee = ManyToOne("Employee", related_name="overtimes", required=True, on_delete="CASCADE", description="Employee", searchable=True)
    date = Date(required=True, default=lambda self: company_today(), description="Date")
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

    async def get_display_name(self):
        # No name of its own — identify by employee and date.
        for record in self:
            await record.fetch_related("employee")
            emp = record.employee.name if record.employee else ""
            date_str = readable_date(record.date) if record.date else ""
            record.display_name = " - ".join(p for p in (emp, date_str) if p) or str(record.id)
    company = ManyToOne(
        "Company",
        related_name="overtimes",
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

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state == "To Approve" and await _is_approver(record)

    @Model.calculate("employee", "employee__manager", "state")
    async def compute_manager(self):
        for record in self:
            # Freeze the approver once the claim is decided: on an Approved/Refused
            # record `manager` is the approver of record. Without this, a later change
            # to the employee's line manager cascades (via the inverse dependency on
            # `employee.manager`) an elevated recompute that re-stores the approver on
            # historical claims — rewriting who approved them, past `_controlled_edits`.
            # While open it keeps tracking the current line manager (routing).
            if record.state in ("Approved", "Refused") and record.manager_id:
                continue
            if record.employee:
                record.manager = record.employee.manager
            else:
                record.manager = None

    # ---- auto-draft from attendance -----------------------------------------

    async def draft_from_attendance(cls, attendance):
        """Create a Draft overtime claim for an attendance's overtime hours, if any.
        Idempotent (one claim per attendance) and never auto-approves — the employee or
        manager reviews it, sets/confirms the category, and submits. Picks the company's
        default category as a starting point."""
        ot_hours = attendance.overtime_hours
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
        d = ci.date() if isinstance(ci, datetime) else date.fromisoformat(str(ci)[:10])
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

    async def sync_from_attendances(cls, attendances):
        """Bring the claims drafted from these attendances in line with their overtime.

        Called whenever attendance changes — a check-out at the terminal, a row typed or
        corrected on the Attendances list, a record deleted beside it. It used to run only
        on the check-out button and the terminal, so overtime recorded by hand never became
        a claim, and a corrected check-out left its claim at the old hours. A claim someone
        has already submitted or decided is theirs: only an untouched DRAFT auto-claim is
        adjusted (or removed when its overtime has gone), and a missing one is drafted."""
        closed = [a for a in attendances if a.check_out]
        if not closed:
            return
        claims = await cls.filter(attendance__in=[a.id for a in closed]).all()
        by_attendance = {c.attendance_id: c for c in claims}
        stale = []
        for att in closed:
            claim = by_attendance.get(att.id)
            if claim is None:
                await cls.draft_from_attendance(att)
                continue
            if claim.state != "Draft" or claim.source != "Attendance":
                continue
            hours = round(att.overtime_hours, 2)
            if hours <= 0:
                stale.append(claim)
            elif round(claim.hours, 2) != hours:
                await cls.update([claim], hours=hours)
        if stale:
            await cls.delete(stale)

    async def discard_drafts_from(cls, attendances):
        """Remove the untouched draft claims auto-drafted from attendances being deleted —
        the hours they claim no longer exist. Submitted or decided claims stay."""
        ids = [a.id for a in attendances if a.id]
        if not ids:
            return
        drafts = await cls.filter(attendance__in=ids, state="Draft", source="Attendance").all()
        if drafts:
            await cls.delete(drafts)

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
