# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class MaintenanceOverview(Model):
    """Maintenance at a glance — a transient dashboard of fleet health, the request
    pipeline and upcoming preventive work, with click-through to the underlying
    records. Values are computed on load (transient models don't persist), and
    recomputed when the team filter or the period changes.

    Fleet health, the open work and overdue preventive are the state of things now; requests
    raised are activity, so they are for the chosen period and compared with the period before."""

    _verbose_name = "Maintenance Overview"
    _transient = True
    _compared_figures = ("requests",)
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="maintenance_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )
    team = ManyToOne(
        "MaintenanceTeam",
        related_name="maintenance_overviews",
        description="Team",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by maintenance team",
    )

    # --- fleet KPIs ---
    total_equipment = Integer(description="Equipment", store=False)
    operational_count = Integer(description="Operational", store=False)
    under_maintenance_count = Integer(description="Under Maintenance", store=False)
    total_asset_value = Monetary(description="Asset Value", store=False, currency_field="currency")

    # --- pipeline KPIs ---
    open_requests = Integer(description="Open Requests", store=False)
    corrective_open = Integer(description="Open Breakdowns", store=False)
    overdue_preventive = Integer(description="Overdue Preventive", store=False)
    requests = Integer(description="Requests", store=False, hint="Requests dated in the period.")

    # --- charts ---
    requests_trend = JSON(description="Requests Trend", store=False)
    requests_by_stage = JSON(description="Requests by Stage", store=False)

    # --- lists ---
    attention_equipment = JSON(description="Equipment Needing Attention", store=False)
    upcoming_preventive = JSON(description="Upcoming Preventive", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        company_ids = env.active_company_ids

        metrics = await cls._compute(env, team_id=None, company_ids=company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("team", "period")
    async def on_team_change(self):
        env = env_ctx.get()
        team_id = None
        if self.team:
            await self.fetch_related("team")
            team_id = self.team.id
        metrics = await self._compute(env, team_id=team_id, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, team_id=None, company_ids=None, period="This Month"):
        Equipment = get_model("Equipment")
        Request = get_model("MaintenanceRequest")
        Line = get_model("MaintenancePlanLine")

        today = await company_today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        team_eq = Q(team__id=team_id) if team_id else Q()

        m = {}

        # --- fleet ---
        m["total_equipment"] = await Equipment.filter(cid & team_eq & Q(active=True)).count()
        m["operational_count"] = await Equipment.filter(cid & team_eq & Q(state="Operational")).count()
        m["under_maintenance_count"] = await Equipment.filter(cid & team_eq & Q(state="Under Maintenance")).count()
        m["total_asset_value"] = await cls._sum_asset_value(env, team_id, company_ids)

        # --- pipeline ---
        m["open_requests"] = await Request.filter(cid & team_eq & Q(stage__is_done=False)).count()
        m["corrective_open"] = await Request.filter(
            cid & team_eq & Q(maintenance_type="Corrective") & Q(stage__is_done=False)
        ).count()
        # Overdue is counted per UNIT: one plan covering thirty machines can have three late.
        m["overdue_preventive"] = await Line.filter(
            cls._live_schedules(company_ids, team_id) & Q(next_due_date__lt=today)
        ).count()

        # --- requests raised in the period, with the period before ---
        async def figures(window):
            dated = Q(request_date__gte=window.start) & Q(request_date__lt=window.end)
            return {"requests": await Request.filter(cid & team_eq & dated).count()}

        m.update(await compared(period, figures))

        # --- charts ---
        m["requests_trend"] = await cls._trend(await reporting_period(period), team_id, company_ids)
        m["requests_by_stage"] = await cls._by_stage(env, team_id, company_ids)

        # --- lists ---
        m["attention_equipment"] = await cls._attention(env, team_id, company_ids)
        m["upcoming_preventive"] = await cls._upcoming(env, team_id, company_ids)
        return m

    async def _sum_asset_value(cls, env, team_id, company_ids):
        # Each machine's cost is in ITS currency, so it is added up in the overview's — and
        # read through the ORM, so it is the equipment this user may see.
        filter_q = Q(active=True)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        if team_id:
            filter_q &= Q(team__id=team_id)
        currency = await get_user_company_currency(None)
        return await get_model("Equipment").filter(filter_q).sum("cost", in_currency=currency)

    async def _trend(cls, window, team_id, company_ids):
        """Corrective and preventive requests across the period, by day, week or month."""
        filter_q = Q(request_date__gte=window.start) & Q(request_date__lt=window.end)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        if team_id:
            filter_q &= Q(team__id=team_id)
        rows = await (
            get_model("MaintenanceRequest")
            .filter(filter_q)
            .order_by()
            .annotate(day=DateTrunc("day", "request_date"), total=Count("id"))
            .group_by("day", "maintenance_type")
            .all()
        )
        by_day = {}
        for row in rows:
            by_day.setdefault(row["day"], {})[row["maintenance_type"]] = int(row["total"])
        return window.trend(by_day, ("Corrective", "Preventive"))

    async def _by_stage(cls, env, team_id, company_ids):
        filter_q = Q(stage__isnull=False)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        if team_id:
            filter_q &= Q(team__id=team_id)
        rows = await (
            get_model("MaintenanceRequest")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("stage__id")
            .all()
        )
        counts = {row["stage__id"]: int(row["count"]) for row in rows}
        if not counts:
            return []
        stages = (
            await get_model("MaintenanceStage")
            .filter(Q(id__in=list(counts)))
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        # Stages sharing a name read as one bar, in the order of their first stage.
        by_name = {}
        for stage in stages:
            by_name[stage.name] = by_name.get(stage.name, 0) + counts[stage.id]
        return [{"stage": name, "Count": count} for name, count in by_name.items() if count]

    async def _attention(cls, env, team_id, company_ids):
        Equipment = get_model("Equipment")
        Request = get_model("MaintenanceRequest")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        team_eq = Q(team__id=team_id) if team_id else Q()
        equipment = (
            await Equipment.filter(cid & team_eq & Q(state="Under Maintenance"))
            .order_by("name ASC")
            .limit(10)
            .all()
        )
        items = []
        for eq in equipment:
            open_count = await Request.filter(equipment=eq, stage__is_done=False).count()
            items.append(
                {"id": eq.id, "name": eq.name, "location": eq.location or "—", "open": open_count}
            )
        return items

    def _live_schedules(cls, company_ids, team_id):
        """Calendar schedules the scheduler would act on: an active plan, and equipment that is
        neither archived nor scrapped (the sweep skips those, so they are never "overdue")."""
        q = (
            Q(plan__active=True)
            & Q(plan__trigger="Calendar")
            & Q(equipment__active=True)
            & Q(equipment__state__neq="Scrapped")
        )
        if company_ids:
            q &= Q(company__id__in=company_ids)
        if team_id:
            q &= Q(plan__team__id=team_id)
        return q

    async def _upcoming(cls, env, team_id, company_ids):
        Line = get_model("MaintenancePlanLine")
        lines = (
            await Line.filter(cls._live_schedules(company_ids, team_id) & Q(next_due_date__isnull=False))
            .prefetch_related("plan", "equipment")
            .order_by("next_due_date ASC", "id ASC")
            .limit(10)
            .all()
        )
        items = []
        for line in lines:
            items.append(
                {
                    # The row is one unit's schedule; opening it opens the plan it sits on.
                    "id": line.id,
                    "plan": line.plan.name if line.plan else "—",
                    "equipment": line.equipment.name if line.equipment else "—",
                    "due": format_localized(line.next_due_date, "%d %b %Y"),
                }
            )
        return items

    # === quick actions ===
    async def action_open_equipment(self, item_id=None, **kwargs):
        """Open the equipment behind a row of the overview lists."""
        if not item_id:
            raise UserError("No equipment specified.")
        return await get_action(identifier="equipment_action", model="Equipment", record_id=item_id)

    async def action_open_plan(self, item_id=None, **kwargs):
        """Open the maintenance plan behind a row of the Upcoming Preventive list. A row is one
        unit's schedule (so two units on one plan are two rows), and opens its plan."""
        if not item_id:
            raise UserError("No maintenance plan specified.")
        line = await get_model("MaintenancePlanLine").filter(id=item_id).first()
        if line is None:
            raise MissingError("This preventive schedule no longer exists.")
        return await get_action(identifier="maintenance_plan_action", model="MaintenancePlan", record_id=line.plan_id)

    async def action_new_request(self):
        return await get_action(identifier="maintenance_request_action", model="MaintenanceRequest", record_id="new")

    async def action_new_equipment(self):
        return await get_action(identifier="equipment_action", model="Equipment", record_id="new")

    async def action_view_under_maintenance(self):
        return await get_action(identifier="equipment_action", global_filter="Q(state='Under Maintenance')")

    async def action_view_open_requests(self):
        return await get_action(identifier="maintenance_request_action", global_filter="Q(stage__is_done=False)")

    async def action_view_requests(self):
        """The requests the period's Requests figure counted."""
        window = await reporting_period(self.period or self._default_period)
        filter_q = (f"Q(request_date__gte={window.start.isoformat()!r})"
                  f" & Q(request_date__lt={window.end.isoformat()!r})")
        if self.team:
            await self.fetch_related("team")
            filter_q = f"{filter_q} & Q(team__id={self.team.id})"
        return await get_action(identifier="maintenance_request_action", global_filter=filter_q)

    async def action_view_overdue(self):
        return await get_action(
            identifier="maintenance_plan_action",
            global_filter="Q(trigger='Calendar') & Q(lines__next_due_date__lt=D('today'))",
        )
