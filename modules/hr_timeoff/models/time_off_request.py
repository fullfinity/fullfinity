# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q
from fullfinity.engine.utils import get_current_user_group_identifiers
from fullfinity.engine.context import env_ctx, elevate_ctx
from fullfinity.engine.locale_format import format_date, reader_locale_tag
from datetime import date, timedelta


def _current_user_id():
    """The signed-in user's id, or None in a system/no-user context (cron, migration, tests)."""
    env = env_ctx.get()
    return env.user_id if env else None


def _as_date(value):
    return date.fromisoformat(value) if isinstance(value, str) else value


def _is_hr():
    """True if the current user is an HR Manager / admin (governs all requests), or a
    trusted system/no-user context (cron, migration, tests)."""
    if not _current_user_id():
        return True
    return bool(get_current_user_group_identifiers() & {"hr_manager", "core_admin"})


async def _is_line_manager(record):
    """True if the current user is the requesting employee's own line manager (the
    relationship recorded on `manager`)."""
    uid = _current_user_id()
    if not uid:
        return True
    await record.fetch_related("manager")
    if not record.manager:
        return False
    await record.manager.fetch_related("user")
    return bool(record.manager.user and record.manager.user.id == uid)


async def _can_govern(record):
    """True if the current user may act on this request at all — HR or the employee's
    line manager. Used for refuse / reset-to-draft, which either approver may do
    regardless of which step the request is currently on."""
    return _is_hr() or await _is_line_manager(record)


async def _is_current_approver(record):
    """True if the current user may approve the request AT ITS CURRENT STEP:
    - `To Approve` (level 1): the line manager, or HR (who governs all).
    - `HR Approval` (level 2): HR only — the manager already signed off at level 1.
    Any other state has no pending approval to grant."""
    if record.state == "To Approve":
        return _is_hr() or await _is_line_manager(record)
    if record.state == "HR Approval":
        return _is_hr()
    return False


async def _is_owner(record):
    """True if the current user is the request's own employee (self-withdraw), or a
    trusted system/no-user context."""
    uid = _current_user_id()
    if not uid:
        return True
    await record.fetch_related("employee")
    if not record.employee:
        return False
    await record.employee.fetch_related("user")
    return bool(record.employee.user and record.employee.user.id == uid)


