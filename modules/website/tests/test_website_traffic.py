# SPDX-License-Identifier: Apache-2.0
"""Website traffic: what a visit is, what the page counter counts, and what the Traffic screen shows.

* Where a visit came from — source, channel, device — has one answer (`website.visits`).
* A view counts once per page per visitor per day, and the visitor once per SITE per day, so a
  person reading five pages is one visitor; the first page of a tab is a visit and an entry.
* Crawlers, staff and back-office paths are not counted; one address cannot flood the figures;
  nothing identifying is stored.
* Each website counts its own traffic, in days of its own time zone.
* The Traffic screen adds up exactly those rows, for the period against the one before, and every
  row it lists opens the days it counted.

Run: ./fullfinity-server -c config.yaml test --module website -k website_traffic
"""
import json
import types
from datetime import date, datetime, timedelta, timezone
from unittest import mock

from starlette.datastructures import URL

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase
from fullfinity.modules.website import visits

_ROUTES = "fullfinity.modules.website.routes.traffic"
_BROWSER = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/131.0 Safari/537.36"
_PHONE = "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) AppleWebKit/605.1.15 Mobile/15E148"


class TestWhereAVisitCameFrom(TestCase):
    def test_a_campaign_tag_names_the_source_and_its_medium_the_channel(self):
        where = visits.describe({"src": "Newsletter", "med": "email", "cmp": "November",
                                   "ref": "https://google.com/", "landing": "/pricing?x=1"})
        self.assertEqual((where["source"], where["channel"], where["campaign"], where["landing_path"]),
                         ("newsletter", "Email", "November", "/pricing"))
        self.assertEqual(visits.describe({"src": "facebook", "med": "cpc"})["channel"], "Paid")
        self.assertEqual(visits.describe({"src": "partner-site", "med": "banner-swap"})["channel"], "Campaign")

    def test_an_untagged_visit_is_placed_by_its_referring_site(self):
        cases = {
            "https://www.google.co.uk/search?q=erp": "Search",
            "https://duckduckgo.com/": "Search",
            "https://chatgpt.com/": "AI Assistants",
            "https://gemini.google.com/app": "AI Assistants",
            "https://t.co/abc": "Social",
            "https://m.facebook.com/": "Social",
            "https://news.ycombinator.com/item?id=1": "Social",
            "https://someones-blog.example/post": "Referral",
        }
        for referrer, channel in cases.items():
            self.assertEqual(visits.describe({"ref": referrer})["channel"], channel, referrer)

    def test_the_site_itself_is_not_a_source(self):
        where = visits.describe({"ref": "https://www.shop.example/cart"}, own_host="shop.example")
        self.assertEqual((where["source"], where["channel"], where["referrer"]), ("Direct", "Direct", ""))
        self.assertEqual(visits.describe({})["source"], "Direct")
        self.assertEqual(visits.describe("not a dict")["channel"], "Direct")

    def test_client_values_are_clipped(self):
        self.assertLessEqual(len(visits.describe({"src": "x" * 5000})["source"]), 120)

    def test_devices(self):
        self.assertEqual(visits.device_of(_BROWSER), "Desktop")
        self.assertEqual(visits.device_of(_PHONE), "Mobile")
        self.assertEqual(visits.device_of("Mozilla/5.0 (iPad; CPU OS 17_0 like Mac OS X)"), "Tablet")
        self.assertEqual(visits.device_of("Mozilla/5.0 (Linux; Android 13; SM-T870) Safari"), "Tablet")
        self.assertEqual(visits.device_of(""), "Unknown")

    def test_crawlers_and_scripts_are_bots(self):
        for agent in ("Googlebot/2.1", "facebookexternalhit/1.1", "curl/8.0", "python-httpx/0.27",
                      "Mozilla/5.0 HeadlessChrome/120", ""):
            self.assertTrue(visits.is_bot(agent), agent)
        self.assertFalse(visits.is_bot(_BROWSER))

    def test_only_pages_of_the_site_are_paths(self):
        self.assertEqual(visits.page_path("/shop/"), "/shop")
        self.assertEqual(visits.page_path("/"), "/")
        self.assertEqual(visits.page_path("/a?b=1#c"), "/a")
        for path in ("/app/sales", "/api/x", "/portal/orders", "/filestore/1", "//evil.example/x",
                     "relative", "", None):
            self.assertIsNone(visits.page_path(path), path)


