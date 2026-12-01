# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count
from fullfinity.engine.utils import round_money


class PurchaseOverview(Model):
    """Purchasing at a glance — a transient dashboard of the RFQ/PO pipeline, spend and
    the orders awaiting billing, with click-through to the underlying records. Values are
    computed on load (transient models don't persist), and recomputed when the buyer or
    the period changes.

    The pipeline cards are the state of things now; spend and orders are activity, so they
    are for the chosen period and compared with the period before it."""

    _verbose_name = "Purchase Overview"
    _transient = True
    _compared_figures = ("spend", "orders")
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="purchase_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )
    user = ManyToOne(
        "User",
        related_name="purchase_overviews",
        description="Buyer",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by buyer",
        filter="Q(groups__identifier='core_internal')",
    )

    # --- pipeline KPIs ---
    rfq_count = Integer(description="RFQs to Send", store=False)
    awaiting_confirm = Integer(description="Awaiting Confirmation", store=False)
    open_po = Integer(description="Open Purchase Orders", store=False)
    to_bill_count = Integer(description="To Bill", store=False)

    # --- spend KPIs (for the period) ---
    spend = Monetary(description="Spend", store=False, currency_field="currency",
                     hint="Confirmed purchase orders dated in the period.")
    orders = Integer(description="Orders", store=False, hint="Purchase orders confirmed in the period.")
    open_po_value = Monetary(description="Open PO Value", store=False, currency_field="currency")

    # --- charts ---
    spend_trend = JSON(description="Spend Trend", store=False)
    orders_by_state = JSON(description="Orders by Status", store=False)

    # --- lists ---
    rfqs_to_send = JSON(description="RFQs to Send", store=False)
    orders_to_bill = JSON(description="Orders to Bill", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        company_ids = env.active_company_ids

        metrics = await cls._compute(env, user_id=None, company_ids=company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("user", "period")
    async def on_user_change(self):
        env = env_ctx.get()
        user_id = None
        if self.user:
            await self.fetch_related("user")
            user_id = self.user.id
        metrics = await self._compute(env, user_id=user_id, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, user_id=None, company_ids=None, period="This Month"):
        # Every figure is read through the ORM, so it counts only the orders this user may
        # open (a buyer restricted to their own orders sees their own pipeline, not the
        # company's) and leaves archived ones out. Money is added up in the overview's
        # currency: an order's total is in ITS currency (the vendor's, often), and adding
        # a dollar order to a euro order as plain numbers is a figure no one can read.
        Order = get_model("PurchaseOrder")
        currency = await get_user_company_currency(None)


        cid = Q(company__id__in=company_ids) if company_ids else Q()
        user_eq = Q(user__id=user_id) if user_id else Q()
        confirmed = Q(state__in=["Purchase Order", "Done"])
        scope = cid & user_eq

        m = {}

        # --- pipeline ---
        m["rfq_count"] = await Order.filter(scope & Q(state="RFQ")).count()
        m["awaiting_confirm"] = await Order.filter(scope & Q(state="Sent")).count()
        m["open_po"] = await Order.filter(scope & Q(state="Purchase Order")).count()
        m["to_bill_count"] = await Order.filter(scope & Q(bill_status="To Bill")).count()
        m["open_po_value"] = await Order.filter(scope & Q(state="Purchase Order")).sum(
            "total", in_currency=currency
        )

        # --- spend (the period, confirmed), with the period before ---
        async def figures(window):
            done = scope & confirmed & Q(date__gte=window.start) & Q(date__lt=window.end)
            return {
                "orders": await Order.filter(done).count(),
                "spend": await Order.filter(done).sum("total", in_currency=currency),
            }

        m.update(await compared(period, figures))

        # --- charts ---
        m["spend_trend"] = await cls._trend(await reporting_period(period), scope & confirmed, currency)
        m["orders_by_state"] = await cls._by_state(scope)

        # --- lists ---
        m["rfqs_to_send"] = await cls._rows(scope & Q(state="RFQ"), "date ASC", currency)
        m["orders_to_bill"] = await cls._rows(scope & Q(bill_status="To Bill"), "date ASC", currency)
        return m

    async def _trend(cls, window, filter_q, currency):
        """Confirmed spend across the period, by order date — by day, week or month."""
        by_day = await (
            get_model("PurchaseOrder")
            .filter(filter_q & Q(date__gte=window.start) & Q(date__lt=window.end))
            .sum_by("total", "date", in_currency=currency)
        )
        return window.trend({day: {"Spend": amount} for day, amount in by_day.items()}, ("Spend",),
                            round_to=lambda value: round_money(value, currency))

    async def _by_state(cls, filter_q):
        order = ["RFQ", "Sent", "Purchase Order", "Done"]
        rows = await (
            get_model("PurchaseOrder")
            .filter(filter_q & Q(state__in=order))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _rows(cls, filter_q, order, currency):
        # The list shows its totals with the overview's currency symbol, so each order's
        # total is put into that currency first.
        orders = (
            await get_model("PurchaseOrder")
            .filter(filter_q)
            .prefetch_related("vendor")
            .order_by(order)
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "vendor": o.vendor.name if o.vendor else "—",
                "amount": await amount_in(o.total, o.currency_id, currency, o.company_id, required=False),
            }
            for o in orders
        ]

    # === quick actions ===
    async def action_open_rfq(self, item_id=None, **kwargs):
        """Open the request for quotation behind a row of the overview lists."""
        if not item_id:
            raise UserError("No request for quotation specified.")
        return await get_action(identifier="purchase_rfq_action", model="PurchaseOrder", record_id=item_id)

    async def action_open_order(self, item_id=None, **kwargs):
        """Open the purchase order behind a row of the overview lists."""
        if not item_id:
            raise UserError("No purchase order specified.")
        return await get_action(identifier="purchase_order_action", model="PurchaseOrder", record_id=item_id)

    async def action_new_rfq(self):
        return await get_action(identifier="purchase_rfq_action", model="PurchaseOrder", record_id="new")

    async def action_view_rfqs(self):
        return await get_action(identifier="purchase_rfq_action", global_filter="Q(state__in=['RFQ', 'Sent'])")

    async def action_view_open_po(self):
        return await get_action(identifier="purchase_order_action", global_filter="Q(state='Purchase Order')")

    async def action_view_to_bill(self):
        return await get_action(identifier="purchase_order_action", global_filter="Q(bill_status='To Bill')")

    async def action_view_orders(self):
        """The confirmed orders the period's spend and order count were counted from."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="purchase_order_action", global_filter=(
            f"Q(state__in=['Purchase Order', 'Done']) & Q(date__gte={window.start.isoformat()!r})"
            f" & Q(date__lt={window.end.isoformat()!r})"))
