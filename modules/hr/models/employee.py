from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from datetime import date, datetime, timedelta


class EmployeeTag(Model):
    """A free-form label for grouping/filtering employees."""

    _verbose_name = "Employee Tag"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Tag")
    color = Char(max_length=32, description="Color")
    active = Boolean(default=True, description="Active")


class Employee(Model):
    """An employee. The single source of truth for employment data; it **links to**
    identity records rather than duplicating them — ``work_contact`` (the public
    partner row, if any) and ``user`` (login for self-service). HR-private fields
    (date of birth, personal contact, national id, bank) live here behind the
    ``hr_manager`` group, never copied to the public Contact.

    ``manager`` opts into the hierarchy primitive (``_parent_field``), giving an
    indexed ``parent_path`` + cycle guard for the org chart."""

    _verbose_name = "Employee"
    _name_field = "name"
    _parent_field = "manager"
    _track = True
    _global_search = True
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, index=True, description="Employee Name")
    employee_ref = Char(max_length=64, readonly=True, index=True, description="Reference")
    active = Boolean(default=True, description="Active")
    image = File(description="Photo")

    # --- identity links (never duplicated) ---
    work_contact = ManyToOne(
        "Contact",
        related_name="employees",
        on_delete="SET NULL",
        description="Work Contact",
    )
    user = ManyToOne(
        "User",
        related_name="employees",
        on_delete="SET NULL",
        description="Related User",
    )

    # --- work information ---
    job_position = ManyToOne(
        "JobPosition",
        related_name="employees",
        on_delete="SET NULL",
        description="Job Position",
    )
    department = ManyToOne(
        "Department",
        related_name="employees",
        on_delete="SET NULL",
        description="Department",
    )
    manager = ManyToOne(
        "Employee",
        related_name="team_members",
        on_delete="SET NULL",
        description="Manager",
    )
    work_schedule = ManyToOne(
        "WorkSchedule",
        related_name="employees",
        on_delete="SET NULL",
        description="Working Schedule",
    )
    work_email = Char(max_length=255, description="Work Email")
    work_phone = Char(max_length=150, description="Work Phone")
    work_location = Char(max_length=255, description="Work Location")
    hire_date = Date(
        description="Date of Joining",
        hint="Start of service — the anchor for leave accrual and tenure.",
    )
    employment_status = Selection(
        choices=["Active", "On Leave", "Notice Period", "Offboarded"],
        default="Active",
        description="Status",
    )
    tags = ManyToMany(
        "EmployeeTag",
        related_name="employees",
        through="FkEmployeeTag",
        description="Tags",
    )
    skills = OneToMany("EmployeeSkill", related_name="employee", description="Skills")
    company = ManyToOne(
        "Company",
        related_name="employees",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
        description="Company",
    )

    # --- private information (gated to hr_manager in views) ---
    date_of_birth = Date(description="Date of Birth")
    personal_email = Char(max_length=255, description="Personal Email")
    personal_phone = Char(max_length=150, description="Personal Phone")
    emergency_contact_name = Char(max_length=255, description="Emergency Contact")
    emergency_contact_phone = Char(max_length=150, description="Emergency Phone")
    national_id = Char(max_length=100, description="National ID")
    nationality = ManyToOne(
        "Country",
        related_name="nationals",
        on_delete="SET NULL",
        description="Nationality",
        hint="Drives national-vs-expat treatment in payroll (e.g. GCC social insurance).",
    )
    bank_account = Char(max_length=100, description="Bank Account")

    async def create(cls, records):
        Sequence = get_model("Sequence")
        for record in records:
            if not record.get("employee_ref"):
                record["employee_ref"] = await Sequence.get_next("hr_employee_sequence", date.today())
        return await super().create(records)

    async def calendar_nonworking(cls, date_from=None, date_to=None):
        """The CURRENT user's non-working time over [date_from, date_to) for
        Calendar shading: their work schedule's off-hours + applicable holidays
        (schedule-specific + company-wide) + approved leaves.

        Returns ``[[iso_start, iso_end], ...]`` (one resource — the user).
        Classmethod (no record needed) — called via the view data_method path
        with no ids.
        """
        if not date_from or not date_to:
            return []

        env = env_ctx.get()
        Employee = get_model("Employee")
        emp = await Employee.filter(user=env.user_id).first()
        if not emp:
            return []
        await emp.fetch_related("work_schedule", "company")

        d0 = date.fromisoformat(str(date_from)[:10])
        d1 = date.fromisoformat(str(date_to)[:10])
        bands = []

        # Work schedule off-hours (the complement of working intervals) + holidays.
        schedule = emp.work_schedule
        if schedule:
            await schedule.fetch_related("lines")
            lines = schedule.lines or []
            for line in lines:
                await line.fetch_related("shift")
                line._shift_obj = line.shift
            holidays = await schedule.get_applicable_holidays(company=emp.company)
            cur = d0
            while cur < d1:
                day_start = datetime.combine(cur, datetime.min.time())
                day_end = day_start + timedelta(days=1)
                intervals = schedule.get_available_intervals_on_date(lines, cur, holidays=holidays)
                work = sorted((s, e) for (s, e, _shift, _factor) in intervals)
                cursor = day_start
                for s, e in work:
                    if s > cursor:
                        bands.append([cursor, s])
                    if e > cursor:
                        cursor = e
                if cursor < day_end:
                    bands.append([cursor, day_end])
                cur = cur + timedelta(days=1)

        # Approved leaves → full-day non-working over their (clipped) range.
        LeaveRequest = get_model("LeaveRequest")
        leaves = await LeaveRequest.filter(
            employee=emp.id, state="Approved", date_from__lte=d1, date_to__gte=d0
        ).all()
        for lv in leaves:
            ls = max(lv.date_from, d0)
            le = min(lv.date_to, d1 - timedelta(days=1))
            if ls <= le:
                bands.append([
                    datetime.combine(ls, datetime.min.time()),
                    datetime.combine(le + timedelta(days=1), datetime.min.time()),
                ])

        bands.sort(key=lambda b: b[0])
        merged = []
        for s, e in bands:
            if merged and s <= merged[-1][1]:
                if e > merged[-1][1]:
                    merged[-1][1] = e
            else:
                merged.append([s, e])
        return [[s.isoformat(), e.isoformat()] for s, e in merged]


class FkEmployeeTag(Model):
    """M2M join: Employee ↔ EmployeeTag."""

    _verbose_name = "Employee Tag Relation"

    employee = ManyToOne("Employee", related_name="tag_relations", on_delete="CASCADE", description="Employee")
    tag = ManyToOne("EmployeeTag", related_name="employee_relations", on_delete="CASCADE", description="Tag")