class TimeOffRequest(Model):
    """A request for personal leave. Duration is computed from the employee's
    WorkSchedule and excludes company holidays (WorkScheduleHoliday); approval posts
    a negative TimeOffLedger entry, and refusing/resetting an approved request removes it."""

    _verbose_name = "Time Off Request"
    _track = True
    _order_by = ["date_from DESC", "id DESC"]

    # Freeze the request the moment it is submitted — from To Approve onward the
    # dates/type/duration are the figure someone is being asked to sign off on, so
    # editing them would silently bypass the approval they were checked against. That
    # covers the two waiting rooms (To Approve, and the HR Approval second step) as well
    # as the settled states. Only `state` stays writable (approve/refuse/reset flip it,
    # and refuse/reset clear the ledger under elevate() — a different model, not this
    # record). Computed fields (duration/manager/can_approve) are auto-exempt.
    # Reopen via reset-to-draft. Enforced backend + UI.
    _controlled_edits = [{
        "exclusions": ["state"],
        # Every state after Draft: once it is out of the requester's hands the approver
        # must approve what they actually reviewed, so a submitted request cannot be
        # edited underneath them. Reset to Draft is the way back in (it is offered in
        # exactly these states) — withdraw, edit, resubmit.
        "condition": "Q(state__in=['To Approve', 'HR Approval', 'Approved', 'Refused'])",
    }]
    _collaborate = True
    _follow_fields = ["employee.work_contact", "manager.work_contact"]

    employee = ManyToOne(
        "Employee",
        related_name="time_off_requests",
        required=True,
        on_delete="CASCADE",
        description="Employee",
        default=lambda self: self._default_employee(),
        searchable=True,
    )
    time_off_type = ManyToOne(
        "TimeOffType",
        related_name="requests",
        required=True,
        on_delete="RESTRICT",
        description="Time Off Type",
        searchable=True,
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
        # Days or hours, per the time off type — the same unit the balance is shown in.
        suffix_field="time_off_type__unit",
    )
    state = Selection(
        # HR Approval is the optional second step (leave type `requires_hr_approval`):
        # after the manager approves, an HR officer must also sign off before the leave
        # is granted. A single-level type goes To Approve → Approved directly.
        choices=["Draft", "To Approve", "HR Approval", "Approved", "Refused"],
        default="Draft",
        description="Status",
    )
    manager = ManyToOne(
        "Employee",
        related_name="time_off_requests_to_approve",
        on_delete="SET NULL",
        store=True,
        calculate="compute_manager",
        description="Approver",
    )
    hr_approver = ManyToOne(
        "Employee",
        related_name="time_off_requests_hr_approved",
        on_delete="SET NULL",
        description="HR Approver",
        hint="The HR officer who granted the second-level approval (for time off types "
        "that require HR sign-off).",
    )
    reason = Text(description="Reason")
    # What the employee has to spend, shown where they ask for it. Every number behind it
    # is otherwise invisible to them: accrual is virtual (never posted) and the ledger is an
    # HR screen, so before this the only place a balance surfaced was the "insufficient
    # balance" refusal at approval.
    available_balance = Float(
        default=0.0,
        store=False,
        calculate="compute_available_balance",
        description="Available Balance",
        hint="The employee's balance of this type on the first day of the request: what "
        "they have earned and been allocated, less time off already approved. This request "
        "is deducted only once it is approved.",
        suffix_field="time_off_type__unit",
    )
    can_approve = Boolean(
        default=False,
        store=False,
        calculate="compute_can_approve",
        description="Can Approve",
    )
    company = ManyToOne(
        "Company",
        related_name="time_off_requests",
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

    async def _default_employee(self):
        """Default the applicant to the current user's own employee record.

        Makes self-service "apply for leave" one step: opening a new request (from
        the calendar quick-create, the New button, anywhere) prefills the employee
        as the logged-in user. A manager filing on someone's behalf just changes it.
        Returns None when the user has no linked employee — the field stays required
        and the form asks for one.
        """
        env = env_ctx.get()
        if not (env and env.user):
            return None
        Employee = get_model("Employee")
        return await Employee.filter(user=env.user.id).first()

    async def create(cls, records):
        await cls._assert_can_file(records)
        return await super().create(records)

    async def _assert_can_file(cls, records):
        """Enforce who a request may be filed FOR: yourself or someone in your org
        subtree (direct/indirect reports); HR/admin file for anyone. Mirrors the
        picker scope (Employee.org_reports_filter), so the dropdown and the save use
        one definition. Skipped under elevate() (imports, migrations, automation)."""
        if elevate_ctx.get():
            return
        Employee = get_model("Employee")
        filter_q = await Employee.org_reports_filter()
        if filter_q is None:
            return  # org-wide (HR / admin)
        for record in records:
            emp = record.get("employee")
            if emp is None:
                continue  # unset → the current-user default applies, always in scope
            emp_id = emp if isinstance(emp, int) else emp.id
            allowed = await Employee.filter(Q(id=emp_id) & filter_q).first()
            if not allowed:
                raise AccessError(
                    "You can only file a time off request for yourself or your reports."
                )

    async def get_display_name(self):
        for record in self:
            await record.fetch_related("employee", "time_off_type")
            emp = record.employee.name if record.employee else ""
            ltype = record.time_off_type.name if record.time_off_type else ""
            label = " - ".join(part for part in (emp, ltype) if part)
            record.display_name = label or str(record.id)

    @Model.calculate("state", "manager")
    async def compute_can_approve(self):
        for record in self:
            record.can_approve = record.state in ("To Approve", "HR Approval") and await _is_current_approver(record)

    @Model.calculate("employee", "time_off_type", "date_from", "state")
    async def compute_available_balance(self):
        rows, targets = [], []
        for record in self:
            if record.employee and record.time_off_type:
                rows.append((record.employee, record.time_off_type,
                             _as_date(record.date_from) or await company_today(record.company_id)))
                targets.append(record)
            else:
                record.available_balance = 0.0
        if rows:
            balances = await get_model("TimeOffType").balances_for(rows)
            for record, balance in zip(targets, balances):
                record.available_balance = balance

    @Model.validate("date_from", "date_to")
    async def _check_dates(self):
        for record in self:
            d_from, d_to = _as_date(record.date_from), _as_date(record.date_to)
            if d_from and d_to and d_to < d_from:
                raise ValidationError(t("The time off can't end before it starts."))

    @Model.calculate("employee", "employee__manager", "state")
    async def compute_manager(self):
        for record in self:
            # Freeze the approver once the request is decided. While the request is
            # still open, `manager` tracks the employee's current line manager (so
            # routing follows the live org chart right up to approval, and reopening
            # via reset-to-draft re-points it at whoever manages them now). But on a
            # decided request that already recorded an approver, keep it: a later
            # manager change (which re-runs this compute via the cross-model dependency
            # cascade on `employee.manager`) must not rewrite who this leave was routed
            # to and decided by. Skipping the assignment leaves the stored value intact
            # — it's already in `_data`, so the strict-compute check doesn't flag it.
            # Frozen from HR Approval onward too: by then the manager has approved
            # (level 1 is decided), so their identity as approver-of-record is fixed.
            if record.state in ("HR Approval", "Approved", "Refused") and record.manager_id:
                continue
            if record.employee:
                record.manager = record.employee.manager
            else:
                record.manager = None

    @Model.calculate("date_from", "date_to", "half_day", "employee", "time_off_type", "company")
    async def compute_duration(self):
        for record in self:
            emp, ltype = record.employee, record.time_off_type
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
            await cls._assert_can_be_granted(record)
            await record.fetch_related("time_off_type")
            if record.time_off_type and not record.time_off_type.requires_approval:
                await cls._approve_one(record)
            else:
                await cls.update([record], state="To Approve")

    @Model.method
    async def action_approve(cls, records):
        for record in records:
            if record.state not in ("Draft", "To Approve", "HR Approval"):
                raise UserError("Only a draft or pending request can be approved.")
            # Draft can be approved directly (an approver short-cutting the submit) — that
            # counts as the manager step; To Approve / HR Approval use the step-specific
            # authority check (HR Approval requires HR, not the line manager).
            if record.state == "Draft":
                authorized = _is_hr() or await _is_line_manager(record)
            else:
                authorized = await _is_current_approver(record)
            if not authorized:
                raise AccessError("Only the employee's manager or HR can approve this request.")
            if record.state == "Draft":
                await cls._assert_can_be_granted(record)
            await cls._advance_approval(record)

    async def _advance_approval(cls, record):
        """Move the request one approval step forward. From the manager step (Draft/To
        Approve) of a leave type that ALSO requires HR sign-off, park it in HR Approval;
        otherwise — a single-level type, or the HR step itself — finalize: post the
        ledger and mark Approved, stamping who granted the HR approval."""
        await record.fetch_related("time_off_type")
        lt = record.time_off_type
        needs_hr = bool(lt and lt.requires_approval and lt.requires_hr_approval)
        if record.state in ("Draft", "To Approve") and needs_hr:
            await cls.update([record], state="HR Approval")
            return
        if record.state == "HR Approval":
            approver = await cls._current_employee()
            if approver:
                # System-recorded audit fact of the authorized HR approval; the record is
                # frozen at HR Approval (_controlled_edits), so stamp it under elevate()
                # exactly as the ledger post below is written.
                with elevate():
                    await record.update(hr_approver=approver.id)
        await cls._approve_one(record)

    async def _current_employee(cls):
        """The Employee record backing the current user (the acting approver), or None
        for a system/no-user context."""
        uid = _current_user_id()
        if not uid:
            return None
        return await get_model("Employee").filter(user=uid).first()

    @Model.method
    async def action_approve_selected(cls, records):
        """Approve the ticked requests this user may approve; say how many were left."""
        ready = [record for record in records if await _is_current_approver(record)]
        if ready:
            await cls.action_approve(ready)
        return cls._selection_result(
            t_plural("Approved {count} request.", "Approved {count} requests.", count=len(ready)),
            len(records) - len(ready),
        )

    @Model.method
    async def action_refuse_selected(cls, records):
        """Refuse the ticked requests this user may approve; say how many were left."""
        ready = [record for record in records if await _is_current_approver(record)]
        if ready:
            await cls.action_refuse(ready)
        return cls._selection_result(
            t_plural("Refused {count} request.", "Refused {count} requests.", count=len(ready)),
            len(records) - len(ready),
        )

    def _selection_result(cls, done_message, skipped):
        parts = [done_message]
        if skipped:
            parts.append(t_plural(
                "{count} was skipped because it is not waiting for your approval.",
                "{count} were skipped because they are not waiting for your approval.",
                count=skipped,
            ))
        return {"type": "notify", "color": "orange" if skipped else "green", "message": " ".join(parts)}

    @Model.method
    async def action_refuse(cls, records):
        for record in records:
            if not (await _can_govern(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can refuse this request.")
            await cls._clear_ledger_entries(record)
        await cls.update(records, state="Refused")

    @Model.method
    async def action_reset_to_draft(cls, records):
        for record in records:
            if not (await _can_govern(record) or await _is_owner(record)):
                raise AccessError("Only the employee, their manager, or HR can reset this request.")
            await cls._clear_ledger_entries(record)
            # Reopening clears the second-level stamp so a fresh cycle re-records it; the
            # record is frozen in its current state, so clear under elevate() (same as the
            # ledger clear) before flipping back to Draft.
            if record.hr_approver_id:
                with elevate():
                    await record.update(hr_approver=None)
        await cls.update(records, state="Draft")

    async def _assert_can_be_granted(cls, record):
        """Refuse, at SUBMIT, what approval would refuse anyway — so the employee, who can fix
        it, hears about it, instead of their manager days later:

        - a request that counts no working time (a weekend, a holiday);
        - one that overlaps time off the employee has already asked for or been given —
          approving both would deduct the same days twice;
        - one that overdraws a balance that may not go negative.

        Approval re-checks the balance (it may have changed since)."""
        await record.fetch_related("time_off_type", "employee")
        if not record.duration:
            raise UserError(t(
                "These dates contain no working time for {employee} — weekends and company "
                "holidays aren't counted. Choose dates that include a working day.",
                employee=record.employee.name,
            ))
        clash = await cls.filter(
            Q(employee=record.employee.id)
            & Q(state__in=["To Approve", "HR Approval", "Approved"])
            & Q(date_from__lte=record.date_to)
            & Q(date_to__gte=record.date_from)
            & ~Q(id=record.id)
        ).order_by("date_from ASC").first()
        if clash:
            locale = reader_locale_tag()
            raise UserError(t(
                "{employee} already has time off from {date_from} to {date_to}, which overlaps "
                "these dates. Change the dates, or reset that request to draft first.",
                employee=record.employee.name,
                date_from=format_date(_as_date(clash.date_from), locale),
                date_to=format_date(_as_date(clash.date_to), locale),
            ))
        await cls._assert_balance(record)

    async def _assert_balance(cls, record):
        """Earned-only: the balance available as of the leave's start date (GCC practice)
        must cover the request, unless the type allows a negative balance."""
        await record.fetch_related("time_off_type", "employee")
        if record.time_off_type.allow_negative:
            return
        balance = await record.time_off_type.balance_for(record.employee, as_of=record.date_from)
        if balance - record.duration < 0:
            raise UserError(
                t(
                    "Insufficient {time_off_type} balance: {balance} available, "
                    "{duration} requested.",
                    time_off_type=record.time_off_type.name,
                    balance=balance,
                    duration=record.duration,
                )
            )

    async def _approve_one(cls, record):
        """Post the negative ledger entry and mark approved (guarding balance)."""
        TimeOffLedger = get_model("TimeOffLedger")
        await record.fetch_related("time_off_type", "employee")
        if not record.duration:
            raise UserError("This request has no duration to approve.")
        await cls._assert_balance(record)
        # The leave ledger is the balance system-of-record; posting to it is a
        # bookkeeping step of the already-authorized approval, not a user-permissioned
        # write. A self-service employee (hr_user) driving a no-approval leave type — or
        # a relationship line-manager who is only hr_user — has read-only on TimeOffLedger.
        with elevate():
            await TimeOffLedger.create(
                employee=record.employee.id,
                time_off_type=record.time_off_type.id,
                date=record.date_from,
                quantity=-abs(record.duration),
                source="Request",
                time_off_request=record.id,
                company=record.company_id,
            )
        await cls.update([record], state="Approved")

    async def _clear_ledger_entries(cls, record):
        """Remove a request's ledger entries when it leaves the Approved state,
        so the balance reflects only live (approved) leave."""
        TimeOffLedger = get_model("TimeOffLedger")
        entries = await TimeOffLedger.filter(time_off_request=record.id).all()
        if entries:
            # System bookkeeping (see _approve_one): clearing ledger entries when a
            # request leaves Approved is a consequence of the authorized action; the
            # owner (hr_user) can refuse/reset their own request but can't delete ledger rows.
            with elevate():
                await TimeOffLedger.delete(entries)
