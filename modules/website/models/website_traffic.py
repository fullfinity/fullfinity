# SPDX-License-Identifier: Apache-2.0
"""A website's traffic, counted per site per day without cookies.

Three daily tables, each answering one question so no figure is ever a sum that double-counts:

- `WebsiteTrafficDay` — the site as a whole: views, visits, and visitors counted once per day
  across every page (a person reading five pages is one visitor, not five).
- `WebsiteTrafficPage` — each page: views, visitors to that page, and visits that began on it.
- `WebsiteTrafficVisit` — where visits came from: channel, source, campaign tags and device.

A visitor is never stored. The counter hashes a salt that changes every day with the visitor's
address and browser, in memory, and compares the hash through two-day scratch keys
(`env.valstore`) — so a visitor is counted once per page and once per site per day, and cannot be
recognised the next day or followed anywhere. No cookie is set and nothing personal is written to
a table, which is why a site using it needs no consent banner for it.

Back-office users and crawlers are not counted: a small site's figures would otherwise be mostly
its own staff's clicks.
"""
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx

from ..visits import CHANNELS, DEVICES


def _traffic_company(related_name):
    """The company whose site it is — the website's, never a second answer."""
    return ManyToOne("Company", related_field="website__company", store=False, on_delete="SET NULL",
                     related_name=related_name, description="Company")


class WebsiteTrafficDay(Model):
    _verbose_name = "Website Traffic"
    _name_field = "website"
    _order_by = ["day DESC"]
    _unique_together = [("website", "day")]

    website = ManyToOne("Website", required=True, on_delete="CASCADE", index=True,
                        related_name="traffic_days", description="Website")
    company = _traffic_company("website_traffic_days")
    day = Date(required=True, index=True, description="Day")
    views = Integer(default=0, description="Page Views")
    visits = Integer(default=0, description="Visits",
                     hint="Times someone arrived on the site: the first page of a browser tab.")
    # Blank is a fact here, not zero: days carried over from before site-wide counting existed
    # recorded visitors only per page, and a sum over pages counts one person once per page.
    visitors = Integer(nullable=True, description="Visitors",
                       hint="People on the site that day, each counted once however many pages they read. "
                            "Blank for days counted before site-wide visitors were recorded.")

    # ── Counting ────────────────────────────────────────────────────────────────────────────
    #
    # One view is up to three upserts. They are written as INSERT … ON CONFLICT DO UPDATE so
    # two views arriving at once both count: a read-then-write increment loses one of them.
    # Raw SQL, so every column is written here, and the website id is the one the request
    # resolved — no company filter applies to a write keyed on it.

    async def record_view(cls, website_id, day, path, *, new_page_visitor, new_site_visitor, visit=None):
        """Count one page view of `path` on `website_id` for `day`.

        `visit` is the attribution of the visit this view began (`visits.describe` + a
        `device`), or None when the visitor was already on the site.
        """
        env = env_ctx.get()
        starts = 1 if visit else 0
        await env.execute_sql(
            """
            INSERT INTO websitetrafficday (website_id, day, views, visits, visitors, created_date, updated_date)
            VALUES ($1, $2, 1, $3, $4, now(), now())
            ON CONFLICT (website_id, day) DO UPDATE
               SET views = websitetrafficday.views + 1,
                   visits = websitetrafficday.visits + EXCLUDED.visits,
                   visitors = COALESCE(websitetrafficday.visitors, 0) + EXCLUDED.visitors,
                   updated_date = now()
            """,
            website_id, day, starts, 1 if new_site_visitor else 0)
        await env.execute_sql(
            """
            INSERT INTO websitetrafficpage (website_id, day, path, views, visitors, entries, created_date, updated_date)
            VALUES ($1, $2, $3, 1, $4, $5, now(), now())
            ON CONFLICT (website_id, day, path) DO UPDATE
               SET views = websitetrafficpage.views + 1,
                   visitors = websitetrafficpage.visitors + EXCLUDED.visitors,
                   entries = websitetrafficpage.entries + EXCLUDED.entries,
                   updated_date = now()
            """,
            website_id, day, path, 1 if new_page_visitor else 0, starts)
        if visit:
            await env.execute_sql(
                """
                INSERT INTO websitetrafficvisit
                       (website_id, day, channel, source, medium, campaign, device, visits, created_date, updated_date)
                VALUES ($1, $2, $3, $4, $5, $6, $7, 1, now(), now())
                ON CONFLICT (website_id, day, channel, source, medium, campaign, device) DO UPDATE
                   SET visits = websitetrafficvisit.visits + 1, updated_date = now()
                """,
                website_id, day, visit["channel"], visit["source"], visit["medium"], visit["campaign"],
                visit["device"])


class WebsiteTrafficPage(Model):
    _verbose_name = "Page Traffic"
    _name_field = "path"
    _order_by = ["day DESC", "views DESC"]
    _unique_together = [("website", "day", "path")]

    website = ManyToOne("Website", required=True, on_delete="CASCADE", index=True,
                        related_name="traffic_pages", description="Website")
    company = _traffic_company("website_traffic_pages")
    day = Date(required=True, index=True, description="Day")
    path = Char(max_length=255, required=True, index=True, description="Page")
    views = Integer(default=0, description="Views")
    visitors = Integer(default=0, description="Visitors",
                       hint="People who viewed this page that day, each counted once.")
    entries = Integer(default=0, description="Entries",
                      hint="Visits that began on this page.")


class WebsiteTrafficVisit(Model):
    _verbose_name = "Traffic Source"
    _name_field = "source"
    _order_by = ["day DESC", "visits DESC"]
    _unique_together = [("website", "day", "channel", "source", "medium", "campaign", "device")]

    website = ManyToOne("Website", required=True, on_delete="CASCADE", index=True,
                        related_name="traffic_visits", description="Website")
    company = _traffic_company("website_traffic_visits")
    day = Date(required=True, index=True, description="Day")
    channel = Selection(choices=CHANNELS, required=True, default="Direct", index=True, description="Channel",
                        hint="The kind of place the visit came from.")
    source = Char(max_length=120, required=True, index=True, description="Source",
                  hint="The referring site, or the campaign's utm_source tag.")
    medium = Char(max_length=120, default="", description="Medium", hint="The campaign's utm_medium tag.")
    campaign = Char(max_length=120, default="", index=True, description="Campaign",
                    hint="The campaign's utm_campaign tag.", searchable=True)
    device = Selection(choices=DEVICES, required=True, default="Unknown", description="Device")
    visits = Integer(default=0, description="Visits")

