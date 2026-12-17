# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.Q import Count, DateTrunc


class FieldServiceOverview(Model):
    """Field service at a glance — a transient dashboard of the dispatch pipeline:
    what's scheduled, on the road, on site and overdue, with click-through to the
    underlying orders. Values are computed on load (transient models don't persist)."""

    _verbose_name = "Field Service Overview"
    _transient = True

    # --- KPIs ---
    scheduled = Integer(description="Scheduled", store=False)
    in_field = Integer(description="In the Field", store=False)
    today_count = Integer(description="Today", store=False)
    overdue = Integer(description="Overdue", store=False)

    # --- charts ---
    orders_trend = JSON(description="Jobs Created", store=False)
    orders_by_state = JSON(description="Jobs by Status", store=False)

    # --- lists ---
    today_list = JSON(description="Today's Jobs", store=False)
    overdue_list = JSON(description="Overdue", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, company_ids=env.active_company_ids)
        defaults.update(metrics)
        return defaults

    async def _compute(cls, env, company_ids=None):
        Order = get_model("FieldServiceOrder")
        today = await company_today()
        tomorrow = today + timedelta(days=1)
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        open_states = Q(state__in=["Scheduled", "En Route", "On Site"])

        m = {}
        m["scheduled"] = await Order.filter(cid & Q(state="Scheduled")).count()
        m["in_field"] = await Order.filter(cid & Q(state__in=["En Route", "On Site"])).count()
        m["today_count"] = await Order.filter(
            cid & open_states & Q(scheduled_date__gte=today) & Q(scheduled_date__lt=tomorrow)
        ).count()
        m["overdue"] = await Order.filter(
            cid & open_states & Q(scheduled_date__lt=today)
        ).count()

        m["orders_trend"] = await cls._trend(today, company_ids)
        m["orders_by_state"] = await cls._by_state(company_ids)
        m["today_list"] = await cls._today_list(env, today, tomorrow, company_ids)
        m["overdue_list"] = await cls._overdue_list(env, today, company_ids)
        return m

    async def _trend(cls, today, company_ids):
        # Read through the ORM, so record rules and archiving apply to the chart as they do
        # to the KPIs beside it, and a job's day is the company's day it was created on (the
        # bounds and DateTrunc alike — a day compared with a date-and-time field is the company's).
        start = today - timedelta(days=29)
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        rows = await (
            get_model("FieldServiceOrder")
            .filter(
                cid
                & Q(created_date__gte=start)
                & Q(created_date__lt=today + timedelta(days=1))
            )
            .order_by()
            .annotate(day=DateTrunc("day", "created_date"), total=Count("id"))
            .group_by("day")
            .all()
        )
        by_day = {row["day"].date(): int(row["total"]) for row in rows if row["day"]}
        data = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            data.append({"day": format_localized(day, "%d %b"), "Jobs": by_day.get(day, 0)})
        return data

    async def _by_state(cls, company_ids):
        order = ["Draft", "Scheduled", "En Route", "On Site", "Done"]
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        rows = await (
            get_model("FieldServiceOrder")
            .filter(cid & Q(state__in=order))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _today_list(cls, env, today, tomorrow, company_ids):
        Order = get_model("FieldServiceOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(
                cid
                & Q(state__in=["Scheduled", "En Route", "On Site"])
                & Q(scheduled_date__gte=today)
                & Q(scheduled_date__lt=tomorrow)
            )
            .prefetch_related("contact", "technician")
            .order_by("scheduled_date ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "customer": o.contact.name if o.contact else "—",
                "technician": o.technician.name if o.technician else "—",
                "state": o.state,
            }
            for o in orders
        ]

    async def _overdue_list(cls, env, today, company_ids):
        Order = get_model("FieldServiceOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(
                cid
                & Q(state__in=["Scheduled", "En Route", "On Site"])
                & Q(scheduled_date__lt=today)
            )
            .prefetch_related("contact", "technician")
            .order_by("scheduled_date ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "customer": o.contact.name if o.contact else "—",
                "technician": o.technician.name if o.technician else "—",
                "state": o.state,
            }
            for o in orders
        ]

    # === quick actions ===
    async def action_open_order(self, item_id=None, **kwargs):
        """Open the job behind a row of the overview lists."""
        if not item_id:
            raise UserError("No job specified.")
        return await get_action(identifier="field_service_order_action", model="FieldServiceOrder", record_id=item_id)

    async def action_new_order(self):
        return await get_action(
            identifier="field_service_order_action", model="FieldServiceOrder", record_id="new"
        )

    async def action_open_map(self):
        # The map is now the Map view mode of the orders action; open it there.
        return await get_action(
            identifier="field_service_order_action",
            ctx={"default_view": "field_service_order_map_view"},
        )

    async def action_view_scheduled(self):
        return await get_action(
            identifier="field_service_order_action", global_filter="Q(state='Scheduled')"
        )

    async def action_view_in_field(self):
        return await get_action(
            identifier="field_service_order_action",
            global_filter="Q(state__in=['En Route', 'On Site'])",
        )

    async def action_view_overdue(self):
        return await get_action(
            identifier="field_service_order_action",
            global_filter="Q(state__in=['Scheduled', 'En Route', 'On Site']) & Q(scheduled_date__lt=D('today'))",
        )
