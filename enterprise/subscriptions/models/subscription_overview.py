# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from datetime import datetime

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class SubscriptionOverview(Model):
    """Analytics dashboard for the Subscriptions app — recurring-revenue KPIs,
    an MRR trend, subscription mix, and worklists (upcoming renewals, at-risk).

    Transient: all values are computed in ``_default_get`` on load since the
    record never persists, and recomputed when the period changes.

    MRR, ARR and the subscription counts are levels — the state of things now. The MRR
    gained, lost and the net of the two are movement over time, so they are for the chosen
    period and compared with the period before it.
    """

    _verbose_name = "Subscriptions Overview"
    _transient = True
    _compared_figures = ("new_mrr", "churned_mrr", "net_mrr")
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="subscription_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )

    # KPI cards
    mrr = Monetary(description="MRR", store=False, currency_field="currency")
    arr = Monetary(description="ARR", store=False, currency_field="currency")
    active_count = Integer(description="Active Subscriptions", store=False)
    trial_count = Integer(description="On Trial", store=False)
    past_due_count = Integer(description="Past Due", store=False)
    new_mrr = Monetary(description="New MRR", store=False, currency_field="currency",
                       hint="MRR added in the period by new, reactivated and expanded subscriptions.")
    churned_mrr = Monetary(description="Churned MRR", store=False, currency_field="currency",
                           hint="MRR lost in the period to cancelled and shrunk subscriptions.")
    net_mrr = Monetary(description="Net New MRR", store=False, currency_field="currency",
                       hint="What the period added to MRR, after what it lost.")

    # Charts
    mrr_trend = JSON(description="MRR Trend", store=False)
    subscriptions_by_state = JSON(description="Subscriptions by Status", store=False)
    mrr_movement = JSON(description="MRR Movement", store=False)

    # Worklists
    upcoming_renewals = JSON(description="Upcoming Renewals", store=False)
    at_risk = JSON(description="At Risk", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        company_ids = env.active_company_ids

        defaults.update(await cls._compute_all_kpis(
            env, company_ids, period=defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        env = env_ctx.get()
        metrics = await self._compute_all_kpis(env, env.active_company_ids,
                                               period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute_all_kpis(cls, env, company_ids=None, period="This Month"):
        # Money is added up in the overview's currency: a subscription's MRR (and each MRR
        # log entry) is in ITS currency, and adding a dollar subscription to a euro one as
        # plain numbers is a figure no one can read. The database does the adding, so no
        # subscription or log row is loaded just to be summed.
        Subscription = get_model("Subscription")
        MrrLog = get_model("SubscriptionMrrLog")
        currency = await get_user_company_currency(None)

        company_filter = Q(company__id__in=company_ids) if company_ids else Q()
        today = await company_today()
        month_start = today.replace(day=1)

        active = company_filter & Q(state="Active")
        past_due = active & Q(billing_status__in=["Past Due", "Suspended"])

        total_mrr = await Subscription.filter(active).sum("mrr", in_currency=currency)

        # MRR movement in the period (and the period before) from the log. The movement
        # chart breaks down the chosen period's own figures, so it keeps the current window's.
        current = await reporting_period(period)
        movements = {}

        async def figures(window):
            by_event = await MrrLog.filter(
                company_filter & Q(date__gte=window.start) & Q(date__lt=window.end)
            ).sum_by("mrr_delta", "event_type", in_currency=currency)
            gained = sum(by_event.get(kind, 0.0) for kind in cls._MRR_GAINED)
            lost = sum(by_event.get(kind, 0.0) for kind in cls._MRR_LOST)
            movements[(window.start, window.end)] = by_event
            # The lost movements are logged as negative deltas. "Churned MRR" is how much
            # was lost, so it reads as a positive amount (and a rise in it is the bad
            # direction, `goodWhen: down` on its card); only the net may be negative.
            return {"new_mrr": gained, "churned_mrr": -lost, "net_mrr": gained + lost}

        compared_figures = await compared(period, figures)
        by_event = movements[(current.start, current.end)]
        new_mrr = by_event.get("New", 0.0) + by_event.get("Reactivation", 0.0)
        expansion = by_event.get("Expansion", 0.0)
        contraction = by_event.get("Contraction", 0.0)
        churned = by_event.get("Churn", 0.0)

        # MRR trend: net movement per month over the last 6 months.
        months = [month_start - relativedelta(months=i) for i in range(5, -1, -1)]
        by_month = await (
            MrrLog.filter(
                company_filter & Q(date__gte=months[0]) & Q(date__lt=month_start + relativedelta(months=1))
            )
            .annotate(month=DateTrunc("month", "date"))
            .sum_by("mrr_delta", "month", in_currency=currency)
        )
        by_month = {key.date() if isinstance(key, datetime) else key: value for key, value in by_month.items()}
        trend = [
            {"month": format_localized(m, "%b %Y"), "net": round(by_month.get(m, 0.0), 2)}
            for m in months
        ]

        states = ["Trial", "Active", "Paused", "Cancelled"]
        state_rows = await (
            Subscription.filter(company_filter & Q(state__in=states))
            .order_by()
            .annotate(count=Count("id"))
            .group_by("state")
            .all()
        )
        counts = {row["state"]: int(row["count"]) for row in state_rows}
        by_state = [{"state": state, "count": counts.get(state, 0)} for state in states]

        movement = [
            {"movement": "New", "amount": round(new_mrr, 2)},
            {"movement": "Expansion", "amount": round(expansion, 2)},
            {"movement": "Contraction", "amount": round(contraction, 2)},
            {"movement": "Churn", "amount": round(churned, 2)},
        ]

        # Upcoming renewals — active subs billing within 30 days. Each row's amount is
        # put into the overview's currency, since the list shows it with that symbol.
        horizon = today + relativedelta(days=30)
        upcoming = await (
            Subscription.filter(
                active & Q(next_invoice_date__gte=today) & Q(next_invoice_date__lte=horizon)
            )
            .prefetch_related("contact")
            .order_by("next_invoice_date ASC")
            .limit(10)
            .all()
        )
        upcoming_rows = [
            {
                "id": s.id,
                "code": s.code,
                "customer": s.contact.display_name if s.contact else "",
                "date": format_localized(s.next_invoice_date, "%d %b") if s.next_invoice_date else "",
                "amount": round(
                    await amount_in(s.next_invoice_amount, s.currency_id, currency, s.company_id, required=False),
                    2,
                ),
            }
            for s in upcoming
        ]

        at_risk = await Subscription.filter(past_due).prefetch_related("contact").limit(10).all()
        at_risk_rows = [
            {
                "id": s.id,
                "code": s.code,
                "customer": s.contact.display_name if s.contact else "",
                "attempts": s.dunning_attempts,
                "amount": round(await amount_in(s.mrr, s.currency_id, currency, s.company_id, required=False), 2),
            }
            for s in at_risk
        ]

        return {
            "mrr": total_mrr,
            "arr": total_mrr * 12.0,
            "active_count": await Subscription.filter(active).count(),
            "trial_count": await Subscription.filter(company_filter & Q(state="Trial")).count(),
            "past_due_count": await Subscription.filter(past_due).count(),
            **compared_figures,
            "mrr_trend": trend,
            "subscriptions_by_state": by_state,
            "mrr_movement": movement,
            "upcoming_renewals": upcoming_rows,
            "at_risk": at_risk_rows,
        }

    # The log movements each card adds up: a gain is a new, reactivated or expanded
    # subscription; a loss is one cancelled or shrunk. Read by the figures AND the
    # click-through, so a card opens exactly the movements it counted.
    _MRR_GAINED = ("New", "Reactivation", "Expansion")
    _MRR_LOST = ("Churn", "Contraction")

    async def _view_movements(self, kinds):
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="subscription_mrr_movement_action", global_filter=(
            f"Q(event_type__in={list(kinds)!r}) & Q(date__gte={window.start.isoformat()!r})"
            f" & Q(date__lt={window.end.isoformat()!r})"))

    async def action_view_new_mrr(self):
        """The MRR movements the period's New MRR was counted from."""
        return await self._view_movements(self._MRR_GAINED)

    async def action_view_churned_mrr(self):
        """The MRR movements the period's Churned MRR was counted from."""
        return await self._view_movements(self._MRR_LOST)

    async def action_view_net_mrr(self):
        """Every MRR movement in the period."""
        return await self._view_movements(self._MRR_GAINED + self._MRR_LOST)

    async def action_open_subscription(self, item_id=None, **kwargs):
        """Open the subscription behind a row of the overview lists."""
        if not item_id:
            raise UserError("No subscription specified.")
        return await get_action(identifier="subscription_action", model="Subscription", record_id=item_id)

    async def action_new_subscription(self):
        return await get_action(
            identifier="subscription_action",
            model="Subscription",
            record_id="new",
        )

    async def action_view_active(self):
        return await get_action(
            identifier="subscription_action",
            global_filter="Q(state='Active')",
        )

    async def action_view_trials(self):
        return await get_action(
            identifier="subscription_action",
            global_filter="Q(state='Trial')",
        )

    async def action_view_past_due(self):
        return await get_action(
            identifier="subscription_action",
            global_filter="Q(state='Active') & Q(billing_status__in=['Past Due','Suspended'])",
        )
