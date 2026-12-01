# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count


class QualityOverview(Model):
    """Quality Overview — a transient dashboard model rendered by a standard Dashboard-style
    Form view (Card KPIs + by-state / by-severity charts + a by-product / open-alerts
    CompactList), the same pattern as ``InventoryOverview``. All values are computed in
    ``_default_get`` since transient models don't persist and computed fields aren't triggered
    on form load. Company isolation is automatic: ``QualityCheck``/``QualityAlert`` carry a
    stored ``company`` field, so every read below is scoped to the active companies by the ORM.

    The checks to do, failures standing, blocked gates and open alerts are the state of things
    now. The pass rate and the alerts solved are activity, so they are for the chosen period
    (checks by the day their result was recorded, alerts by the day they were solved) and
    compared with the period before it.
    """

    _verbose_name = "Quality Overview"
    _transient = True
    _compared_figures = ("pass_rate", "solved_alerts")

    # --- Operational KPIs ---
    checks_todo = Integer(description="Checks To Do", store=False)
    checks_failed = Integer(description="Failed Checks", store=False)
    blocked_gates = Integer(description="Blocking Release", store=False)
    open_alerts = Integer(description="Open Alerts", store=False)
    critical_alerts = Integer(description="Critical / High", store=False)
    pass_rate = Float(description="Pass Rate", store=False,
                      hint="Checks that passed, of those whose result was recorded in the period.")
    control_points = Integer(description="Active Control Points", store=False)
    solved_alerts = Integer(description="Alerts Solved", store=False, hint="Alerts solved in the period.")

    # --- Charts ---
    checks_by_state = JSON(description="Checks by State", store=False)
    alerts_by_severity = JSON(description="Open Alerts by Severity", store=False)

    # --- Lists ---
    top_failing_products = JSON(description="Top Failing Products", store=False)
    recent_alerts = JSON(description="Open Alerts", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        defaults.update(await cls._compute_all_kpis(env, defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        for key, value in (await self._compute_all_kpis(env_ctx.get(), self.period or self._default_period)).items():
            setattr(self, key, value)

    async def _compute_all_kpis(cls, env, period=None):
        QualityCheck = get_model("QualityCheck")
        QualityAlert = get_model("QualityAlert")
        QualityControlPoint = get_model("QualityControlPoint")

        open_alert_states = ["New", "In Progress"]

        # --- Check counts (company isolation is automatic on the stored company field) ---
        todo = await QualityCheck.filter(state="To Do").count()
        failed = await QualityCheck.filter(Q(state="Fail") & Q(overridden=False)).count()
        passed = await QualityCheck.filter(state="Pass").count()

        blocked = await QualityCheck.filter(
            Q(is_mandatory=True)
            & Q(overridden=False)
            & Q(gate_policy="Block")
            & Q(state__in=["To Do", "Fail"])
        ).count()

        # --- Activity in the period, with the period before ---
        async def figures(window):
            dated = Q(checked_date__gte=window.start) & Q(checked_date__lt=window.end)
            period_passed = await QualityCheck.filter(dated & Q(state="Pass")).count()
            period_failed = await QualityCheck.filter(dated & Q(state="Fail") & Q(overridden=False)).count()
            graded = period_passed + period_failed
            return {
                "pass_rate": round((period_passed / graded) * 100, 1) if graded else 0.0,
                "solved_alerts": await QualityAlert.filter(
                    Q(state="Solved") & Q(solved_date__gte=window.start) & Q(solved_date__lt=window.end)
                ).count(),
            }

        # --- Alert counts ---
        open_alerts = await QualityAlert.filter(state__in=open_alert_states).count()
        critical = await QualityAlert.filter(
            Q(state__in=open_alert_states) & Q(severity__in=["High", "Critical"])
        ).count()
        control_points = await QualityControlPoint.filter(active=True).count()

        return {
            **(await compared(period or cls._default_period, figures)),
            "checks_todo": todo,
            "checks_failed": failed,
            "blocked_gates": blocked,
            "open_alerts": open_alerts,
            "critical_alerts": critical,
            "control_points": control_points,
            "checks_by_state": [
                {"state": "To Do", "Count": todo},
                {"state": "Pass", "Count": passed},
                {"state": "Fail", "Count": failed},
            ],
            "alerts_by_severity": await cls._compute_alerts_by_severity(QualityAlert, open_alert_states),
            "top_failing_products": await cls._compute_top_failing_products(
                await reporting_period(period or cls._default_period)),
            "recent_alerts": await cls._compute_recent_alerts(QualityAlert, open_alert_states),
        }

    async def _compute_alerts_by_severity(cls, QualityAlert, open_alert_states):
        data = []
        for severity in ("Low", "Medium", "High", "Critical"):
            count = await QualityAlert.filter(
                Q(state__in=open_alert_states) & Q(severity=severity)
            ).count()
            if count:
                data.append({"severity": severity, "Count": count})
        return data

    async def _compute_top_failing_products(cls, window):
        """Top 5 products by number of failed (not overridden) checks recorded in the period —
        the same window as the Pass Rate beside it, so a product whose problem was fixed long
        ago drops off instead of heading the list for ever.

        Counted through the ORM like every other figure here, so it covers only the checks
        this user may read, in the selected companies — not every company's failures."""
        rows = await (
            get_model("QualityCheck")
            .filter(Q(state="Fail") & Q(overridden=False) & Q(product__isnull=False)
                    & Q(checked_date__gte=window.start) & Q(checked_date__lt=window.end))
            .order_by()
            .annotate(fails=Count("id"))
            .group_by("product__id")
            .all()
        )
        counts = {row["product__id"]: int(row["fails"]) for row in rows if row["product__id"]}
        top = sorted(counts, key=lambda product_id: counts[product_id], reverse=True)[:5]
        # The checks are live even when their product has since been archived, so the name
        # is read regardless of archiving.
        products = (
            {p.id: p for p in await get_model("Product").filter(Q(id__in=top)).include_archived().all()}
            if top
            else {}
        )
        return [
            {
                "id": product_id,
                "product": products[product_id].name if product_id in products else "Unknown",
                "fails": counts[product_id],
            }
            for product_id in top
        ]

    async def _compute_recent_alerts(cls, QualityAlert, open_alert_states):
        alerts = (
            await QualityAlert.filter(state__in=open_alert_states)
            .order_by("created_date DESC")
            .limit(8)
            .all()
        )
        return [
            {"id": a.id, "title": a.title, "severity": a.severity, "state": a.state}
            for a in alerts
        ]

    # === QUICK ACTIONS ===

    async def action_open_product(self, item_id=None, **kwargs):
        """Open the product behind a row of the overview lists."""
        if not item_id:
            raise UserError("No product specified.")
        return await get_action(identifier="product_action", model="Product", record_id=item_id)

    async def action_open_alert(self, item_id=None, **kwargs):
        """Open the quality alert behind a row of the overview lists."""
        if not item_id:
            raise UserError("No quality alert specified.")
        return await get_action(identifier="quality_alert_action", model="QualityAlert", record_id=item_id)

    async def action_new_alert(self):
        return await get_action(
            identifier="quality_alert_action",
            model="QualityAlert",
            record_id="new",
        )

    async def action_new_control_point(self):
        return await get_action(
            identifier="quality_control_point_action",
            model="QualityControlPoint",
            record_id="new",
        )

    # === DRILL-DOWNS ===

    async def action_view_todo(self):
        return await get_action(
            identifier="quality_check_action",
            global_filter="Q(state='To Do')",
        )

    async def action_view_failed(self):
        return await get_action(
            identifier="quality_check_action",
            global_filter="Q(state='Fail') & Q(overridden=False)",
        )

    async def action_view_blocked(self):
        return await get_action(
            identifier="quality_check_action",
            global_filter=(
                "Q(is_mandatory=True) & Q(overridden=False) & Q(gate_policy='Block') "
                "& Q(state__in=['To Do','Fail'])"
            ),
        )

    async def action_view_open_alerts(self):
        return await get_action(
            identifier="quality_alert_action",
            global_filter="Q(state__in=['New','In Progress'])",
        )

    async def action_view_critical(self):
        return await get_action(
            identifier="quality_alert_action",
            global_filter="Q(state__in=['New','In Progress']) & Q(severity__in=['High','Critical'])",
        )

    async def action_view_solved(self):
        """The alerts the period's Alerts Solved counted."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(
            identifier="quality_alert_action",
            global_filter=(
                f"Q(state='Solved') & Q(solved_date__gte={window.start.isoformat()!r})"
                f" & Q(solved_date__lt={window.end.isoformat()!r})"
            ),
        )

    async def action_view_control_points(self):
        return await get_action(identifier="quality_control_point_action")
