# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import (
    format_date_value,
    get_contact_language_settings,
    get_language_locale,
)
from datetime import datetime, date as _date, timedelta


def _hour_dt(d, hour_float):
    """A date + a 24h decimal hour (e.g. 15.5 = 3:30 PM) → naive datetime."""
    hh = int(hour_float)
    mm = int(round((hour_float - hh) * 60))
    return datetime(d.year, d.month, d.day, hh, mm)


class WorkShift(Model):
    """A scheduled work shift placed on the scheduling board — one bar on the Gantt.

    A shift is a block of time (``start_datetime`` → ``end_datetime``) optionally
    assigned to an ``employee`` and a ``role``. An **open shift** is one with no
    employee yet: it lands in the board's Open Shifts row for a planner to fill.

    The board shades every employee row's non-working time — the complement of their
    Work Schedule plus any approved leave and declared (approved) unavailability — via
    :meth:`gantt_nonworking`, so a shift dropped where it can't be worked reads as a
    clash at a glance. ``has_conflict`` additionally flags double-bookings (two
    overlapping shifts on one employee) and shifts landing on leave or unavailability.

    An open shift can be filled two ways: the planner assigns it directly, or employees
    **bid** on it (:meth:`action_bid`) and the planner accepts one bid (which assigns
    the shift and declines the rest). A bid is only accepted from someone who can
    actually work the shift.
    """

    _verbose_name = "Shift"
    # Publishing makes a shift visible to its employee; it does not settle it. A published
    # shift keeps being reassigned and moved — an accepted bid, an approved swap, the planner
    # on the board — and there is no unpublish step to go back through. Nothing locks.
    _controlled_edits = []
    _name_field = "name"
    _track = True
    _order_by = ["start_datetime ASC"]
    _collaborate = True
    _follow_fields = ["employee.work_contact"]

    name = Char(
        max_length=255,
        description="Shift",
        calculate="compute_name",
        store=True,
    )
    employee = ManyToOne(
        "Employee",
        related_name="work_shifts",
        on_delete="SET NULL",
        description="Employee",
        hint="Leave blank for an open (unassigned) shift — it waits in the board's Open Shifts row.",
    )
    role = ManyToOne(
        "ShiftRole",
        related_name="shifts",
        on_delete="SET NULL",
        description="Role",
        # The template's default role when the shift has none (compute_from_template).
        calculate="compute_from_template",
        store=True,
        readonly=False,
    )
    template = ManyToOne(
        "ShiftTemplate",
        related_name="shifts",
        on_delete="SET NULL",
        description="Shift",
        hint="Pick a reusable shift to fill the start and end times automatically.",
    )
    department = ManyToOne(
        "Department",
        related_name="work_shifts",
        on_delete="SET NULL",
        description="Department",
    )
    # A template fills the times (on the shift's own day); otherwise they are what was given.
    start_datetime = Datetime(
        required=True, description="Start",
        calculate="compute_from_template", store=True, readonly=False,
    )
    end_datetime = Datetime(
        required=True, description="End",
        calculate="compute_from_template", store=True, readonly=False,
    )
    allocated_hours = Float(
        default=0.0,
        description="Hours",
        calculate="compute_hours",
        store=True,
        hint="Shift length in hours, from start to end.",
    )
    state = Selection(
        choices=["Draft", "Published"],
        default="Draft",
        description="Status",
        hint="A published shift is visible to the assigned employee; drafts are the planner's working copy.",
    )
    color = Char(
        max_length=16,
        description="Color",
        calculate="compute_color",
        store=True,
    )
    has_conflict = Boolean(
        default=False,
        description="Conflict",
        calculate="compute_conflict",
        track=True,
        store=True,
        hint="The employee is on approved time off or declared unavailable, or already has "
        "an overlapping shift, during this time.",
    )
    # Placed through _place_bid / _offer_swap, which check leave, unavailability and
    # double-booking — a row added on the shift form would skip all three.
    bids = OneToMany("ShiftBid", related_name="shift", description="Bids", readonly=True)
    bid_count = Integer(
        default=0,
        description="Bids",
        aggregate=Count("bids", filter=Q(state="Applied")),
        store=True,
        hint="Number of employees currently bidding to work this open shift.",
    )
    swaps = OneToMany("ShiftSwap", related_name="shift", description="Swaps", readonly=True)
    notes = Text(description="Notes")
    company = ManyToOne(
        "Company",
        related_name="work_shifts",
        on_delete="CASCADE",
        required=True,
        default=lambda self: get_user_company(self),
        description="Company",
    )

    # ------------------------------------------------------------------ computed
    @Model.calculate("employee", "role", "start_datetime")
    async def compute_name(self):
        for record in self:
            who = record.employee.name if record.employee else "Open"
            what = record.role.name if record.role else "Shift"
            # STORED (pickers search it), so it carries no date or time: one saved string
            # would show every reader the saver's weekday names and clock. The start is the
            # shift's own field, which every view formats for whoever is looking.
            record.name = f"{what} — {who}"

    @Model.calculate("start_datetime", "end_datetime")
    async def compute_hours(self):
        for record in self:
            if record.start_datetime and record.end_datetime and record.end_datetime > record.start_datetime:
                record.allocated_hours = round(
                    (record.end_datetime - record.start_datetime).total_seconds() / 3600.0, 2
                )
            else:
                record.allocated_hours = 0.0

    @Model.calculate("role", "template", "state")
    async def compute_color(self):
        for record in self:
            if record.role and record.role.color:
                record.color = record.role.color
            elif record.template and record.template.color:
                record.color = record.template.color
            else:
                # A published-but-unroled shift is solid; a draft is muted grey.
                record.color = "#4C6EF5" if record.state == "Published" else "#ADB5BD"

    @Model.calculate("template")
    async def compute_from_template(self):
        """Picking a shift template fills the start/end times (keeping the shift's day) and,
        if the shift has no role yet, adopts the template's default role — on a shift made
        through the API or a planning tool as much as on the form. Times or a role given
        with the template stand."""
        await self.fetch_related("template", "template__role")
        for record in self:
            template = record.template
            if not template:
                record.start_datetime = record.start_datetime
                record.end_datetime = record.end_datetime
                record.role = record.role
                continue
            base_date = await company_date(record.start_datetime or utc_now(), record.company_id)
            start = _hour_dt(base_date, template.start_time)
            end = _hour_dt(base_date, template.end_time)
            if end <= start:
                end = end + timedelta(days=1)  # overnight
            record.start_datetime = start
            record.end_datetime = end
            record.role = record.role or template.role

    @Model.calculate("employee", "start_datetime", "end_datetime")
    async def compute_conflict(self):
        WorkShift = get_model("WorkShift")
        for record in self:
            record.has_conflict = await WorkShift._conflict_for(record)

    async def _would_conflict(cls, employee_id, start_dt, end_dt, exclude_shift_id=None):
        """Would assigning ``employee_id`` to a shift spanning ``[start_dt, end_dt)``
        clash? True if the employee is on approved leave over those days, has declared
        (approved) unavailability overlapping, or already holds another shift overlapping
        in time (``exclude_shift_id`` skips the shift itself). The single definition used
        by the ``has_conflict`` compute AND the bid guard, so the board flag and the "you
        can't bid on this" check never disagree."""
        if not (employee_id and start_dt and end_dt):
            return False
        TimeOffRequest = get_model("TimeOffRequest")
        if await TimeOffRequest.filter(
            Q(employee=employee_id)
            & Q(state="Approved")
            & Q(date_from__lte=end_dt.date())
            & Q(date_to__gte=start_dt.date())
        ).count():
            return True
        EmployeeAvailability = get_model("EmployeeAvailability")
        if await EmployeeAvailability._overlaps(employee_id, start_dt, end_dt):
            return True
        others = cls.filter(
            Q(employee=employee_id)
            & Q(start_datetime__lt=end_dt)
            & Q(end_datetime__gt=start_dt)
        )
        if exclude_shift_id:
            others = others.filter(~Q(id=exclude_shift_id))
        return bool(await others.count())

    async def _conflict_for(cls, record):
        """``has_conflict`` for an existing shift record (excludes itself from the
        overlap check). Delegates to :meth:`_would_conflict`."""
        return await cls._would_conflict(
            record.employee_id, record.start_datetime, record.end_datetime,
            exclude_shift_id=record.id,
        )

    async def _resync_conflicts(cls, employee_ids):
        """Recompute ``has_conflict`` for every shift of the given employees. A shift
        that is created, moved, reassigned or deleted changes whether its *counterparts*
        clash — not just itself — so the stored flag on both sides must be refreshed
        (the ``has_conflict`` compute only re-fires on its own record's field changes)."""
        employee_ids = [e for e in set(employee_ids) if e]
        if not employee_ids:
            return
        # A derived flag kept true on the caller's behalf: approving time off is an HR
        # decision, and whoever makes it need not be able to read the schedule for the
        # shifts it covers to be re-flagged.
        with elevate():
            shifts = await cls.filter(Q(employee__id__in=employee_ids)).all()
            flag, clear = [], []
            for s in shifts:
                now = await cls._conflict_for(s)
                if now and not s.has_conflict:
                    flag.append(s)
                elif not now and s.has_conflict:
                    clear.append(s)
            # Guarded by ctx so these writes don't recurse back into resync.
            if flag:
                await cls.update(flag, ctx={"_conflict_resync": True}, has_conflict=True)
            if clear:
                await cls.update(clear, ctx={"_conflict_resync": True}, has_conflict=False)

    # ------------------------------------------------------------------ lifecycle
    async def create(cls, records):
        Configuration = get_model("Configuration")
        for record in records:
            emp_val = record.get("employee")
            # Default the department from the assigned employee when not given.
            # `emp_val` may be an id (API) or a resolved record (demo/seed loader).
            if not record.get("department") and emp_val is not None:
                emp_id = emp_val if isinstance(emp_val, int) else emp_val.id
                Employee = get_model("Employee")
                emp = await Employee.filter(id=emp_id).first()
                if emp and emp.department_id:
                    record["department"] = emp.department_id
            # Enforce the "open shifts" toggle: when disabled, every shift needs an assignee.
            if not emp_val:
                cid = record.get("company")
                cid = cid if (cid is None or isinstance(cid, int)) else cid.id
                allow_open = await Configuration.get_config("scheduling_open_shifts", cid)
                if allow_open is False:
                    raise ValidationError(
                        "Open (unassigned) shifts are disabled — assign an employee, "
                        "or enable open shifts in Scheduling Setup."
                    )
        result = await super().create(records)
        await cls._resync_conflicts([r.employee_id for r in result])
        return result

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        resyncing = bool(records) and records[0].ctx.get("_conflict_resync")
        if not resyncing:
            emp_ids = [r.employee_id for r in records]
            if vals.get("employee"):
                ev = vals["employee"]
                emp_ids.append(ev if isinstance(ev, int) else ev.id)
            await cls._resync_conflicts(emp_ids)
        return result

    async def delete(cls, records):
        # Capture the affected employees before the rows go away, then refresh their
        # remaining shifts (a deleted shift can un-clash its counterpart).
        emp_ids = [r.employee_id for r in records]
        result = await super().delete(records)
        await cls._resync_conflicts(emp_ids)
        return result

    # ------------------------------------------------------------------ bidding
    async def _current_employee(cls):
        env = env_ctx.get()
        if not (env and env.user_id):
            return None
        return await get_model("Employee").filter(user=env.user_id).first()

    @Model.method
    async def action_bid(cls, records):
        """Place a bid, as the current user's employee, on the selected open shift(s).
        The employee-facing "Bid" button routes here."""
        for record in records:
            await cls._place_bid(record)

    async def _place_bid(cls, record, note=None):
        Configuration = get_model("Configuration")
        if await Configuration.get_config("scheduling_bidding", record.company_id) is False:
            raise UserError("Shift bidding is turned off in Scheduling Setup.")
        if record.employee_id:
            raise UserError("This shift is already assigned — it isn't open for bids.")
        if record.state != "Published":
            raise UserError("You can only bid on a published open shift.")
        me = await cls._current_employee()
        if not me:
            raise UserError("Your login isn't linked to an employee record, so you can't bid.")
        Bid = get_model("ShiftBid")
        if await Bid.filter(
            Q(shift=record.id) & Q(employee=me.id) & Q(state__in=["Applied", "Accepted"])
        ).count():
            raise UserError("You've already bid on this shift.")
        if await cls._would_conflict(me.id, record.start_datetime, record.end_datetime):
            raise UserError(
                "You can't bid on this shift — it clashes with your time off, your declared "
                "unavailability, or another shift you're already on."
            )
        await Bid.create(shift=record, employee=me, note=note)

    # ------------------------------------------------------------------ board data
    async def _company_scope(cls):
        """The company ids whose data the current view shows (the multi-company
        checkbox selection). None means 'no restriction' (fall back to all)."""
        env = env_ctx.get()
        return (env.active_company_ids if env else None) or None

    @Model.client_callable
    async def scheduler_board(
        cls, group_by="employee", date_from=None, date_to=None,
        section_by=None, section_candidates=None,
    ):
        """Everything the week Schedule board needs, pivoted on the chosen **axis**.

        The board is a matrix — rows are a *dimension*, cells hold shifts — not a record
        list, which is why it's a computed view: a plain record view can't show a row for
        a resource that has no shifts. ``group_by`` names a relational field on the shift
        (``employee``, ``role``, ``department``, ``template`` — whichever the view's arch
        declares as an axis). The rows are then **every record of that field's related
        model** (so unscheduled resources still appear), and each shift is tagged with its
        value on that axis (``row_id``); ``row_id = null`` is the **Open** bucket. Shifts
        with no start (``unscheduled``) are returned separately for the backlog tray.

        ``section_by`` groups those rows one level up — it names a field on the ROW's own
        model (not on the shift), so an Employee axis can be sectioned by Department, Job
        Position, Schedule or Location. Which of those are available depends on the row
        model, so the board sends the leaf of every axis it offers as
        ``section_candidates`` and gets back the ones that actually resolve
        (``section_options``); it never has to hardcode a per-axis list.

        Runs as the current user, so record rules decide which shifts are visible. Called
        via the data-method path with no ids.
        """
        d0 = _date.fromisoformat(str(date_from)[:10]) if date_from else await company_today()
        d1 = _date.fromisoformat(str(date_to)[:10]) if date_to else d0 + timedelta(days=7)
        days = [(d0 + timedelta(days=i)).isoformat() for i in range((d1 - d0).days)]
        cids = await cls._company_scope()

        # --- Resolve the axis. It may be a direct field on the shift OR a PATH one/more
        # hops away, joined with the ORM's `__` traversal convention (e.g.
        # employee__job_position, employee__work_schedule). The LEAF decides the row
        # dimension: a relation → all its records; a Selection → its choices; a scalar →
        # the distinct values. Falls back to employee if invalid. ---
        segments = str(group_by).split("__")
        owner = cls
        leaf = None
        ok = True
        for seg in segments[:-1]:
            f = owner._fields.get(seg)
            if not isinstance(f, ManyToOne):
                ok = False
                break
            owner = get_model(f.related_model)
        if ok:
            leaf = owner._fields.get(segments[-1])
        if leaf is None:
            group_by, segments, owner, leaf = "employee", ["employee"], cls, cls._fields.get("employee")

        section_options, section_field, Dimension = [], None, None
        if isinstance(leaf, ManyToOne):
            Dimension = get_model(leaf.related_model)
            # A section is a field on the ROW's model. The board offers the leaf of each
            # axis it knows; whichever of those exist here are the ones it can section by.
            for cand in {str(c).split("__")[-1] for c in (section_candidates or [])}:
                if cand != segments[-1] and isinstance(
                    Dimension._fields.get(cand), (ManyToOne, Selection, Char)
                ):
                    section_options.append(cand)
            section_options.sort()
            if section_by and str(section_by).split("__")[-1] in section_options:
                section_field = str(section_by).split("__")[-1]
            dim_q = Q()
            if "active" in Dimension._fields:
                dim_q = dim_q & Q(active=True)
            if cids and "company" in Dimension._fields:
                dim_q = dim_q & (Q(company__id__in=cids) | Q(company__isnull=True))
            dim_records = await Dimension.filter(dim_q).order_by("name ASC").all()
            has_image = "image" in Dimension._fields
            rows = [{"id": r.id, "label": r.name, "image": (r.image if has_image else None)} for r in dim_records]
            if section_field:
                # The field name is a runtime choice, so read it through values() — the
                # documented accessor for a dynamic name — the same way the axis walk does.
                sec_of = {
                    v["id"]: v.get(section_field)
                    for v in await Dimension.filter(dim_q).values("id", section_field).all()
                }
                sec_labels = {}
                sec_def = Dimension._fields[section_field]
                if isinstance(sec_def, ManyToOne):
                    SecModel = get_model(sec_def.related_model)
                    ids = {v for v in sec_of.values() if v}
                    if ids:
                        sec_labels = {x.id: x.name for x in await SecModel.filter(Q(id__in=list(ids))).all()}
                for row in rows:
                    val = sec_of.get(row["id"]) or None
                    row["section_id"] = val
                    row["section_label"] = sec_labels.get(val, val) if val else None
        elif isinstance(leaf, Selection):
            rows = [{"id": c, "label": c, "image": None} for c in (leaf.choices or [])]
        else:  # scalar leaf → distinct values present on the owner model
            own_q = Q()
            if "active" in owner._fields:
                own_q = own_q & Q(active=True)
            if cids and "company" in owner._fields:
                own_q = own_q & (Q(company__id__in=cids) | Q(company__isnull=True))
            seen = {r.get(segments[-1]) for r in await owner.filter(own_q).values("id", segments[-1]).all()}
            rows = [{"id": v, "label": v, "image": None} for v in sorted(x for x in seen if x)]

        start_dt = datetime.combine(d0, datetime.min.time())
        end_dt = datetime.combine(d1, datetime.min.time())
        # OVERLAP, not "starts inside": a night shift that began the evening before the
        # board's first day still runs into that first column, and the board draws the
        # part of it that falls on each day. Filtering on the start alone left that first
        # morning looking free when it was already covered.
        win_q = Q(start_datetime__lt=end_dt) & Q(end_datetime__gt=start_dt)
        if cids:
            win_q = win_q & Q(company__id__in=cids)
        shifts = await cls.filter(win_q).prefetch_related("role", "employee").order_by("start_datetime ASC").all()

        # Walk the path hop-by-hop with values() (stored FK per hop — no dynamic attr
        # access) to map each shift to its leaf value (its row key). None → the Open row.
        async def resolve_axis(shift_ids):
            trace = {sid: sid for sid in shift_ids}
            cur_model, cur_ids = cls, list(shift_ids)
            for i, seg in enumerate(segments):
                vrows = await cur_model.filter(Q(id__in=list({c for c in cur_ids if c is not None}))).values("id", seg).all() if cur_ids else []
                step = {r["id"]: r.get(seg) for r in vrows}
                trace = {sid: (step.get(cid) if cid is not None else None) for sid, cid in trace.items()}
                if i < len(segments) - 1:
                    cur_model = get_model(cur_model._fields[seg].related_model)
                    cur_ids = list(trace.values())
            return trace

        def dump(s, row_id):
            return {
                "id": s.id,
                "row_id": row_id,
                "role": s.role.name if s.role else None,
                "role_id": s.role_id,
                "color": s.color,
                "start": s.start_datetime.isoformat() if s.start_datetime else None,
                "end": s.end_datetime.isoformat() if s.end_datetime else None,
                "date": s.start_datetime.date().isoformat() if s.start_datetime else None,
                "hours": s.allocated_hours,
                "state": s.state,
                "has_conflict": s.has_conflict,
                "name": s.name,
                # Who it is stays on the chip when the rows are NOT people — grouped by
                # role or location, "who is on this" is the thing you came to read.
                "employee": s.employee.name if s.employee else None,
                "has_notes": bool(s.notes),
                "bids": s.bid_count,
            }

        # Unscheduled backlog: shifts with no start time (drag onto the board to place).
        unscheduled_q = Q(start_datetime__isnull=True)
        if cids:
            unscheduled_q = unscheduled_q & Q(company__id__in=cids)
        unscheduled = await cls.filter(unscheduled_q).prefetch_related("role", "employee").all()

        axis_of = await resolve_axis([s.id for s in shifts] + [s.id for s in unscheduled])

        # Availability shading only makes sense when the rows are people.
        availability, capacity = (
            await cls.availability_and_capacity(days[0] if days else None, d1.isoformat())
            if group_by == "employee" else ({}, {})
        )

        return {
            "axis": group_by,
            "section": section_field,
            "section_options": section_options,
            "capacity": {str(k): v for k, v in capacity.items()},
            # A direct field can be set by dragging a card between rows; a path (`__`)
            # axis is view-only grouping (you can't set employee__job_position on a shift).
            "settable": "__" not in group_by,
            "days": days,
            "rows": rows,
            "shifts": [dump(s, axis_of.get(s.id)) for s in shifts],
            "unscheduled": [dump(s, axis_of.get(s.id)) for s in unscheduled],
            "availability": {str(k): v for k, v in availability.items()},
        }

    @Model.client_callable
    async def quick_create(cls, employee_id=None, date=None, start_hour=9.0, end_hour=17.0, role_id=None):
        """Create one shift from the grid's quick-add popover. ``date`` is ISO;
        ``start_hour``/``end_hour`` are 24h decimals. ``employee_id`` None → open shift."""
        if not date:
            raise UserError("A date is required to add a shift.")
        d = _date.fromisoformat(str(date)[:10])
        start = _hour_dt(d, float(start_hour))
        end = _hour_dt(d, float(end_hour))
        if end <= start:
            end = end + timedelta(days=1)  # overnight shift
        created = await cls.create([{
            "employee": employee_id or None,
            "role": role_id or None,
            "start_datetime": start,
            "end_datetime": end,
        }])
        return {"id": created[0].id}

    @Model.client_callable
    async def publish_week(cls, date_from=None, date_to=None):
        """Publish every Draft shift in the window (the whole visible week at once)."""
        cids = await cls._company_scope()
        start_dt = datetime.combine(_date.fromisoformat(str(date_from)[:10]), datetime.min.time())
        end_dt = datetime.combine(_date.fromisoformat(str(date_to)[:10]), datetime.min.time())
        q = Q(state="Draft") & Q(start_datetime__gte=start_dt) & Q(start_datetime__lt=end_dt)
        if cids:
            q = q & Q(company__id__in=cids)
        drafts = await cls.filter(q).all()
        if drafts:
            await cls.update(drafts, state="Published")
            await cls._notify_published(drafts)
        return {"count": len(drafts)}

    async def _notify_published(cls, shifts):
        """Tell each scheduled employee, in-app, that their shifts are now live — one
        message per employee summarising how many and when. Gated on the per-company
        'Notify on Publish' setting; silently no-ops for open shifts, employees with no
        contact, or a planner whose login has no contact to author from."""
        Configuration = get_model("Configuration")
        Message = get_model("Message")
        env = env_ctx.get()
        author = None
        if env and env.user_id:
            user = env.user or await get_model("User").filter(id=env.user_id).first()
            if user:
                await user.fetch_related("contact")
                author = user.contact
        if not (author and author.email):
            return  # can't author a message without a from-contact

        # Group the just-published shifts by assigned employee.
        by_emp = {}
        for s in shifts:
            if s.employee_id:
                by_emp.setdefault(s.employee_id, []).append(s)
        if not by_emp:
            return

        Employee = get_model("Employee")
        emps = {e.id: e for e in await Employee.filter(id__in=list(by_emp)).prefetch_related("work_contact").all()}
        for emp_id, emp_shifts in by_emp.items():
            emp = emps.get(emp_id)
            if not emp or not emp.work_contact_id:
                continue
            if await Configuration.get_config("scheduling_notify_on_publish", emp_shifts[0].company_id) is False:
                continue
            subject, body = await cls.publish_notice(emp.work_contact_id, emp_shifts)
            await Message.create_message(
                body=body,
                subject=subject,
                author=author,
                message_type="Note",
                model="Employee",
                document=emp_id,
                contacts=[[emp.work_contact_id]],
                attachments=[],
                send=True,
                # A system notice ("your schedule was published"), not someone writing.
                layout="Branded",
            )

    async def publish_notice(cls, contact_id, shifts):
        """The subject and body of the "your schedule was published" message, composed for
        the CONTACT who will read it — not for the planner who pressed Publish.

        The employee's own language and date format decide both the wording and the dates,
        resolved the way every reader-facing document resolves them. `language_ctx` outranks
        the logged-in user, so the sentence and the dates inside it can never end up in two
        different languages. Dates used to go out as `2026-03-02` regardless of who read
        them: an ISO timestamp is not a date format, it just looks like one to whoever
        wrote it.
        """
        env = env_ctx.get()
        ordered = sorted(shifts, key=lambda s: s.start_datetime or datetime.max)
        date_format, language_id = await get_contact_language_settings(env, contact_id)
        code, _direction = await get_language_locale(env, language_id=language_id)
        fmt = date_format or "MM/DD/YYYY"
        token = language_ctx.set(code)
        try:
            first = format_date_value(ordered[0].start_datetime, fmt, locale=code)
            last = format_date_value(ordered[-1].start_datetime, fmt, locale=code)
            # A range is punctuation as much as text — the translator picks the separator,
            # and under a right-to-left script the two ends swap.
            span = first if first == last else t("{start} – {end}", start=first, end=last)
            return (
                t("Schedule published"),
                t_plural(
                    "Your schedule was published: {count} shift for {span}.",
                    "Your schedule was published: {count} shifts for {span}.",
                    count=len(ordered), span=span,
                ),
            )
        finally:
            language_ctx.reset(token)

    @Model.method
    async def action_repeat(cls, records):
        """Clone each shift forward one week at a time up to the company's repeat horizon,
        as new Draft shifts. Idempotent: a week already holding an identical shift (same
        employee, weekday, and times) is skipped, so re-running never doubles up."""
        Configuration = get_model("Configuration")
        made = 0
        for s in records:
            if not s.start_datetime or not s.end_datetime:
                raise UserError("A shift needs a start and end time before it can repeat.")
            weeks = await Configuration.get_config("scheduling_recurrence_weeks", s.company_id) or 8
            weeks = max(1, int(weeks))
            vals = []
            for w in range(1, weeks + 1):
                offset = timedelta(weeks=w)
                new_start = s.start_datetime + offset
                new_end = s.end_datetime + offset
                emp_q = Q(employee=s.employee_id) if s.employee_id else Q(employee__isnull=True)
                clash = await cls.filter(
                    emp_q & Q(start_datetime=new_start) & Q(end_datetime=new_end) & Q(company=s.company_id)
                ).count()
                if clash:
                    continue
                vals.append({
                    "employee": s.employee_id,
                    "role": s.role_id,
                    "department": s.department_id,
                    "template": s.template_id,
                    "start_datetime": new_start,
                    "end_datetime": new_end,
                    "state": "Draft",
                    "notes": s.notes,
                    "company": s.company_id,
                })
            if vals:
                await cls.create(vals)
                made += len(vals)
        return {"count": made}

    @Model.method
    async def action_offer_swap(cls, records):
        """Offer the selected published shift(s) up for a colleague to take over — the
        assigned employee is putting their shift on the swap board. Routes to the same
        flow the shift form's 'Offer for swap' button uses."""
        for record in records:
            await cls._offer_swap(record)

    async def _offer_swap(cls, record, note=None):
        Configuration = get_model("Configuration")
        if await Configuration.get_config("scheduling_swaps", record.company_id) is False:
            raise UserError("Shift swaps are turned off in Scheduling Setup.")
        if not record.employee_id:
            raise UserError("An open shift has no one to swap — bid on it instead.")
        if record.state != "Published":
            raise UserError("Only a published shift can be offered for swap.")
        me = await cls._current_employee()
        if not me:
            raise UserError("Your login isn't linked to an employee record, so you can't offer a swap.")
        if me.id != record.employee_id:
            raise UserError("You can only offer your own shift for swap.")
        Swap = get_model("ShiftSwap")
        if await Swap.filter(Q(shift=record.id) & Q(state__in=["Offered", "Claimed"])).count():
            raise UserError("This shift is already on the swap board.")
        await Swap.create([{"shift": record.id, "offered_by": me.id, "note": note, "company": record.company_id}])

    @Model.client_callable
    async def copy_week(cls, source_from=None, target_from=None):
        """Duplicate every shift from the source week into the target week (offset by
        the day gap), as new Draft shifts. The 'copy last week' button."""
        cids = await cls._company_scope()
        s0 = _date.fromisoformat(str(source_from)[:10])
        t0 = _date.fromisoformat(str(target_from)[:10])
        offset = timedelta(days=(t0 - s0).days)
        start_dt = datetime.combine(s0, datetime.min.time())
        end_dt = datetime.combine(s0 + timedelta(days=7), datetime.min.time())
        q = Q(start_datetime__gte=start_dt) & Q(start_datetime__lt=end_dt)
        if cids:
            q = q & Q(company__id__in=cids)
        src = await cls.filter(q).all()
        vals = [{
            "employee": s.employee_id,
            "role": s.role_id,
            "department": s.department_id,
            "start_datetime": s.start_datetime + offset,
            "end_datetime": s.end_datetime + offset,
            "state": "Draft",
            "notes": s.notes,
        } for s in src]
        if vals:
            await cls.create(vals)
        return {"count": len(vals)}

    @Model.client_callable
    @Model.method
    async def duplicate_shift(cls, records, target_date=None):
        """Duplicate the selected shift(s) as new Draft shifts — onto ``target_date``
        if given, else the next day. The card's 'duplicate' action / drag-copy."""
        out = []
        for s in records:
            if target_date:
                delta = _date.fromisoformat(str(target_date)[:10]) - s.start_datetime.date()
            else:
                delta = timedelta(days=1)
            dup = await cls.create([{
                "employee": s.employee_id,
                "role": s.role_id,
                "department": s.department_id,
                "start_datetime": s.start_datetime + delta,
                "end_datetime": s.end_datetime + delta,
                "state": "Draft",
            }])
            out.append(dup[0].id)
        return {"ids": out}

    async def unavailability_map(cls, date_from=None, date_to=None):
        """Per-employee non-working time over ``[date_from, date_to)`` for the grid's
        cell shading. See :meth:`availability_and_capacity` — this is its first half."""
        bands, _capacity = await cls.availability_and_capacity(date_from, date_to)
        return bands

    async def availability_and_capacity(cls, date_from=None, date_to=None):
        """Per-employee non-working time AND the working hours it leaves, over
        ``[date_from, date_to)``.

        Returns ``({employee_id: [[iso_start, iso_end], ...]}, {employee_id: hours})``.
        The bands are, for each active employee, the complement of their Work Schedule's
        working intervals (off-hours + applicable holidays, via the shared core
        algorithm) merged with any **approved leave** and **declared (approved)
        unavailability**. Employees with none of these are omitted from the bands map
        (treated as fully available).

        Capacity is the window minus those bands — so it is the SAME answer the shading
        gives, not a second calculation that could disagree with it: an employee on
        approved leave all week shows no capacity, exactly as their row shows no
        available time. An employee with no Work Schedule has no capacity to state (not
        "unlimited"), so they are omitted rather than credited with the whole window.
        """
        if not date_from or not date_to:
            return {}, {}

        Employee = get_model("Employee")
        TimeOffRequest = get_model("TimeOffRequest")
        WorkSchedule = get_model("WorkSchedule")
        EmployeeAvailability = get_model("EmployeeAvailability")

        d0 = _date.fromisoformat(str(date_from)[:10])
        d1 = _date.fromisoformat(str(date_to)[:10])
        cids = await cls._company_scope()
        emp_q = Q(active=True)
        if cids:
            emp_q = emp_q & Q(company__id__in=cids)
        result = {}
        capacity = {}
        window_hours = max(0.0, (d1 - d0).days * 24.0)

        employees = await Employee.filter(emp_q).prefetch_related("work_schedule", "company").all()
        emp_ids = [e.id for e in employees]

        # Every read below covers ALL employees at once — the board asks for every row on
        # each load, so a per-employee query here grows the cost of every click with
        # headcount. Schedules are shared by many employees, so each (schedule, company)
        # pair's off-hours are computed once.
        schedule_bands = {}
        leave_bands = {}
        if emp_ids:
            for lv in await TimeOffRequest.filter(
                Q(employee__in=emp_ids)
                & Q(state="Approved")
                & Q(date_from__lt=d1)
                & Q(date_to__gte=d0)
            ).values("employee", "date_from", "date_to").all():
                # Leave is stored as inclusive calendar dates; block whole days,
                # clamped to the requested window. Only the dates are needed — loading
                # whole requests would also compute each one's balance fields.
                start_day = max(lv["date_from"], d0)
                end_day = min(lv["date_to"], d1 - timedelta(days=1))
                if end_day < start_day:
                    continue
                s = datetime.combine(start_day, datetime.min.time())
                e = datetime.combine(end_day + timedelta(days=1), datetime.min.time())
                leave_bands.setdefault(lv["employee"], []).append([s, e])
        # Declared (approved) unavailability — recurring weekly windows + date ranges.
        unavailable = await EmployeeAvailability.bands_by_employee(emp_ids, date_from, date_to)

        for emp in employees:
            bands = []
            if emp.work_schedule:
                key = (emp.work_schedule_id, emp.company_id)
                if key not in schedule_bands:
                    schedule_bands[key] = await emp.work_schedule.nonworking_bands(
                        date_from, date_to, company=emp.company
                    )
                bands.extend([[s, e] for s, e in schedule_bands[key]])
            bands.extend(leave_bands.get(emp.id, []))
            bands.extend(unavailable.get(emp.id, []))

            merged = WorkSchedule.merge_time_bands(bands) if bands else []
            if merged:
                result[emp.id] = [[s.isoformat(), e.isoformat()] for s, e in merged]
            if emp.work_schedule:
                off = sum((e - s).total_seconds() for s, e in merged) / 3600.0
                capacity[emp.id] = round(max(0.0, window_hours - off), 2)

        return result, capacity
