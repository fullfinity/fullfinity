# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class SalesOverview(Model):
    """Sales at a glance — a transient dashboard of the quotation pipeline, revenue and
    the orders awaiting invoicing, with click-through to the underlying records. Values
    are computed on load (transient models don't persist), and recomputed when the
    salesperson or the period changes.

    The pipeline cards are the state of things now; revenue, orders and the average order are
    activity, so they are for the chosen period and compared with the period before it."""

    _verbose_name = "Sales Overview"
    _transient = True
    _compared_figures = ("revenue", "orders", "avg_order_value")
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="sales_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )
    user = ManyToOne(
        "User",
        related_name="sales_overviews",
        description="Salesperson",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by salesperson",
        filter="Q(groups__identifier='core_internal')",
    )

    # --- pipeline KPIs ---
    quotation_count = Integer(description="Quotations", store=False)
    quotation_value = Monetary(description="Quotation Value", store=False, currency_field="currency")
    to_invoice_count = Integer(description="To Invoice", store=False)
    expiring_quotes = Integer(description="Expired Quotes", store=False)

    # --- revenue KPIs (for the period) ---
    revenue = Monetary(description="Revenue", store=False, currency_field="currency",
                       hint="Confirmed orders dated in the period.")
    orders = Integer(description="Orders", store=False, hint="Orders confirmed in the period.")
    avg_order_value = Monetary(description="Avg Order Value", store=False, currency_field="currency")

    # --- charts ---
    revenue_trend = JSON(description="Revenue Trend", store=False)
    # The company's Monthly Sales Target (Sales settings), drawn across the trend. Blank
    # when none is set — or when one salesperson is picked: the target is the company's,
    # and a line one person's months can never reach would read as their shortfall.
    monthly_target = Monetary(
        description="Monthly Sales Target", store=False, currency_field="currency", nullable=True
    )
    orders_by_state = JSON(description="Orders by Status", store=False)

    # --- lists ---
    quotes_to_follow = JSON(description="Quotes to Follow Up", store=False)
    orders_to_invoice = JSON(description="Orders to Invoice", store=False)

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
        # open (a salesperson restricted to their own orders sees their own pipeline, not
        # the company's) and leaves archived ones out. Money is added up in the overview's
        # currency: an order's total is in ITS currency, and adding a dollar order to a
        # pound order as plain numbers is a figure no one can read.
        Order = get_model("SaleOrder")
        currency = await get_user_company_currency(None)

        # The company's today — the one SaleOrder decides a quote has expired by. The server's
        # clock disagreed with it near midnight anywhere but UTC.
        today = await company_today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        user_eq = Q(user__id=user_id) if user_id else Q()
        draft = Q(state__in=["Quote", "Sent"])
        confirmed = Q(state__in=["Confirmed", "Done"])
        scope = cid & user_eq

        m = {}

        # --- pipeline ---
        m["quotation_count"] = await Order.filter(scope & draft).count()
        m["quotation_value"] = await Order.filter(scope & draft).sum("total", in_currency=currency)
        m["to_invoice_count"] = await Order.filter(scope & Q(invoice_status="To Invoice")).count()
        m["expiring_quotes"] = await Order.filter(scope & draft & Q(validity_date__lt=today)).count()

        # --- revenue (the period, confirmed), with the period before ---
        async def figures(window):
            done = scope & confirmed & Q(date__gte=window.start) & Q(date__lt=window.end)
            count = await Order.filter(done).count()
            revenue = await Order.filter(done).sum("total", in_currency=currency)
            return {"orders": count, "revenue": revenue, "avg_order_value": (revenue / count) if count else 0.0}

        m.update(await compared(period, figures))

        # --- charts ---
        m["revenue_trend"] = await cls._trend(today, scope & confirmed, currency)
        m["monthly_target"] = None if user_id else await cls._monthly_target(env, company_ids)
        m["orders_by_state"] = await cls._by_state(scope)

        # --- lists ---
        m["quotes_to_follow"] = await cls._rows(
            scope & Q(state="Sent"), "validity_date ASC", currency
        )
        m["orders_to_invoice"] = await cls._rows(
            scope & Q(invoice_status="To Invoice"), "date ASC", currency
        )
        return m

    async def _trend(cls, today, filter_q, currency):
        # Six rolling months, bucketed by month. The last bucket is the current
        # month-to-date, so it reads lower than a full month by design.
        this_month = today.year * 12 + today.month - 1
        months = [date((this_month - i) // 12, (this_month - i) % 12 + 1, 1) for i in range(5, -1, -1)]
        by_month = await (
            get_model("SaleOrder")
            .filter(filter_q & Q(date__gte=months[0]) & Q(date__lte=today))
            .annotate(month=DateTrunc("month", "date"))
            .sum_by("total", "month", in_currency=currency)
        )
        by_month = {key.date() if hasattr(key, "date") else key: value for key, value in by_month.items()}
        return [
            {"month": format_localized(m, "%b %Y"), "Revenue": by_month.get(m, 0.0)}
            for m in months
        ]

    async def _monthly_target(cls, env, company_ids):
        # The revenue above spans every selected company, so the line is their targets
        # together — each read for its own company, since the setting is per company.
        Configuration = get_model("Configuration")
        total = 0.0
        for company_id in sorted(company_ids or {env.company_id}):
            value = await Configuration.get_config("sale_monthly_target", company_id=company_id)
            if value and value > 0:
                total += float(value)
        return total or None

    async def _by_state(cls, filter_q):
        rows = await (
            get_model("SaleOrder")
            .filter(filter_q & Q(state__in=["Quote", "Sent", "Confirmed", "Done"]))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in ["Quote", "Sent", "Confirmed", "Done"] if counts.get(s)]

    async def _rows(cls, filter_q, order, currency):
        # The list shows its totals with the overview's currency symbol, so each order's
        # total is put into that currency first.
        orders = (
            await get_model("SaleOrder")
            .filter(filter_q)
            .prefetch_related("contact")
            .order_by(order)
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "customer": o.contact.name if o.contact else "—",
                "amount": await amount_in(o.total, o.currency_id, currency, o.company_id, required=False),
            }
            for o in orders
        ]

    # === quick actions ===
    async def action_open_quote(self, item_id=None, **kwargs):
        """Open the quotation behind a row of the overview lists."""
        if not item_id:
            raise UserError("No quotation specified.")
        return await get_action(identifier="sale_quote_action", model="SaleOrder", record_id=item_id)

    async def action_open_order(self, item_id=None, **kwargs):
        """Open the sales order behind a row of the overview lists."""
        if not item_id:
            raise UserError("No sales order specified.")
        return await get_action(identifier="sale_order_action", model="SaleOrder", record_id=item_id)

    async def action_new_quote(self):
        return await get_action(identifier="sale_quote_action", model="SaleOrder", record_id="new")

    async def action_view_quotations(self):
        return await get_action(identifier="sale_quote_action", global_filter="Q(state__in=['Quote', 'Sent'])")

    async def action_view_expiring(self):
        return await get_action(
            identifier="sale_quote_action",
            global_filter="Q(state__in=['Quote', 'Sent']) & Q(validity_date__lt=D('today'))",
        )

    async def action_view_to_invoice(self):
        return await get_action(identifier="sale_order_action", global_filter="Q(invoice_status='To Invoice')")

    async def action_view_orders(self):
        """The confirmed orders the period's revenue and order count were counted from."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="sale_order_action", global_filter=(
            f"Q(state__in=['Confirmed', 'Done']) & Q(date__gte={window.start.isoformat()!r})"
            f" & Q(date__lt={window.end.isoformat()!r})"))