class _Store:
    """The scratch store, in memory: the calls the counter makes, nothing more."""

    def __init__(self):
        self.data, self.counts = {}, {}

    async def get(self, key, default=None):
        return self.data.get(key, default)

    async def set(self, key, value, *, ttl=None):
        self.data[key] = value

    async def hit(self, key, limit, window):
        self.counts[key] = self.counts.get(key, 0) + 1
        return self.counts[key] > limit

    def lock(self, key, timeout=10.0):
        class _Lock:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                return False
        return _Lock()


class _Req:
    def __init__(self, body, *, site="", agent=_BROWSER, ip="203.0.113.7", host="traffic.example"):
        self._body = body
        self.headers = {"user-agent": agent, "host": host}
        self.query_params = {"website": site} if site else {}
        self.cookies = {}
        self.client = types.SimpleNamespace(host=ip)
        self.state = types.SimpleNamespace()
        self.url = URL(f"https://{host}/website/traffic")

    async def json(self):
        return self._body


class _TrafficCase(TestCase):
    async def setUp(self):
        await super().setUp()
        company = await get_model("Company").filter().first()
        Website = get_model("Website")
        self.site = (await Website.create(name="Traffic Site", code="traffic-site", company=company.id,
                                          timezone="UTC"))[0]
        self.other = (await Website.create(name="Other Site", code="traffic-other", company=company.id,
                                           timezone="UTC"))[0]
        self.store = _Store()
        env = types.SimpleNamespace(valstore=lambda name: self.store)
        for target, value in ((f"{_ROUTES}.env_ctx", types.SimpleNamespace(get=lambda: env)),
                              (f"{_ROUTES}.get_current_user_group_identifiers", lambda: set())):
            patcher = mock.patch(target, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def _controller(self):
        from fullfinity.modules.core.routes.web import WebController
        from fullfinity.modules.website.routes.traffic import WebControllerWebsiteTraffic
        from fullfinity.modules.website.routes.web_website import WebControllerWebsite

        class _ComposedWeb(WebControllerWebsiteTraffic, WebControllerWebsite, WebController):
            pass

        return _ComposedWeb()

    async def _view(self, path, site="traffic-site", **kwargs):
        body = {"path": path}
        body.update(kwargs.pop("body", {}))
        return await self._controller().count_page_view(_Req(body, site=site, **kwargs))

    async def _day(self, website=None):
        return await get_model("WebsiteTrafficDay").filter(website=(website or self.site).id).first()

    async def _page(self, path, website=None):
        return await get_model("WebsiteTrafficPage").filter(website=(website or self.site).id, path=path).first()


class TestThePageCounter(_TrafficCase):
    async def test_a_visitor_counts_once_per_page_and_once_for_the_site(self):
        await self._view("/pricing/")
        await self._view("/pricing")
        await self._view("/about")
        pricing, about, day = await self._page("/pricing"), await self._page("/about"), await self._day()
        self.assertEqual((pricing.views, pricing.visitors), (2, 1))
        self.assertEqual((about.views, about.visitors), (1, 1))
        # Three views by one person: one visitor for the site, not one per page.
        self.assertEqual((day.views, day.visitors), (3, 1))

    async def test_another_visitor_counts_again(self):
        await self._view("/", ip="203.0.113.7")
        await self._view("/", ip="198.51.100.9")
        await self._view("/", ip="198.51.100.9", agent=_PHONE)
        self.assertEqual((await self._page("/")).visitors, 3)
        self.assertEqual((await self._day()).visitors, 3)

    async def test_the_first_page_of_a_tab_is_a_visit_an_entry_and_a_source(self):
        await self._view("/blog/launch", agent=_PHONE, body={
            "first": True, "ref": "https://www.google.com/", "landing": "/blog/launch"})
        await self._view("/pricing", agent=_PHONE)
        visit = await get_model("WebsiteTrafficVisit").filter(website=self.site.id).first()
        self.assertEqual((visit.channel, visit.source, visit.device, visit.visits),
                         ("Search", "google.com", "Mobile", 1))
        self.assertEqual((await self._page("/blog/launch")).entries, 1)
        self.assertEqual((await self._page("/pricing")).entries, 0)
        self.assertEqual((await self._day()).visits, 1)

    async def test_campaign_tags_are_kept_together(self):
        for _ in range(2):
            await self._view("/", body={"first": True, "src": "newsletter", "med": "email", "cmp": "Spring"})
        visit = await get_model("WebsiteTrafficVisit").filter(website=self.site.id, campaign="Spring").first()
        self.assertEqual((visit.source, visit.medium, visit.channel, visit.visits), ("newsletter", "email", "Email", 2))

    async def test_each_website_counts_its_own_traffic(self):
        await self._view("/", site="traffic-site")
        await self._view("/", site="traffic-other")
        await self._view("/", site="traffic-other", ip="198.51.100.9")
        self.assertEqual((await self._day()).views, 1)
        self.assertEqual((await self._day(self.other)).views, 2)
        # The same person on two sites is a visitor of each.
        self.assertEqual((await self._day()).visitors, 1)
        self.assertEqual((await self._day(self.other)).visitors, 2)

    async def test_crawlers_back_office_paths_and_junk_are_not_counted(self):
        await self._view("/", agent="Googlebot/2.1")
        await self._view("/", agent="")
        await self._view("/app/sales")
        await self._view("not-a-path")
        await self._controller().count_page_view(_Req(["not", "an", "object"], site="traffic-site"))
        self.assertIsNone(await self._day())

    async def test_staff_browsing_their_own_site_are_not_visitors(self):
        with mock.patch(f"{_ROUTES}.get_current_user_group_identifiers", lambda: {"core_internal"}):
            await self._view("/")
        self.assertIsNone(await self._day())
        # A signed-in customer is a visitor like any other.
        with mock.patch(f"{_ROUTES}.get_current_user_group_identifiers", lambda: {"core_portal"}):
            await self._view("/")
        self.assertEqual((await self._day()).views, 1)

    async def test_one_address_cannot_flood_the_figures(self):
        with mock.patch(f"{_ROUTES}._VIEWS_PER_ADDRESS_PER_HOUR", 3):
            for _ in range(6):
                await self._view("/flood")
        self.assertEqual((await self._page("/flood")).views, 3)

    async def test_nothing_identifying_is_stored(self):
        await self._view("/about", body={"first": True, "ref": "https://example.org/"})
        # Not even the scratch keys (a two-day dedupe, an hour's rate limit) hold the address or
        # the browser; the tables have no column that could.
        scratch = json.dumps([self.store.data, list(self.store.counts)])
        self.assertNotIn("203.0.113.7", scratch)
        self.assertNotIn("Chrome", scratch)

    async def test_without_the_scratch_store_a_view_still_counts(self):
        class _Broken(_Store):
            async def hit(self, *args):
                raise ConnectionError("store down")
        self.store.__class__ = _Broken
        await self._view("/")
        self.assertEqual((await self._day()).views, 1)

    async def test_a_day_is_the_sites_own_day(self):
        await self.site.update(timezone="Pacific/Auckland")
        late_utc = datetime(2026, 3, 9, 23, 30, tzinfo=timezone.utc)   # already the 10th in Auckland
        with mock.patch(f"{_ROUTES}.utc_now", lambda: late_utc):
            await self._view("/")
        self.assertEqual((await self._day()).day, date(2026, 3, 10))


class TestTheTrafficScreen(_TrafficCase):
    async def _seed(self):
        # The site's own today, as the screen reads it — not the machine's date, which east of
        # UTC is already tomorrow between local and UTC midnight, putting the seed in the future.
        today = await get_model("WebsiteTrafficOverview")._today(self.site.id)
        Day, Page, Visit = (get_model(m) for m in ("WebsiteTrafficDay", "WebsiteTrafficPage", "WebsiteTrafficVisit"))
        await Day.create([
            {"website": self.site.id, "day": today, "views": 30, "visits": 10, "visitors": 8},
            {"website": self.site.id, "day": today - timedelta(days=3), "views": 10, "visits": 5, "visitors": 4},
            # The period before (the 30 days before the last 30): compared, not counted.
            {"website": self.site.id, "day": today - timedelta(days=40), "views": 20, "visits": 10, "visitors": 6},
            # Another site: counted only when every site is added up.
            {"website": self.other.id, "day": today, "views": 100, "visits": 50, "visitors": 40},
        ])
        await Page.create([
            {"website": self.site.id, "day": today, "path": "/", "views": 20, "visitors": 7, "entries": 8},
            {"website": self.site.id, "day": today, "path": "/pricing", "views": 16, "visitors": 5, "entries": 2},
            {"website": self.site.id, "day": today - timedelta(days=3), "path": "/pricing", "views": 5,
             "visitors": 3, "entries": 5},
        ])
        await Visit.create([
            {"website": self.site.id, "day": today, "channel": "Search", "source": "google.com",
             "device": "Desktop", "visits": 9},
            {"website": self.site.id, "day": today, "channel": "Email", "source": "newsletter", "medium": "email",
             "campaign": "Spring", "device": "Mobile", "visits": 6},
        ])

    async def test_figures_for_one_site_against_the_period_before(self):
        await self._seed()
        Overview = get_model("WebsiteTrafficOverview")
        figures = await Overview._compute(self.site.id, "Last 30 Days")
        self.assertEqual((figures["visitors"], figures["views"], figures["visits"]), (12, 40, 15))
        self.assertEqual((figures["visitors_before"], figures["views_before"], figures["visits_before"]), (6, 20, 10))
        self.assertEqual((figures["pages_per_visit"], figures["pages_per_visit_before"]), (2.7, 2.0))
        self.assertEqual([row["path"] for row in figures["top_pages"]], ["/pricing", "/"])
        self.assertEqual(figures["top_pages"][0]["views"], 21)
        self.assertEqual([(row["path"], row["entries"]) for row in figures["entry_pages"]], [("/", 8), ("/pricing", 7)])
        self.assertEqual([row["channel"] for row in figures["channels"]], ["Search", "Email"])
        self.assertEqual({row["device"] for row in figures["devices"]}, {"Desktop", "Mobile"})
        self.assertEqual([(row["source"], row["visits"]) for row in figures["sources"]],
                         [("google.com", 9), ("newsletter", 6)])
        self.assertEqual([(row["campaign"], row["visits"]) for row in figures["campaigns"]], [("Spring", 6)])
        # Every day of the period is a point on the chart, the quiet ones as zero.
        self.assertEqual(len(figures["trend"]), 30)
        self.assertEqual(sum(point["Page Views"] for point in figures["trend"]), 40)

    async def test_every_site_added_up(self):
        await self._seed()
        figures = await get_model("WebsiteTrafficOverview")._compute(None, "Last 30 Days")
        self.assertGreaterEqual(figures["views"], 140)

    async def test_longer_periods_draw_weeks_and_months(self):
        await self._seed()
        Overview = get_model("WebsiteTrafficOverview")
        self.assertLessEqual(len((await Overview._compute(self.site.id, "Last 90 Days"))["trend"]), 15)
        self.assertLessEqual(len((await Overview._compute(self.site.id, "Last 12 Months"))["trend"]), 13)

    async def test_no_traffic_draws_no_chart(self):
        figures = await get_model("WebsiteTrafficOverview")._compute(self.site.id, "Last 7 Days")
        self.assertEqual(figures["views"], 0)
        self.assertIsNone(figures["trend"])
        self.assertIsNone(figures["channels"])
        self.assertEqual(figures["top_pages"], [])

    async def test_a_row_opens_the_days_it_counted(self):
        await self._seed()
        overview = await get_model("WebsiteTrafficOverview").new({}, True)
        cases = (
            (overview.action_open_page, overview.top_pages[0]["id"], "WebsiteTrafficPage", 21, lambda r: r.views),
            (overview.action_open_entry_page, overview.entry_pages[0]["id"], "WebsiteTrafficPage", 8,
             lambda r: r.entries),
            (overview.action_open_source, overview.sources[0]["id"], "WebsiteTrafficVisit", 9, lambda r: r.visits),
            (overview.action_open_campaign, overview.campaigns[0]["id"], "WebsiteTrafficVisit", 6,
             lambda r: r.visits),
        )
        for opener, item_id, model, expected, measure in cases:
            action = await opener(item_id=item_id)
            rows = await get_model(model).filter(eval_q(action["global_filter"])).all()
            self.assertEqual(sum(measure(row) for row in rows), expected, opener.__name__)
        with self.assertRaises(Exception):
            await overview.action_open_page(item_id=999)
