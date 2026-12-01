# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class CrmOverview(Model):
    """CRM at a glance — a transient dashboard of the open opportunity pipeline, weighted
    value, recent wins and the activities that need attention, with click-through to the
    underlying opportunities. Values are computed on load (transient models don't
    persist), and recomputed when the salesperson or the period changes.

    The pipeline cards are the state of things now; opportunities won are activity, so they
    are for the chosen period and compared with the period before it."""

    _verbose_name = "CRM Overview"
    _transient = True
    _compared_figures = ("won",)
    _default_period = "This Month"

    currency = ManyToOne(
        "Currency",
        related_name="crm_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )
    user = ManyToOne(
        "User",
        related_name="crm_overviews",
        description="Salesperson",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by salesperson",
        filter="Q(groups__identifier='core_internal')",
    )

    # --- pipeline KPIs ---
    open_opps = Integer(description="Open Opportunities", store=False)
    pipeline_value = Monetary(description="Weighted Pipeline", store=False, currency_field="currency")
    won = Integer(description="Won", store=False, hint="Opportunities moved to a won stage in the period.")
    overdue_activities = Integer(description="Overdue Activities", store=False)

    # --- charts ---
    opps_trend = JSON(description="New Opportunities", store=False)
    pipeline_by_stage = JSON(description="Pipeline by Stage", store=False)

    # --- lists ---
    hot_opps = JSON(description="Top Opportunities", store=False)
    overdue_list = JSON(description="Overdue Activities", store=False)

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
        # Every figure is read through the ORM, so it counts only the opportunities this
        # user may open (a salesperson restricted to their own leads sees their own
        # pipeline, not the company's) and leaves archived ones out. Money is added up in
        # the overview's currency: a lead's expected revenue is in ITS currency, and adding
        # a dollar deal to a pound deal as plain numbers is a figure no one can read.
        Lead = get_model("CrmLead")
        currency = await get_user_company_currency(None)

        today = await company_today()

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        user_eq = Q(user__id=user_id) if user_id else Q()
        scope = cid & user_eq
        open_opp = (
            Q(type="Opportunity") & Q(active=True) & Q(stage__is_won=False) & Q(stage__is_lost=False)
        )

        m = {}
        m["open_opps"] = await Lead.filter(scope & open_opp).count()
        m["pipeline_value"] = await Lead.filter(scope & open_opp).sum("expected_revenue", in_currency=currency)

        # --- won (the period), with the period before ---
        async def figures(window):
            won = cls._won_in(window)
            return {"won": await Lead.filter(scope & won).count()}

        m.update(await compared(period, figures))
        # An activity is overdue when its date is before today — read against today now,
        # not from a stored label that is only as fresh as the last activity edit.
        overdue = Q(next_activity_date__lt=today)
        m["overdue_activities"] = await Lead.filter(scope & open_opp & overdue).count()

        m["opps_trend"] = await cls._trend(await reporting_period(period), scope & Q(type="Opportunity"))
        m["pipeline_by_stage"] = await cls._by_stage(scope & open_opp, currency)

        m["hot_opps"] = await cls._rows(scope & open_opp, "expected_revenue DESC", currency)
        m["overdue_list"] = await cls._rows(
            scope & open_opp & overdue, "next_activity_date ASC", currency
        )
        return m

    async def _trend(cls, window, filter_q):
        """Opportunities created across the period, by day, week or month."""
        rows = await (
            get_model("CrmLead")
            .filter(filter_q & Q(created_date__gte=window.start) & Q(created_date__lt=window.end))
            .order_by()
            .annotate(day=DateTrunc("day", "created_date"), total=Count("id"))
            .group_by("day")
            .all()
        )
        return window.trend({row["day"]: {"Opportunities": int(row["total"])} for row in rows},
                            ("Opportunities",))

    async def _by_stage(cls, filter_q, currency):
        by_stage = await (
            get_model("CrmLead")
            .filter(filter_q)
            .sum_by("expected_revenue", "stage__id", in_currency=currency)
        )
        if not by_stage:
            return []
        stages = (
            await get_model("CrmStage")
            .filter(Q(id__in=[sid for sid in by_stage if sid]))
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        # One bar per stage NAME in pipeline order: teams that each have a "Proposition"
        # stage read as one column, as they always have.
        values = {}
        for stage in stages:
            values[stage.name] = values.get(stage.name, 0.0) + by_stage.get(stage.id, 0.0)
        return [{"stage": name, "Value": value} for name, value in values.items() if value]

    async def _rows(cls, filter_q, order, currency):
        # The list shows its amounts with the overview's currency symbol, so each lead's
        # expected revenue is put into that currency first.
        leads = (
            await get_model("CrmLead")
            .filter(filter_q)
            .prefetch_related("contact")
            .order_by(order)
            .limit(10)
            .all()
        )
        return [
            {
                "id": l.id,
                "name": l.name,
                "customer": l.contact.name if l.contact else (l.company_name or "—"),
                "amount": await amount_in(
                    l.expected_revenue, l.currency_id, currency, l.company_id, required=False
                ),
            }
            for l in leads
        ]

    def _won_in(cls, window):
        """Opportunities that reached a won stage within `window` — the card and its
        click-through read this one condition."""
        return (
            Q(active=True) & Q(stage__is_won=True)
            & Q(date_stage_changed__gte=window.start) & Q(date_stage_changed__lt=window.end)
        )

    # === quick actions ===
    async def action_open_lead(self, item_id=None, **kwargs):
        """Open the opportunity behind a row of the overview lists."""
        if not item_id:
            raise UserError("No opportunity specified.")
        return await get_action(identifier="pipeline_action", model="CrmLead", record_id=item_id)

    async def action_new_opportunity(self):
        return await get_action(identifier="pipeline_action", model="CrmLead", record_id="new")

    async def action_view_pipeline(self):
        return await get_action(
            identifier="pipeline_action",
            global_filter="Q(type='Opportunity') & Q(stage__is_won=False) & Q(stage__is_lost=False)",
        )

    async def action_view_won(self):
        """The opportunities the period's Won figure counted."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="pipeline_action", global_filter=(
            f"Q(stage__is_won=True) & Q(date_stage_changed__gte={window.start.isoformat()!r})"
            f" & Q(date_stage_changed__lt={window.end.isoformat()!r})"))

    async def action_view_overdue(self):
        return await get_action(
            identifier="pipeline_action",
            global_filter="Q(type='Opportunity') & Q(next_activity_date__lt=D('today'))",
        )
