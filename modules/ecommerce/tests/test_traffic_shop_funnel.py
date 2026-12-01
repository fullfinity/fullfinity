# SPDX-License-Identifier: Apache-2.0
"""The shop on the Website app's Traffic screen: visits → carts started → orders placed.

The visits are the very figure the screen counts; carts and orders are the storefront's own, for
the same site and period. A cart merged away (cancelled) is not a second cart, and another site's
orders are not this site's.

Run: ./fullfinity-server -c config.yaml test --module ecommerce -k traffic_shop_funnel
"""
from datetime import timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.q_expression_utils import eval_q
from fullfinity.engine.testing import TestCase


class TestShopFunnel(TestCase):
    async def setUp(self):
        await super().setUp()
        company = await get_model("Company").filter().first()
        Website = get_model("Website")
        self.site = (await Website.create(name="Funnel Shop", code="funnel-shop", company=company.id))[0]
        self.other = (await Website.create(name="Other Shop", code="funnel-other", company=company.id))[0]
        self.contact = (await get_model("Contact").create(name="Funnel Shopper"))[0]
        # The site's own today, as the overview reads it — the machine's date is a day ahead east
        # of UTC between local and UTC midnight.
        today = await get_model("WebsiteTrafficOverview")._today(self.site.id)
        await get_model("WebsiteTrafficDay").create([
            {"website": self.site.id, "day": today, "views": 90, "visits": 40, "visitors": 35},
            {"website": self.site.id, "day": today - timedelta(days=35), "views": 20, "visits": 10, "visitors": 9},
        ])
        Order = get_model("SaleOrder")
        self.open_cart = await self._order(self.site, today)
        self.merged = await self._order(self.site, today, state="Cancelled")
        self.paid = [await self._order(self.site, today, state="Confirmed") for _ in range(2)]
        self.before = await self._order(self.site, today - timedelta(days=35), state="Confirmed")
        await self._order(self.other, today, state="Confirmed")
        self.Order = Order

    async def _order(self, website, day, state=None):
        Order = get_model("SaleOrder")
        order = (await Order.create(contact=self.contact.id, website=website.id, date=day, origin="Ecommerce",
                                    is_cart=state is None))[0]
        if state:
            await Order.filter(id=order.id).update(state=state, is_cart=False)
        return order

    async def test_visits_carts_and_orders_for_one_site(self):
        figures = await get_model("WebsiteTrafficOverview")._compute(self.site.id, "Last 30 Days")
        self.assertEqual((figures["visits"], figures["carts_started"], figures["orders_placed"]), (40, 3, 2))
        self.assertEqual(figures["conversion_rate"], 5.0)
        self.assertEqual(figures["conversion_rate_before"], 10.0)
        self.assertEqual([row["Count"] for row in figures["shop_funnel"]], [40, 3, 2])

    async def test_the_orders_card_opens_the_orders_it_counted(self):
        overview = await get_model("WebsiteTrafficOverview").new({}, True)
        overview.website = self.site
        action = await overview.action_view_shop_orders()
        opened = {row.id for row in await self.Order.filter(eval_q(action["global_filter"])).all()}
        self.assertEqual(opened, {order.id for order in self.paid})

    async def test_someone_who_cannot_see_orders_gets_traffic_without_the_funnel(self):
        from unittest import mock
        with mock.patch.object(get_model("SaleOrder"), "probe_access", lambda *args, **kwargs: False):
            figures = await get_model("WebsiteTrafficOverview")._compute(self.site.id, "Last 30 Days")
        self.assertEqual(figures["visits"], 40)
        self.assertIsNone(figures["shop_funnel"])
