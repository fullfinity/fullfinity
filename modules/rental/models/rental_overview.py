# SPDX-License-Identifier: Apache-2.0
from datetime import date, datetime, timedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class RentalOverview(Model):
    """Rentals at a glance — a transient dashboard of the quotation pipeline, what's
    currently out, returns due and revenue, with click-through to the underlying orders.
    Values are computed on load (transient models don't persist), and recomputed when the
    period changes.

    Quotations, what is out and what is overdue are the state of things now; revenue is
    activity, so it is for the chosen period and compared with the period before it."""

    _verbose_name = "Rental Overview"
    _transient = True
    _compared_figures = ("revenue",)
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="rental_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )

    # --- operations KPIs ---
    quotations = Integer(description="Quotations", store=False)
    active_rentals = Integer(description="Out on Rent", store=False)
    overdue_returns = Integer(description="Overdue Returns", store=False)
    revenue = Monetary(description="Revenue", store=False, currency_field="currency",
                       hint="Rental charges booked in the period: a whole-rental order on its "
                       "order date, a rental billed by the period for each period invoiced.")
    units_on_rent = Float(description="Units on Rent", store=False,
                          hint="Units customers have right now, across every rental out.")
    recurring_revenue = Monetary(
        description="Recurring Revenue / Month", store=False, currency_field="currency",
        hint="What the rentals billed by the period that are out now bring in a month, at "
        "their current rates.")

    # --- charts ---
    revenue_trend = JSON(description="Revenue Trend", store=False)
    orders_by_state = JSON(description="Orders by Status", store=False)

    # --- lists ---
    returns_due = JSON(description="Returns Due", store=False)
    quotes_to_follow = JSON(description="Quotations to Follow Up", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        company_ids = env.active_company_ids

        metrics = await cls._compute(env, company_ids=company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        env = env_ctx.get()
        metrics = await self._compute(env, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, company_ids=None, period="This Month"):
        # Every figure is read through the ORM, so it counts only the orders this user may
        # open and leaves archived ones out. Money is added up in the overview's currency:
        # an order's total is in ITS currency, and adding a dollar order to a pound order
        # as plain numbers is a figure no one can read.
        Order = get_model("RentalOrder")
        currency = await get_user_company_currency(None)

        today = await company_today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        booked = Q(state__in=["Confirmed", "Picked Up", "Returned", "Done"])

        m = {}
        m["quotations"] = await Order.filter(cid & Q(state__in=["Quote", "Sent"])).count()
        m["active_rentals"] = await Order.filter(cid & Q(state="Picked Up")).count()
        m["overdue_returns"] = await Order.filter(
            cid & Q(state="Picked Up") & Q(rental_end__lt=today)
        ).count()

        m["units_on_rent"] = await get_model("RentalOrderLine").filter(
            (Q(order__company__id__in=company_ids) if company_ids else Q())
            & Q(order_state="Picked Up") & Q(display_type="Product")
        ).sum("qty_out")
        m["recurring_revenue"] = await cls._recurring_revenue(cid, currency)

        # --- revenue (the period, booked), with the period before ---
        # A whole-rental order is booked once, on its order date. A rental billed by the
        # period has no single figure to book — an open-ended one has no total at all — so it
        # counts what each of its periods was invoiced, in the period it ran.
        async def figures(window):
            done = cid & booked & Q(is_periodic=False) & Q(date__gte=window.start) & Q(date__lt=window.end)
            fixed = await Order.filter(done).sum("total", in_currency=currency)
            periods = await cls._period_revenue(cid & booked, currency, window.start, window.end)
            return {"revenue": fixed + sum(periods.values())}

        m.update(await compared(period, figures))

        m["revenue_trend"] = await cls._trend(today, cid & booked, currency)
        m["orders_by_state"] = await cls._by_state(cid)

        m["returns_due"] = await cls._returns_due(env, company_ids)
        m["quotes_to_follow"] = await cls._quotes_to_follow(env, company_ids, currency)
        return m

    async def _trend(cls, today, filter_q, currency):
        # Six rolling months, bucketed by month. The last bucket is the current
        # month-to-date, so it reads lower than a full month by design.
        this_month = today.year * 12 + today.month - 1
        months = [date((this_month - i) // 12, (this_month - i) % 12 + 1, 1) for i in range(5, -1, -1)]
        by_month = await (
            get_model("RentalOrder")
            .filter(filter_q & Q(is_periodic=False) & Q(date__gte=months[0]) & Q(date__lte=today))
            .annotate(month=DateTrunc("month", "date"))
            .sum_by("total", "month", in_currency=currency)
        )
        by_month = {key.date() if isinstance(key, datetime) else key: value for key, value in by_month.items()}
        for month, amount in (await cls._period_revenue(filter_q, currency, months[0], today, by_month=True)).items():
            by_month[month] = by_month.get(month, 0.0) + amount
        return [
            {"month": format_localized(m, "%b %Y"), "Revenue": by_month.get(m, 0.0)}
            for m in months
        ]

    async def _period_revenue(cls, filter_q, currency, start, end, by_month=False):
        """What the billing periods of rentals billed by the period (matching ``filter_q``)
        were invoiced, for periods starting in ``[start, end)`` — net of credits, in
        ``currency``. ``{None: total}``, or ``{first of month: amount}`` with ``by_month``.

        Which rentals count is read with the viewer's own rights; their invoice lines are read
        on the system's, because a rental agent need not be able to open an invoice to see
        what the rentals they can open have earned."""
        order_ids = list(await get_model("RentalOrder").filter(
            filter_q & Q(is_periodic=True)).values_list("id", flat=True).all())
        totals = {}
        if not order_ids:
            return totals
        lo = datetime.combine(start, datetime.min.time()) if not isinstance(start, datetime) else start
        hi = datetime.combine(end, datetime.min.time()) if not isinstance(end, datetime) else end
        if by_month:
            hi = hi + timedelta(days=1)
        with elevate():
            links = await get_model("FkRentalLineInvoiceLine").filter(
                Q(rental_line__order__in=order_ids) & Q(period_start__gte=lo) & Q(period_start__lt=hi)
                & Q(invoice_line__financial_document__state__neq="Cancelled")
            ).prefetch_related(
                "rental_line", "rental_line__order", "invoice_line", "invoice_line__financial_document"
            ).all()
            for link in links:
                doc = link.invoice_line.financial_document
                sign = -1.0 if doc.type == "Credit Note" else 1.0
                order = link.rental_line.order
                amount = await amount_in(sign * link.invoice_line.subtotal, doc.currency_id, currency,
                                         order.company_id, required=False)
                key = link.period_start.date().replace(day=1) if by_month else None
                totals[key] = totals.get(key, 0.0) + (amount or 0.0)
        return totals

    async def _recurring_revenue(cls, filter_q, currency):
        """A month's worth of what the rentals billed by the period that are out now charge
        per period, at their current rates — weekly and every-N-days periods scaled to a
        month."""
        total = 0.0
        for order in await get_model("RentalOrder").filter(
            filter_q & Q(is_periodic=True) & Q(state="Picked Up")
        ).all():
            if order.billing_cycle == "Monthly":
                per_month = 1.0
            elif order.billing_cycle == "Weekly":
                per_month = 52.0 / 12.0
            else:
                per_month = (365.0 / 12.0) / max(1, order.billing_interval_days)
            total += (await amount_in(order.rental_subtotal * per_month, order.currency_id, currency,
                                      order.company_id, required=False)) or 0.0
        return total

    async def _by_state(cls, filter_q):
        order = ["Quote", "Sent", "Confirmed", "Picked Up", "Returned", "Done"]
        rows = await (
            get_model("RentalOrder")
            .filter(filter_q & Q(state__in=order))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in rows}
        return [{"state": s, "Count": counts[s]} for s in order if counts.get(s)]

    async def _returns_due(cls, env, company_ids):
        Order = get_model("RentalOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(cid & Q(state="Picked Up") & Q(rental_end__isnull=False))
            .prefetch_related("contact")
            .order_by("rental_end ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": o.id,
                "name": o.name,
                "customer": o.contact.name if o.contact else "—",
                "due": format_localized(o.rental_end, "%d %b %Y") if o.rental_end else "—",
            }
            for o in orders
        ]

    async def _quotes_to_follow(cls, env, company_ids, currency):
        # The list shows its totals with the overview's currency symbol, so each order's
        # total is put into that currency first.
        Order = get_model("RentalOrder")
        cid = Q(company__id__in=company_ids) if company_ids else Q()
        orders = (
            await Order.filter(cid & Q(state__in=["Quote", "Sent"]))
            .prefetch_related("contact")
            .order_by("date ASC")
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
    async def action_open_order(self, item_id=None, **kwargs):
        """Open the rental order behind a row of the overview lists."""
        if not item_id:
            raise UserError("No rental order specified.")
        return await get_action(identifier="rental_order_action", model="RentalOrder", record_id=item_id)

    async def action_open_quote(self, item_id=None, **kwargs):
        """Open the rental quotation behind a row of the overview lists."""
        if not item_id:
            raise UserError("No rental quotation specified.")
        return await get_action(identifier="rental_quote_action", model="RentalOrder", record_id=item_id)

    async def action_new_quote(self):
        return await get_action(identifier="rental_quote_action", model="RentalOrder", record_id="new")

    async def action_view_quotations(self):
        return await get_action(identifier="rental_quote_action", global_filter="Q(state__in=['Quote', 'Sent'])")

    async def action_view_active(self):
        return await get_action(identifier="rental_order_action", global_filter="Q(state='Picked Up')")

    async def action_view_overdue(self):
        return await get_action(
            identifier="rental_order_action",
            global_filter="Q(state='Picked Up') & Q(rental_end__lt=D('today'))",
        )

    async def action_view_units_on_rent(self):
        """The lines customers have units of right now."""
        return await get_action(identifier="rental_reports_action", global_filter="Q(qty_out__gt=0)")

    async def action_view_recurring(self):
        """The rentals billed by the period that are out now."""
        return await get_action(
            identifier="rental_order_action", global_filter="Q(state='Picked Up') & Q(is_periodic=True)"
        )

    async def action_view_orders(self):
        """The booked rental orders the period's revenue was counted from."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="rental_order_action", global_filter=(
            f"Q(state__in=['Confirmed', 'Picked Up', 'Returned', 'Done'])"
            f" & Q(date__gte={window.start.isoformat()!r}) & Q(date__lt={window.end.isoformat()!r})"))
