# SPDX-License-Identifier: Apache-2.0
"""The Website app's Traffic screen: visitors and page views over time, the pages people read
and land on, where visits come from and on what devices — for one site or all of them, for a
period, against the period just before it.

A transient dashboard computed when it opens and again when the site or period changes. Every
figure is read from the daily traffic tables through the ORM, so a reader sees only the sites of
the companies they have selected, and clicking a row opens exactly the days its number counted.
"""

from fullfinity.engine.action_builder import get_action
from fullfinity.engine.base import *
from fullfinity.engine.periods import compared, period as reporting_period
from fullfinity.engine.Q import Sum
from fullfinity.engine.utils import utc_now

from ..visits import CHANNELS, DEVICES

_TOP = 10


class WebsiteTrafficOverview(Model):
    _verbose_name = "Website Traffic Overview"
    _transient = True

    website = ManyToOne("Website", related_name="traffic_overviews", store=False, on_delete="SET NULL",
                        description="Website", hint="Leave blank to add up every site.")
    # Each with its value for the period before (`<figure>_before`), which the cards compare.
    _compared_figures = ("visitors", "views", "visits", "pages_per_visit")
    _default_period = "Last 30 Days"

    visitors = Integer(store=False, description="Visitors",
                       hint="People on the site, each counted once a day however many pages they read.")
    views = Integer(store=False, description="Page Views")
    visits = Integer(store=False, description="Visits",
                     hint="Times someone arrived on the site: the first page of a browser tab.")
    pages_per_visit = Float(store=False, description="Pages per Visit")

    trend = JSON(store=False, description="Visitors and Page Views")
    channels = JSON(store=False, description="Channels")
    devices = JSON(store=False, description="Devices")
    top_pages = JSON(store=False, description="Top Pages")
    entry_pages = JSON(store=False, description="Entry Pages")
    sources = JSON(store=False, description="Top Sources")
    campaigns = JSON(store=False, description="Campaigns")

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        # One site is the common case: preselect it, so the screen says which site it shows.
        sites = await get_model("Website").filter(active=True).limit(2).all()
        website_id = sites[0].id if len(sites) == 1 else None
        if website_id and not defaults.get("website"):
            defaults["website"] = sites[0]
        defaults.update(await cls._compute(website_id, defaults.get("period") or "Last 30 Days"))
        return defaults

    @Model.ui_effect("website", "period")
    async def on_filter_change(self):
        for key, value in (await self._compute(await self._website_id(), self.period or "Last 30 Days")).items():
            setattr(self, key, value)

    async def _website_id(self):
        """The site the screen is filtered to, or None for every site."""
        if not self.website:
            return None
        await self.fetch_related("website")
        return self.website.id

    # ── Figures ─────────────────────────────────────────────────────────────────────────────

    def _scope(cls, website_id, start, end):
        filter_q = Q(day__gte=start) & Q(day__lt=end)
        return filter_q & Q(website=website_id) if website_id else filter_q

    async def _today(cls, website_id):
        """Today on the site's own clock — or the company's day when adding up every site."""
        if website_id:
            from zoneinfo import ZoneInfo

            from fullfinity.modules.core.timezones import zone_name
            website = await get_model("Website").filter(id=website_id).first()
            if website is not None:
                try:
                    return utc_now().astimezone(ZoneInfo(zone_name(website.timezone))).date()
                except Exception:
                    return await company_today(website.company_id)
        return await company_today()

    async def _figures(cls, website_id, window):
        """The compared figures for one window: run for the period and for the one before it
        (`periods.compared`), so both are counted the same way. Extensions add theirs; call super()."""
        days = get_model("WebsiteTrafficDay").filter(cls._scope(website_id, window.start, window.end))
        views, visits = int(await days.sum("views")), int(await days.sum("visits"))
        return {"visitors": int(await days.sum("visitors")), "views": views, "visits": visits,
                "pages_per_visit": round(views / visits, 1) if visits else 0.0}

    async def _compute(cls, website_id, period):
        today = await cls._today(website_id)
        window = await reporting_period(period, today)
        start, end = window.start, window.end
        figures = await compared(period, lambda w: cls._figures(website_id, w), today=today)
        figures["trend"] = await cls._trend(website_id, window, start, end)
        figures["channels"] = await cls._by_visit(website_id, start, end, "channel", CHANNELS)
        figures["devices"] = await cls._by_visit(website_id, start, end, "device", DEVICES)
        figures["top_pages"] = await cls._pages(website_id, start, end, "views")
        figures["entry_pages"] = await cls._pages(website_id, start, end, "entries")
        figures["sources"] = await cls._sources(website_id, start, end)
        figures["campaigns"] = await cls._campaigns(website_id, start, end)
        return figures

    async def _trend(cls, website_id, window, start, end):
        """Visitors and page views across the period (`Period.trend` picks days, weeks or months)."""
        rows = await get_model("WebsiteTrafficDay").filter(cls._scope(website_id, start, end)).all()
        if not rows:
            return None
        visitors_label, views_label = t("Visitors"), t("Page Views")
        by_day = {}
        for row in rows:
            point = by_day.setdefault(row.day, {visitors_label: 0, views_label: 0})
            point[visitors_label] += row.visitors or 0
            point[views_label] += row.views
        return window.trend(by_day, (visitors_label, views_label))

    async def _by_visit(cls, website_id, start, end, dimension, order):
        rows = await (get_model("WebsiteTrafficVisit").filter(cls._scope(website_id, start, end))
                      .order_by().annotate(n=Sum("visits")).group_by(dimension).all())
        counts = {row[dimension]: int(row["n"] or 0) for row in rows}
        if not any(counts.values()):
            return None
        label = t("Visits")
        return [{dimension: t(value), label: counts[value]} for value in order if counts.get(value)]

    async def _pages(cls, website_id, start, end, measure):
        rows = await (get_model("WebsiteTrafficPage").filter(cls._scope(website_id, start, end))
                      .order_by().annotate(n_views=Sum("views"), n_visitors=Sum("visitors"),
                                           n_entries=Sum("entries"))
                      .group_by("path").all())
        key = f"n_{measure}"
        ranked = sorted((row for row in rows if row[key]), key=lambda row: (-int(row[key]), row["path"]))[:_TOP]
        return [{"id": i + 1, "path": row["path"], "views": int(row["n_views"] or 0),
                 "visitors": int(row["n_visitors"] or 0), "entries": int(row["n_entries"] or 0)}
                for i, row in enumerate(ranked)]

    async def _sources(cls, website_id, start, end):
        rows = await (get_model("WebsiteTrafficVisit").filter(cls._scope(website_id, start, end))
                      .order_by().annotate(n=Sum("visits")).group_by("source", "channel").all())
        ranked = sorted(rows, key=lambda row: (-int(row["n"] or 0), row["source"]))[:_TOP]
        return [{"id": i + 1, "source": row["source"], "channel": t(row["channel"]), "visits": int(row["n"] or 0)}
                for i, row in enumerate(ranked) if row["n"]]

    async def _campaigns(cls, website_id, start, end):
        rows = await (get_model("WebsiteTrafficVisit")
                      .filter(cls._scope(website_id, start, end) & ~Q(campaign=""))
                      .order_by().annotate(n=Sum("visits")).group_by("campaign", "source", "medium").all())
        ranked = sorted(rows, key=lambda row: (-int(row["n"] or 0), row["campaign"]))[:_TOP]
        return [{"id": i + 1, "campaign": row["campaign"], "source": row["source"], "medium": row["medium"],
                 "visits": int(row["n"] or 0)} for i, row in enumerate(ranked) if row["n"]]

    # ── Click-throughs ──────────────────────────────────────────────────────────────────────

    def _clicked(self, rows, item_id):
        """The row a list click names. Its id is its rank in the list the form holds, so the
        browser can only ask for a row the screen is showing."""
        try:
            wanted = int(item_id)
        except (TypeError, ValueError):
            wanted = None
        row = next((r for r in rows or [] if r.get("id") == wanted), None)
        if row is None:
            raise UserError(t("That row is no longer on the screen. Refresh it and try again."))
        return row

    async def _window_filter(self):
        website_id = await self._website_id()
        window = await reporting_period(self.period or "Last 30 Days", await self._today(website_id))
        start, end = window.start, window.end
        expression = f"Q(day__gte={start.isoformat()!r}) & Q(day__lt={end.isoformat()!r})"
        if website_id:
            expression += f" & Q(website={int(website_id)})"
        return expression

    async def action_view_days(self):
        return await get_action(identifier="website_traffic_day_action", global_filter=await self._window_filter())

    async def action_view_visits(self):
        return await get_action(identifier="website_traffic_visit_action", global_filter=await self._window_filter())

    async def action_view_pages(self):
        return await get_action(identifier="website_traffic_page_action", global_filter=await self._window_filter())

    async def _open_page(self, rows, item_id):
        row = self._clicked(rows, item_id)
        return await get_action(identifier="website_traffic_page_action",
                                global_filter=f"Q(path={row['path']!r}) & {await self._window_filter()}")

    async def action_open_page(self, item_id=None, **kwargs):
        """The days of views behind a "Top Pages" row."""
        return await self._open_page(self.top_pages, item_id)

    async def action_open_entry_page(self, item_id=None, **kwargs):
        """The days of visits behind an "Entry Pages" row."""
        return await self._open_page(self.entry_pages, item_id)

    async def action_open_source(self, item_id=None, **kwargs):
        """The days of visits behind a "Top Sources" row."""
        row = self._clicked(self.sources, item_id)
        return await get_action(identifier="website_traffic_visit_action",
                                global_filter=f"Q(source={row['source']!r}) & {await self._window_filter()}")

    async def action_open_campaign(self, item_id=None, **kwargs):
        """The days of visits behind a "Campaigns" row."""
        row = self._clicked(self.campaigns, item_id)
        return await get_action(identifier="website_traffic_visit_action", global_filter=(
            f"Q(campaign={row['campaign']!r}) & Q(source={row['source']!r}) & Q(medium={row['medium']!r})"
            f" & {await self._window_filter()}"))
