# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, time, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.Q import Count, DateTrunc


class RepairOverview(Model):
    """Repairs at a glance — a transient dashboard of the repair pipeline, what's on the
    bench and what's overdue, with click-through to the underlying orders. Values are
    computed on load (transient models don't persist)."""

    _verbose_name = "Repair Overview"
    _transient = True

    # --- workshop KPIs ---
    to_repair = Integer(description="To Repair", store=False)
    under_repair = Integer(description="Under Repair", store=False)
    ready = Integer(description="Ready", store=False)
    overdue = Integer(description="Overdue", store=False)

    # --- charts ---
    repairs_trend = JSON(description="Repairs Created", store=False)
    orders_by_state = JSON(description="Orders by Status", store=False)

    # --- lists ---
    in_progress_list = JSON(description="On the Bench", store=False)
    to_repair_list = JSON(description="Waiting to Start", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, company_ids=env.active_company_ids)
        defaults.update(metrics)
        return defaults

    async def _compute(cls, env, company_ids=None):
        Order = get_model("RepairOrder")

        today = await company_today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        active_states = Q(state__in=["Confirmed", "Under Repair"])

        m = {}
        m["to_repair"] = await Order.filter(cid & Q(state="Confirmed")).count()
        m["under_repair"] = await Order.filter(cid & Q(state="Under Repair")).count()
        m["ready"] = await Order.filter(cid & Q(state="Repaired")).count()
        m["overdue"] = await Order.filter(cid & active_states & Q(schedule_date__lt=today)).count()

        m["repairs_trend"] = await cls._trend(env, today, company_ids)
        m["orders_by_state"] = await cls._by_state(env, company_ids)

        m["in_progress_list"] = await cls._in_progress_list(env, company_ids)
        m["to_repair_list"] = await cls._to_repair_list(env, company_ids)
        return m

    async def _trend(cls, env, today, company_ids):
        # Repairs created per day over the last 30. Read through the ORM so the count is of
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
            get_model("RepairOrder")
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
            data.append({"day": format_localized(day, "%d %b"), "Repairs": by_day.get(day, 0)})
        return data

    async def _by_state(cls, env, company_ids):
        order = ["Draft", "Confirmed", "Under Repair", "Repaired", "Done"]
        filter_q = Q(state__in=order)
        if company_ids:
            filter_q &= Q(company__id__in=company_ids)
        rows = await (
            get_model("RepairOrder")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _in_progress_list(cls, env, company_ids):
        Order = get_model("RepairOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(cid & Q(state="Under Repair"))
            .prefetch_related("product", "contact")
            .order_by("schedule_date ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "product": o.product.name if o.product else "—",
                "customer": o.contact.name if o.contact else "—",
            }
            for o in orders
        ]

    async def _to_repair_list(cls, env, company_ids):
        Order = get_model("RepairOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(cid & Q(state="Confirmed"))
            .prefetch_related("product", "contact")
            .order_by("schedule_date ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "product": o.product.name if o.product else "—",
                "customer": o.contact.name if o.contact else "—",
            }
            for o in orders
        ]

    # === quick actions ===
    async def action_open_order(self, item_id=None, **kwargs):
        """Open the repair order behind a row of the overview lists."""
        if not item_id:
            raise UserError("No repair order specified.")
        return await get_action(identifier="repair_order_action", model="RepairOrder", record_id=item_id)

    async def action_new_repair(self):
        return await get_action(identifier="repair_order_action", model="RepairOrder", record_id="new")

    async def action_view_to_repair(self):
        return await get_action(identifier="repair_order_action", global_filter="Q(state='Confirmed')")

    async def action_view_under_repair(self):
        return await get_action(identifier="repair_order_action", global_filter="Q(state='Under Repair')")

    async def action_view_ready(self):
        return await get_action(identifier="repair_order_action", global_filter="Q(state='Repaired')")

    async def action_view_overdue(self):
        return await get_action(
            identifier="repair_order_action",
            global_filter="Q(state__in=['Confirmed', 'Under Repair']) & Q(schedule_date__lt=D('today'))",
        )
