# SPDX-License-Identifier: Apache-2.0
from datetime import date

from fullfinity.engine.base import *
from fullfinity.engine.jinja_filters import format_localized
from fullfinity.engine.context import env_ctx
from fullfinity.engine.utils import round_money
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.currency_convert import amount_in
from fullfinity.engine.Q import DateTrunc


class PayrollOverview(Model):
    """Payroll at a glance — a transient dashboard of the latest pay run's figures, what's
    still waiting to be processed, the cost trend and a breakdown of pay components, with
    click-through to the underlying records. Values are computed on load (transient models
    don't persist)."""

    _verbose_name = "Payroll Overview"
    _transient = True

    # Currency for formatting the monetary KPIs/charts.
    currency = ManyToOne(
        "Currency",
        related_name="payroll_overviews",
        description="Currency",
        store=False,
        on_delete="SET NULL",
        # The company being acted for — the one answer to "which company?", so the
        # figures read in its currency wherever the overview is opened.
        default=lambda self: get_user_company_currency(self),
    )

    # --- headline KPIs (latest run + pending backlog) ---
    pending_payslips = Integer(description="Pending Payslips", store=False)
    # Locked but not settled — the money the company has committed to and not yet moved.
    # Spans every run, not just the latest: a straggler from two months ago is exactly
    # what this is meant to surface.
    outstanding_net = Monetary(description="Outstanding Pay", store=False, currency_field="currency")
    latest_paid = Monetary(description="Paid (Latest Run)", store=False, currency_field="currency")
    latest_gross = Monetary(description="Gross (Latest Run)", store=False, currency_field="currency")
    latest_net = Monetary(description="Net Pay (Latest Run)", store=False, currency_field="currency")
    latest_employer = Monetary(description="Employer Contributions (Latest Run)", store=False, currency_field="currency")

    # --- charts ---
    cost_trend = JSON(description="Payroll Cost Trend", store=False)
    by_component_type = JSON(description="Latest Run by Component Type", store=False)

    # --- lists ---
    recent_runs = JSON(description="Recent Pay Runs", store=False)
    pending_list = JSON(description="Payslips to Process", store=False)
    unpaid_list = JSON(description="Awaiting Payment", store=False)
    # Salary due BEFORE time off starts — on a date of its own, not with any run.
    leave_advances_due = Integer(description="Leave Advances Due", store=False)
    leave_advance_list = JSON(description="Leave Salary Advances", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()

        metrics = await cls._compute(env, company_ids=env.active_company_ids)
        defaults.update(metrics)
        return defaults

    async def _compute(cls, env, company_ids=None):
        # Every figure is read through the ORM, so payroll's access rules decide what it
        # counts — a figure computed in raw SQL would total payslips the reader may not
        # open. Money is added up in the overview's currency: a payslip's amounts are in
        # ITS currency, and adding them across currencies as plain numbers is a figure no
        # one can read.
        Payslip = get_model("Payslip")
        PayslipRun = get_model("PayslipRun")
        currency = await get_user_company_currency(None)

        cid = Q(company__id__in=company_ids) if company_ids else Q()
        m = {}

        # Anything still Draft (batch or off-cycle) is waiting to be computed.
        m["pending_payslips"] = await Payslip.filter(cid & Q(state="Draft")).count()

        # The most recent batch drives the headline figures.
        # A bare empty Q() on its own compiles to invalid SQL, so no selection means no filter.
        runs = PayslipRun.filter(cid) if company_ids else PayslipRun.filter()
        latest = await runs.order_by("date_from DESC", "id DESC").first()
        if latest:
            slips = Payslip.filter(Q(run__id=latest.id))
            m["latest_gross"] = round_money(await slips.sum("gross", in_currency=currency), currency)
            m["latest_net"] = round_money(await slips.sum("net", in_currency=currency), currency)
            m["latest_employer"] = round_money(await slips.sum("employer_cost", in_currency=currency), currency)
            m["latest_paid"] = round_money(await slips.sum("amount_paid", in_currency=currency), currency)
        else:
            m["latest_gross"] = m["latest_net"] = m["latest_employer"] = 0.0
            m["latest_paid"] = 0.0

        # Locked but not settled, across every run.
        m["outstanding_net"] = round_money(
            await Payslip.filter(
                cid & Q(state="Locked") & Q(payment_status__in=["Unpaid", "Partially Paid"])
            ).sum("amount_due", in_currency=currency),
            currency,
        )

        m["by_component_type"] = await cls._by_component_type(latest.id if latest else None, currency)
        m["cost_trend"] = await cls._cost_trend(cid, currency)
        m["recent_runs"] = await cls._recent_runs(runs, currency)
        m["pending_list"] = await cls._pending_list(cid, currency)
        m["unpaid_list"] = await cls._unpaid_list(cid, currency)
        advances = cls._open_leave_advances(cid)
        m["leave_advances_due"] = await advances.count()
        m["leave_advance_list"] = await cls._leave_advance_list(advances, currency)
        return m

    def _open_leave_advances(cls, filter_q):
        """Leave salary advances not yet paid in full — still to compute, lock or pay."""
        return get_model("Payslip").filter(
            filter_q & Q(settlement_type="Leave Advance")
            & Q(state__in=["Draft", "Computed", "Locked"])
            & Q(payment_status__in=["Unpaid", "Partially Paid"])
        )

    async def _leave_advance_list(cls, advances, currency):
        """Soonest due first: the order they have to be paid in."""
        slips = await (
            advances.prefetch_related("employee")
            .order_by("payment_due ASC", "id ASC")
            .limit(8)
            .all()
        )
        out = []
        for s in slips:
            due = s.payment_due
            out.append({
                "id": s.id,
                "employee": s.employee.name if s.employee else "—",
                "due": format_localized(due, "%d %b") if due else "—",
                "state": t("Overdue") if due and due < await company_today(s.company_id) else s.state,
                "net": await amount_in(s.net, s.currency_id, currency, s.company_id, required=False),
            })
        return out

    async def _by_component_type(cls, run_id, currency):
        if not run_id:
            return []
        amounts = await (
            get_model("PayslipLine")
            .filter(Q(payslip__run__id=run_id))
            .sum_by("amount", "component_type", in_currency=currency)
        )
        order = ["Base", "Allowance", "Deduction", "Employer Contribution"]
        return [{"type": t, "Amount": amounts[t]} for t in order if amounts.get(t)]

    async def _cost_trend(cls, filter_q, currency):
        today = await company_today()
        # First day of the month five months back → a rolling six-month window.
        year, month = today.year, today.month - 5
        while month <= 0:
            month += 12
            year -= 1
        start = date(year, month, 1)

        slips = (
            get_model("Payslip")
            .filter(filter_q & Q(date_from__gte=start))
            .annotate(month=DateTrunc("month", "date_from"))
        )
        gross = await slips.sum_by("gross", "month", in_currency=currency)
        net = await slips.sum_by("net", "month", in_currency=currency)
        gross = {(key.year, key.month): value for key, value in gross.items() if key}
        net = {(key.year, key.month): value for key, value in net.items() if key}

        month_names = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
        data = []
        y, mo = start.year, start.month
        for _ in range(6):
            data.append({
                "month": month_names[mo - 1],
                "Gross": gross.get((y, mo), 0.0),
                "Net": net.get((y, mo), 0.0),
            })
            mo += 1
            if mo > 12:
                mo = 1
                y += 1
        return data

    async def _recent_runs(cls, runs, currency):
        runs = await runs.order_by("date_from DESC", "id DESC").limit(6).all()
        if not runs:
            return []
        nets = await (
            get_model("Payslip")
            .filter(Q(run__id__in=[r.id for r in runs]))
            .sum_by("net", "run__id", in_currency=currency)
        )
        return [
            {
                "id": r.id,
                "name": r.name,
                "period": format_localized(r.date_from, "%b %Y") if r.date_from else "—",
                "state": r.state,
                "net": nets.get(r.id, 0.0),
            }
            for r in runs
        ]

    async def _pending_list(cls, filter_q, currency):
        slips = (
            await get_model("Payslip")
            .filter(filter_q & Q(state__in=["Draft", "Computed"]))
            .prefetch_related("employee")
            .order_by("date_from DESC", "id DESC")
            .limit(8)
            .all()
        )
        out = []
        for s in slips:
            d_from, d_to = s.date_from, s.date_to
            if d_from and d_to and (d_from.year, d_from.month) == (d_to.year, d_to.month):
                period = format_localized(d_from, "%b %Y")
            elif d_from:
                period = format_localized(d_from, "%b %Y")
            else:
                period = "—"
            out.append(
                {
                    "id": s.id,
                    "employee": s.employee.name if s.employee else "—",
                    "period": period,
                    "state": s.state or "—",
                    # Shown with the overview's currency symbol, so put into that currency.
                    "gross": await amount_in(s.gross, s.currency_id, currency, s.company_id, required=False),
                }
            )
        return out

    async def _unpaid_list(cls, filter_q, currency):
        """Who is still owed — the names the control account can never give you."""
        slips = (
            await get_model("Payslip")
            .filter(filter_q & Q(state="Locked") & Q(payment_status__in=["Unpaid", "Partially Paid"]))
            .prefetch_related("employee")
            .order_by("date_from ASC", "id ASC")
            .limit(8)
            .all()
        )
        out = []
        for s in slips:
            d_from = s.date_from
            out.append(
                {
                    "id": s.id,
                    "employee": s.employee.name if s.employee else "—",
                    "period": format_localized(d_from, "%b %Y") if d_from else "—",
                    "due": await amount_in(s.amount_due, s.currency_id, currency, s.company_id, required=False),
                }
            )
        return out

    # === quick actions ===
    async def action_open_run(self, item_id=None, **kwargs):
        """Open the pay run behind a row of the overview lists."""
        if not item_id:
            raise UserError("No pay run specified.")
        return await get_action(identifier="hr_payslip_run_action", model="PayslipRun", record_id=item_id)

    async def action_open_payslip(self, item_id=None, **kwargs):
        """Open the payslip behind a row of the overview lists."""
        if not item_id:
            raise UserError("No payslip specified.")
        return await get_action(identifier="hr_payslip_action", model="Payslip", record_id=item_id)

    async def action_new_run(self):
        return await get_action(identifier="hr_payslip_run_action", model="PayslipRun", record_id="new")

    async def action_view_runs(self):
        return await get_action(identifier="hr_payslip_run_action")

    async def action_view_pending(self):
        return await get_action(identifier="hr_payslip_action", global_filter="Q(state='Draft')")

    async def action_view_leave_advances(self):
        return await get_action(
            identifier="hr_payslip_action",
            global_filter="Q(settlement_type='Leave Advance') & Q(state__in=['Draft', 'Computed', 'Locked']) "
            "& Q(payment_status__in=['Unpaid', 'Partially Paid'])",
        )

    async def action_view_unpaid(self):
        return await get_action(
            identifier="hr_payslip_action",
            global_filter="Q(state='Locked') & Q(payment_status__in=['Unpaid', 'Partially Paid'])",
        )
