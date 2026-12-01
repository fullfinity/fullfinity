# SPDX-License-Identifier: Apache-2.0

from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Count, DateTrunc


class HelpdeskOverview(Model):
    """Support at a glance — a transient dashboard of the open ticket pipeline, the
    unassigned queue and recent throughput, with click-through to the underlying
    tickets. Values are computed on load (transient models don't persist), and
    recomputed when the team or the period changes.

    The queue cards are the state of things now; tickets solved are activity, so they are for
    the chosen period and compared with the period before it."""

    _verbose_name = "Helpdesk Overview"
    _transient = True
    _compared_figures = ("solved",)
    _default_period = "This Month"

    team = ManyToOne(
        "HelpdeskTeam",
        related_name="helpdesk_overviews",
        description="Team",
        store=False,
        on_delete="SET NULL",
        hint="Filter all metrics by team",
    )

    # --- queue KPIs ---
    open_tickets = Integer(description="Open Tickets", store=False)
    unassigned = Integer(description="Unassigned", store=False)
    urgent_open = Integer(description="Urgent Open", store=False)
    solved = Integer(description="Solved", store=False, hint="Tickets closed in the period.")

    # --- charts ---
    tickets_trend = JSON(description="Tickets Trend", store=False)
    tickets_by_stage = JSON(description="Open by Stage", store=False)

    # --- lists ---
    unassigned_tickets = JSON(description="Unassigned Tickets", store=False)
    oldest_open = JSON(description="Oldest Open Tickets", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        env = env_ctx.get()
        metrics = await cls._compute(env, team_id=None, company_ids=env.active_company_ids,
                                     period=defaults.get("period") or cls._default_period)
        defaults.update(metrics)
        return defaults

    @Model.ui_effect("team", "period")
    async def on_team_change(self):
        env = env_ctx.get()
        team_id = None
        if self.team:
            await self.fetch_related("team")
            team_id = self.team.id
        metrics = await self._compute(env, team_id=team_id, company_ids=env.active_company_ids,
                                      period=self.period or self._default_period)
        for key, value in metrics.items():
            setattr(self, key, value)

    async def _compute(cls, env, team_id=None, company_ids=None, period="This Month"):
        # Every figure is read through the ORM, so it counts only the tickets this user may
        # open (an agent restricted to their own tickets sees their own queue, not the
        # company's) and leaves archived ones out.
        Ticket = get_model("HelpdeskTicket")


        cid = Q(company__id__in=company_ids) if company_ids else Q()
        team_eq = Q(team__id=team_id) if team_id else Q()
        scope = cid & team_eq
        open_q = Q(active=True) & Q(stage__is_close=False)

        m = {}
        m["open_tickets"] = await Ticket.filter(scope & open_q).count()
        m["unassigned"] = await Ticket.filter(scope & open_q & Q(assigned_user__isnull=True)).count()
        m["urgent_open"] = await Ticket.filter(scope & open_q & Q(priority="Urgent")).count()

        # --- solved (the period), with the period before ---
        async def figures(window):
            return {"solved": await Ticket.filter(scope & cls._solved_in(window)).count()}

        m.update(await compared(period, figures))

        m["tickets_trend"] = await cls._trend(await reporting_period(period), scope)
        m["tickets_by_stage"] = await cls._by_stage(scope & open_q)

        m["unassigned_tickets"] = await cls._rows(scope & open_q & Q(assigned_user__isnull=True))
        m["oldest_open"] = await cls._rows(scope & open_q)
        return m

    async def _trend(cls, window, filter_q):
        """Tickets created across the period, by day, week or month."""
        rows = await (
            get_model("HelpdeskTicket")
            .filter(filter_q & Q(created_date__gte=window.start) & Q(created_date__lt=window.end))
            .order_by()
            .annotate(day=DateTrunc("day", "created_date"), total=Count("id"))
            .group_by("day")
            .all()
        )
        return window.trend({row["day"]: {"Created": int(row["total"])} for row in rows}, ("Created",))

    async def _by_stage(cls, filter_q):
        rows = await (
            get_model("HelpdeskTicket")
            .filter(filter_q)
            .order_by()
            .annotate(count=Count("id"))
            .group_by("stage__id")
            .all()
        )
        counts = {row["stage__id"]: int(row["count"]) for row in rows if row["stage__id"]}
        if not counts:
            return []
        stages = (
            await get_model("HelpdeskStage")
            .filter(Q(id__in=list(counts)))
            .order_by("sequence ASC", "id ASC")
            .all()
        )
        # One bar per stage NAME in pipeline order: teams that each have a "New" stage read
        # as one column, as they always have.
        by_name = {}
        for stage in stages:
            by_name[stage.name] = by_name.get(stage.name, 0) + counts.get(stage.id, 0)
        return [{"stage": name, "Count": count} for name, count in by_name.items() if count]

    async def _rows(cls, filter_q):
        tickets = (
            await get_model("HelpdeskTicket")
            .filter(filter_q)
            .prefetch_related("contact")
            .order_by("created_date ASC")
            .limit(10)
            .all()
        )
        return [
            {
                "id": t.id,
                "name": t.name,
                "customer": t.contact.name if t.contact else "—",
                "priority": t.priority or "—",
            }
            for t in tickets
        ]

    def _solved_in(cls, window):
        """Tickets closed within `window` — the card and its click-through read this one
        condition."""
        return Q(stage__is_close=True) & Q(closed_at__gte=window.start) & Q(closed_at__lt=window.end)

    # === quick actions ===
    async def action_open_ticket(self, item_id=None, **kwargs):
        """Open the ticket behind a row of the overview lists."""
        if not item_id:
            raise UserError("No ticket specified.")
        return await get_action(identifier="helpdesk_ticket_action", model="HelpdeskTicket", record_id=item_id)

    async def action_new_ticket(self):
        return await get_action(identifier="helpdesk_ticket_action", model="HelpdeskTicket", record_id="new")

    async def action_view_open(self):
        return await get_action(identifier="helpdesk_ticket_action", global_filter="Q(stage__is_close=False)")

    async def action_view_unassigned(self):
        return await get_action(
            identifier="helpdesk_ticket_action",
            global_filter="Q(stage__is_close=False) & Q(assigned_user__isnull=True)",
        )

    async def action_view_solved(self):
        """The tickets the period's Solved figure counted."""
        window = await reporting_period(self.period or self._default_period)
        return await get_action(identifier="helpdesk_ticket_action", global_filter=(
            f"Q(stage__is_close=True) & Q(closed_at__gte={window.start.isoformat()!r})"
            f" & Q(closed_at__lt={window.end.isoformat()!r})"))

    async def action_view_urgent(self):
        return await get_action(
            identifier="helpdesk_ticket_action",
            global_filter="Q(stage__is_close=False) & Q(priority='Urgent')",
        )
