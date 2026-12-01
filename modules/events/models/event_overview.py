# SPDX-License-Identifier: Apache-2.0
"""Transient Events overview dashboard — KPIs + an interactive registration
cross-filter for the whole app.

Opened from the Events root menu. Shapes registrations into a dimension/row
dataset the reusable ``ChartList`` widget aggregates and cross-filters entirely
client-side, so there is no server round-trip per click.

Registrations, confirmations and the check-in rate are activity, so they are for the chosen
period and compared with the period before, and the analysis breaks down the registrations
made in the period; the event counts and seats are the state of things now.
"""

from fullfinity.engine.base import *
from fullfinity.engine.periods import compared, period as reporting_period


class EventOverview(Model):
    _verbose_name = "Events Overview"
    _transient = True
    _compared_figures = ("registrations", "confirmed_registrations", "checkin_rate")

    upcoming_events = Integer(default=0, store=False, description="Upcoming Events")
    published_events = Integer(default=0, store=False, description="Published Events")
    registrations = Integer(default=0, store=False, description="Registrations",
                            hint="Registrations made in the period.")
    confirmed_registrations = Integer(default=0, store=False, description="Confirmed",
                                      hint="Registrations made in the period that are confirmed or attended.")
    seats_available_total = Integer(default=0, store=False, description="Seats Available")
    checkin_rate = Float(default=0.0, store=False, description="Check-in Rate",
                         hint="Of the confirmed registrations for events that started in the period, the share checked in.")

    analysis = JSON(store=False, description="Analysis")   # {dimensions, rows}

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults.update(await cls._compute(defaults.get("period") or cls._default_period))
        return defaults

    @Model.ui_effect("period")
    async def on_period_change(self):
        for key, value in (await self._compute(self.period or self._default_period)).items():
            setattr(self, key, value)

    async def _compute(cls, period="Last 30 Days"):
        from datetime import datetime

        Event = get_model("Event")
        Registration = get_model("Registration")

        now = utc_now()
        events = await Event.filter().all()
        upcoming = sum(1 for e in events if e.date_begin and e.date_begin >= now and e.state != "Cancelled")
        published = sum(1 for e in events if e.state in ("Published", "Ongoing"))
        seats_available = sum(
            e.seats_available for e in events
            if e.seats_limited and e.state in ("Published", "Ongoing")
        )

        # --- registrations (the period), with the period before ---
        confirmed_q = Q(state__in=["Confirmed", "Attended"])

        async def figures(window):
            made = Q(registered_on__gte=window.start) & Q(registered_on__lt=window.end)
            held = Q(event__date_begin__gte=window.start) & Q(event__date_begin__lt=window.end)
            expected = await Registration.filter(held & confirmed_q).count()
            attended = await Registration.filter(held & Q(state="Attended")).count()
            return {
                "registrations": await Registration.filter(made).count(),
                "confirmed_registrations": await Registration.filter(made & confirmed_q).count(),
                "checkin_rate": (attended / expected * 100.0) if expected else 0.0,
            }

        figures_for_period = await compared(period, figures)

        # The analysis breaks down the same registrations the Registrations card counts: those
        # made in the period.
        window = await reporting_period(period)
        registrations = await (
            Registration.filter(Q(registered_on__gte=window.start) & Q(registered_on__lt=window.end))
            .prefetch_related("event", "ticket").all()
        )

        rows = []
        for r in registrations:
            rows.append({
                "event": r.event.name if r.event else "—",
                "state": r.state,
                "ticket": r.ticket.name if r.ticket else "—",
                "source": r.source or "—",
            })

        def distinct(key):
            seen = []
            for row in rows:
                if row[key] not in seen:
                    seen.append(row[key])
            return seen

        dimensions = [
            {"key": "event", "title": "Event", "kind": "category", "options": distinct("event")},
            {"key": "state", "title": "Status", "kind": "category",
             "options": ["Draft", "Confirmed", "Attended", "Cancelled"]},
            {"key": "ticket", "title": "Ticket", "kind": "category", "options": distinct("ticket")},
            {"key": "source", "title": "Source", "kind": "category",
             "options": ["Website", "Backend", "Purchased", "Imported"]},
        ]

        return {
            "upcoming_events": upcoming,
            "published_events": published,
            **figures_for_period,
            "seats_available_total": seats_available,
            "analysis": {"dimensions": dimensions, "rows": rows},
        }

    # ------------------------------------------------------------------ actions
    async def action_new_event(self):
        return await get_action(identifier="events_action", record_id="new")

    async def action_view_upcoming(self):
        return await get_action(identifier="events_action", global_filter="Q(date_begin__gte=D('today'))")

    async def action_view_past(self):
        return await get_action(identifier="events_action", global_filter="Q(date_begin__lt=D('today'))")

    async def action_view_registrations(self):
        return await get_action(
            identifier="registrations_action", global_filter="Q(state__in=['Confirmed','Attended'])",
        )

    async def action_open_checkin(self):
        return await get_action(identifier="event_checkin_action")
