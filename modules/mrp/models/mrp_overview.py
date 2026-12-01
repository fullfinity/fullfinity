# SPDX-License-Identifier: Apache-2.0
from datetime import date, datetime, time, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.Q import Count, DateTrunc


class MrpOverview(Model):
    """Manufacturing at a glance — a transient dashboard of the production pipeline, the
    late/open orders and work-order load, with click-through to the underlying records.
    Values are computed on load (transient models don't persist)."""

    _verbose_name = "Manufacturing Overview"
    _transient = True

    # --- production KPIs ---
    to_produce = Integer(description="To Produce", store=False)
    in_progress = Integer(description="In Progress", store=False)
    late_orders = Integer(description="Late", store=False)
    work_orders_open = Integer(description="Open Work Orders", store=False)

    # --- charts ---
    orders_trend = JSON(description="Orders Trend", store=False)
    orders_by_state = JSON(description="Orders by Status", store=False)

    # --- lists ---
    late_list = JSON(description="Late Orders", store=False)
    to_produce_list = JSON(description="Orders to Produce", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, company_ids=env.active_company_ids)
        defaults.update(metrics)
        return defaults

    async def _compute(cls, env, company_ids=None):
        MO = get_model("ManufacturingOrder")
        WO = get_model("WorkOrder")

        today = date.today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        active_states = Q(state__in=["Confirmed", "In Progress"])

        m = {}
        m["to_produce"] = await MO.filter(cid & Q(state="Confirmed")).count()
        m["in_progress"] = await MO.filter(cid & Q(state="In Progress")).count()
        m["late_orders"] = await MO.filter(cid & active_states & Q(scheduled_start__lt=today)).count()
        m["work_orders_open"] = await WO.filter(
            cid & Q(state__in=["Pending", "Ready", "In Progress", "Paused"])
        ).count()

        m["orders_trend"] = await cls._trend(env, today, company_ids)
        m["orders_by_state"] = await cls._by_state(env, company_ids)

        m["late_list"] = await cls._late_list(env, today, company_ids)
        m["to_produce_list"] = await cls._to_produce_list(env, company_ids)
        return m

    async def _trend(cls, env, today, company_ids):
        # Orders created per day over the last 30. Read through the ORM so the count is of
        # the orders this user may read; a creation moment is bucketed on the READER's
        # calendar day, so the window is read a day wider each side and only the 30 days
        # drawn are kept.
        start = today - timedelta(days=29)
        filter_q = Q(created_date__gte=datetime.combine(start - timedelta(days=1), time.min)) & Q(
            created_date__lt=datetime.combine(today + timedelta(days=2), time.min)
        )
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        rows = await (
            get_model("ManufacturingOrder")
            .filter(filter_q)
            .order_by()
            .annotate(day=DateTrunc("day", "created_date"), total=Count("id"))
            .group_by("day")
            .all()
        )
        by_day = {}
        for row in rows:
            day = row["day"].date() if isinstance(row["day"], datetime) else row["day"]
            by_day[day] = int(row["total"])
        data = []
        for i in range(29, -1, -1):
            day = today - timedelta(days=i)
            data.append({"day": format_localized(day, "%d %b"), "Orders": by_day.get(day, 0)})
        return data

    async def _by_state(cls, env, company_ids):
        order = ["Draft", "Confirmed", "In Progress", "Done"]
        filter_q = Q(state__in=order)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        rows = await (
            get_model("ManufacturingOrder")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _late_list(cls, env, today, company_ids):
        MO = get_model("ManufacturingOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await MO.filter(
                cid & Q(state__in=["Confirmed", "In Progress"]) & Q(scheduled_start__lt=today)
            )
            .prefetch_related("product")
            .order_by("scheduled_start ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "product": o.product.name if o.product else "—",
                "qty": float(o.quantity),
            }
            for o in orders
        ]

    async def _to_produce_list(cls, env, company_ids):
        MO = get_model("ManufacturingOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await MO.filter(cid & Q(state="Confirmed"))
            .prefetch_related("product")
            .order_by("scheduled_start ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "product": o.product.name if o.product else "—",
                "qty": float(o.quantity),
            }
            for o in orders
        ]

    # === quick actions ===
    async def action_open_order(self, item_id=None, **kwargs):
        """Open the manufacturing order behind a row of the late / to-produce lists."""
        if not item_id:
            raise UserError("No manufacturing order specified.")
        return await get_action(identifier="manufacturing_order_action", model="ManufacturingOrder", record_id=item_id)

    async def action_new_order(self):
        return await get_action(identifier="manufacturing_order_action", model="ManufacturingOrder", record_id="new")

    async def action_view_to_produce(self):
        return await get_action(identifier="manufacturing_order_action", global_filter="Q(state='Confirmed')")

    async def action_view_in_progress(self):
        return await get_action(identifier="manufacturing_order_action", global_filter="Q(state='In Progress')")

    async def action_view_late(self):
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter="Q(state__in=['Confirmed', 'In Progress']) & Q(scheduled_start__lt=D('today'))",
        )

    async def action_view_work_orders(self):
        return await get_action(
            identifier="work_order_action",
            global_filter="Q(state__in=['Pending', 'Ready', 'In Progress', 'Paused'])",
        )
