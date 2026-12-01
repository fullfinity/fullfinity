# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count


class HrOverview(Model):
    """People at a glance — a transient dashboard of headcount, recent joiners and the
    employees whose status needs attention, with click-through to the underlying
    records. Values are computed on load (transient models don't persist), and
    recomputed when the department filter or the period changes.

    Headcount and the people on leave or on notice are the state of things now; new hires are
    activity, so they are for the chosen period and compared with the period before."""

    _verbose_name = "HR Overview"
    _transient = True
    _compared_figures = ("new_hires",)
    _default_period = "This Month"

    department = ManyToOne(
        "Department",
        related_name="hr_overviews",
        description="Department",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by department",
    )

    # --- workforce KPIs ---
    headcount = Integer(description="Headcount", store=False)
    new_hires = Integer(description="New Hires", store=False,
                        hint="Current employees whose hire date falls in the period.")
    on_leave = Integer(description="On Leave", store=False)
    on_notice = Integer(description="On Notice", store=False)

    # --- charts ---
    by_department = JSON(description="Headcount by Department", store=False)
    by_status = JSON(description="By Status", store=False)

    # --- lists ---
    new_hires_list = JSON(description="Recently Joined", store=False)
    attention_list = JSON(description="Status Needs Attention", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, department_id=None, company_ids=env.active_company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("department", "period")
    async def on_department_change(self):
        env = env_ctx.get()
        department_id = None
        if self.department:
            await self.fetch_related("department")
            department_id = self.department.id
        metrics = await self._compute(env, department_id=department_id, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, department_id=None, company_ids=None, period="This Month"):
        # Every figure is read through the ORM, so it counts only the employees this user
        # may open (record rules apply) and leaves archived ones out.
        Employee = get_model("Employee")

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        dept_eq = Q(department__id=department_id) if department_id else Q()
        scope = cid & dept_eq & Q(active=True)

        m = {}
        m["headcount"] = await Employee.filter(scope).count()
        m["on_leave"] = await Employee.filter(scope & Q(employment_status="On Leave")).count()
        m["on_notice"] = await Employee.filter(scope & Q(employment_status="Notice Period")).count()

        # --- hires in the period, with the period before ---
        async def figures(window):
            hired = Q(hire_date__gte=window.start) & Q(hire_date__lt=window.end)
            return {"new_hires": await Employee.filter(scope & hired).count()}

        m.update(await compared(period, figures))

        m["by_department"] = await cls._by_department(scope)
        m["by_status"] = await cls._by_status(scope)

        m["new_hires_list"] = await cls._new_hires_list(scope)
        m["attention_list"] = await cls._attention_list(scope)
        return m

    async def _by_department(cls, filter_q):
        rows = await (
            get_model("Employee")
            .filter(filter_q & Q(department__isnull=False))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("department__id")
            .all()
        )
        counts = {row["department__id"]: int(row["count"]) for row in rows if row["department__id"]}
        if not counts:
            return []
        departments = await get_model("Department").filter(Q(id__in=list(counts))).all()
        # One bar per department NAME, as it has always read: two "Sales" departments in
        # different companies are one column.
        by_name = {}
        for department in departments:
            by_name[department.name] = by_name.get(department.name, 0) + counts.get(department.id, 0)
        ranked = sorted(by_name.items(), key=lambda item: item[1], reverse=True)
        return [{"department": name, "Headcount": count} for name, count in ranked if count]

    async def _by_status(cls, filter_q):
        rows = await (
            get_model("Employee")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("employment_status")
            .all()
        )
        order = ["Active", "On Leave", "Notice Period", "Offboarded"]
        counts = {row["employment_status"]: int(row["count"]) for row in rows}
        return [{"status": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _new_hires_list(cls, filter_q):
        employees = (
            await get_model("Employee")
            .filter(filter_q & Q(hire_date__isnull=False))
            .prefetch_related("department")
            .order_by("hire_date DESC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": e.id,
                "name": e.name,
                "department": e.department.name if e.department else "—",
                "hired": format_localized(e.hire_date, "%d %b %Y") if e.hire_date else "—",
            }
            for e in employees
        ]

    async def _attention_list(cls, filter_q):
        employees = (
            await get_model("Employee")
            .filter(filter_q & Q(employment_status__in=["On Leave", "Notice Period"]))
            .prefetch_related("department")
            .order_by("name ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": e.id,
                "name": e.name,
                "department": e.department.name if e.department else "—",
                "status": e.employment_status or "—",
            }
            for e in employees
        ]

    # === quick actions ===
    async def action_open_employee(self, item_id=None, **kwargs):
        """Open the employee behind a row of the overview lists."""
        if not item_id:
            raise UserError("No employee specified.")
        return await get_action(identifier="hr_employee_action", model="Employee", record_id=item_id)

    async def action_new_employee(self):
        return await get_action(identifier="hr_employee_action", model="Employee", record_id="new")

    async def action_view_employees(self):
        return await get_action(identifier="hr_employee_action", global_filter="Q(active=True)")

    async def action_view_new_hires(self):
        """The employees the period's New Hires figure counted."""
        window = await reporting_period(self.period or self._default_period)
        filter_q = (f"Q(active=True) & Q(hire_date__gte={window.start.isoformat()!r})"
                  f" & Q(hire_date__lt={window.end.isoformat()!r})")
        if self.department:
            await self.fetch_related("department")
            filter_q = f"{filter_q} & Q(department__id={self.department.id})"
        return await get_action(identifier="hr_employee_action", global_filter=filter_q)

    async def action_view_on_leave(self):
        return await get_action(identifier="hr_employee_action", global_filter="Q(employment_status='On Leave')")

    async def action_view_on_notice(self):
        return await get_action(
            identifier="hr_employee_action", global_filter="Q(employment_status='Notice Period')"
        )
