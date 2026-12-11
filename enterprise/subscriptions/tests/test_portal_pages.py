# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The subscription's portal pages.

* fullfinity/fullfinity#383 — the summary says what the subscription costs each period
  ("$100.00 every year"), whatever its state. It showed MRR as "Monthly", which is 0 through a
  trial, beside lines that plainly cost more; a trial now names its First Charge.
* fullfinity/fullfinity#378 — Change Plan (and the other self-service pages) render INSIDE the
  portal, under the subscription they are opened from: the portal's layout and breadcrumb, and
  its theme roles rather than fixed light colours.
* fullfinity/fullfinity#395 — the Cancel page names the plan, says when a trial ends, and makes
  keeping the subscription the primary button.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_portal_pages
"""

import json
import re
from unittest import mock

from fullfinity.engine.base import as_company, get_model
from fullfinity.enterprise.subscriptions.routes.subscription_portal import SubscriptionPortalController
from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase
from fullfinity.modules.core.routes.web import WebController
from fullfinity.modules.portal.routes.portal import PortalController
from fullfinity.modules.portal.utils.view_renderer import render_portal_detail_view


class _Req:
    def __init__(self, path):
        self.query_params = {}
        self.cookies = {}
        self.headers = {}
        self.url = type("_Url", (), {"path": path})()


class _Composed(SubscriptionPortalController, PortalController, WebController):
    pass


class TestSubscriptionPortalPages(SubscriptionTestBase):
    async def _trial(self):
        sub = await self._make_sub(plan=self.annual, price=100.0)
        await sub.action_confirm()
        return await get_model("Subscription").filter(id=sub.id).first()

    def _controller(self, sub):
        controller = _Composed()

        async def scoped(record_id, action_name):
            return sub

        patch = mock.patch.object(controller, "_get_scoped_subscription", scoped)
        patch.start()
        self.addCleanup(patch.stop)
        return controller

    async def _summary(self, controller, sub):
        """The detail page's summary fields, by label, as the portal renders them."""
        doc_config = (await controller._get_portal_documents())["subscriptions"]
        view = doc_config["detail_view"]
        record, data = await controller._load_record_for_view(
            get_model("Subscription").filter(id=sub.id), view)
        view_data = await render_portal_detail_view(view, record, data, "Subscription")
        return {field["label"]: field for field in view_data["info_panel"]
                if field["value"] is not None}

    async def test_a_trial_shows_what_it_costs_each_period_and_when_it_is_first_charged(self):
        with as_company(self.company.id):
            sub = await self._trial()
            self.assertEqual(sub.state, "Trial")
            self.assertEqual(sub.mrr, 0.0, "MRR is revenue: nothing during a trial")
            self.assertAlmostEqual(sub.price_per_period, 100.0)
            self.assertEqual(sub.billing_period_label, "every year")

            controller = self._controller(sub)
            summary = await self._summary(controller, sub)

        self.assertNotIn("Monthly", summary)
        self.assertNotIn("MRR", summary)
        price = summary["Price"]
        self.assertEqual(price["widget"], "Monetary")
        self.assertAlmostEqual(price["value"], 100.0)
        self.assertEqual(price["suffix"], " every year")
        # A trial's next invoice is its first charge, and is called that.
        self.assertIn("First Charge", summary)
        self.assertNotIn("Next Invoice", summary)

    async def test_an_active_subscription_shows_its_price_and_next_invoice(self):
        with as_company(self.company.id):
            sub = await self._make_sub(price=40.0)
            await sub.action_confirm()
            sub = await get_model("Subscription").filter(id=sub.id).first()
            self.assertEqual(sub.state, "Active")
            summary = await self._summary(self._controller(sub), sub)

        self.assertAlmostEqual(summary["Price"]["value"], 40.0)
        self.assertEqual(summary["Price"]["suffix"], " every month")
        self.assertIn("Next Invoice", summary)
        self.assertNotIn("First Charge", summary)

    async def test_the_summary_prints_the_price_with_its_currency_and_period(self):
        self.act_as(await self.ensure_admin_user())
        with as_company(self.company.id):
            sub = await self._trial()
            controller = self._controller(sub)
            response = await controller.portal_document_detail(
                _Req(f"/portal/subscriptions/{sub.id}"), "subscriptions", sub.id)
        html = response.body.decode()
        amount = re.search(r'class="portal-doc-amount-value">([^<]*)</span>', html)
        self.assertIsNotNone(amount, "the price is the summary's figure")
        self.assertIn("$", amount.group(1))
        self.assertIn("100", amount.group(1))
        self.assertTrue(amount.group(1).endswith(" every year"), amount.group(1))

    async def test_change_plan_renders_inside_the_portal_under_its_subscription(self):
        self.act_as(await self.ensure_admin_user())
        with as_company(self.company.id):
            sub = await self._trial()
            await self.monthly.update(currency=self.usd.id)
            await self.annual.update(switch_plans=[["set", [self.monthly.id]]])
            controller = self._controller(sub)
            response = await controller.subscription_change_plan_page(
                _Req(f"/portal/subscriptions/{sub.id}/change-plan"), sub.id)
            label = await sub.get_display_name()
        html = response.body.decode()

        # The portal's own page: its layout, and the breadcrumb back through the subscription.
        self.assertIn('class="portal-main"', html)
        crumb = re.search(r'<nav data-anchor="portal_breadcrumb".*?</nav>', html, re.S).group(0)
        self.assertIn('href="/portal"', crumb)
        self.assertIn('href="/portal/subscriptions"', crumb)
        self.assertIn(f'href="/portal/subscriptions/{sub.id}"', crumb)
        self.assertIn(label if not sub.name else sub.name, crumb)
        self.assertIn('<span class="portal-breadcrumb-current">Change Plan</span>', crumb)
        # Not a standalone document with fixed light colours of its own.
        self.assertEqual(html.lower().count("<!doctype html"), 1)
        self.assertNotIn("#f5f5f5", html)
        self.assertNotIn("background:var(--theme-surface,#fff)", html)

        # The same island and props as before.
        mount = re.search(r"data-component=\"ChangePlanPreview\"\s+data-props='([^']*)'", html)
        self.assertIsNotNone(mount)
        props = json.loads(mount.group(1).replace("&#34;", '"').replace("&#39;", "'")
                           .replace("&quot;", '"').replace("&amp;", "&"))
        self.assertEqual(props["subId"], sub.id)
        self.assertTrue(props["trial"])
        self.assertEqual(props["currentPlan"], "Annual")
        self.assertIn(self.monthly.id, [plan["id"] for plan in props["plans"]])

    async def test_pause_and_cancel_render_inside_the_portal(self):
        self.act_as(await self.ensure_admin_user())
        with as_company(self.company.id):
            sub = await self._make_sub()
            await sub.action_confirm()
            sub = await get_model("Subscription").filter(id=sub.id).first()
            controller = self._controller(sub)
            with mock.patch.object(type(sub), "_assert_portal_self_service",
                                   new=mock.AsyncMock(return_value=None)):
                response = await controller.subscription_cancel_page(
                    _Req(f"/portal/subscriptions/{sub.id}/cancel"), sub.id)
        html = response.body.decode()
        self.assertIn('class="portal-main"', html)
        self.assertIn('<span class="portal-breadcrumb-current">Cancel</span>', html)
        self.assertIn("Cancel your subscription", html)
        self.assertIn("Keep My Subscription", html)

    async def _cancel_page(self, sub):
        controller = self._controller(sub)
        with mock.patch.object(type(sub), "_assert_portal_self_service",
                               new=mock.AsyncMock(return_value=None)):
            response = await controller.subscription_cancel_page(
                _Req(f"/portal/subscriptions/{sub.id}/cancel"), sub.id)
        return response.body.decode()

    async def test_cancelling_a_trial_says_when_it_ends_and_names_the_plan(self):
        """fullfinity/fullfinity#395 — a trial's Cancel page said only "Nothing is billed after
        you cancel": not what was being cancelled, nor that the trial runs to its end."""
        self.act_as(await self.ensure_admin_user())
        with as_company(self.company.id):
            sub = await self._trial()
            self.assertEqual(sub.state, "Trial")
            html = await self._cancel_page(sub)
        self.assertIn("Your trial of Annual continues until", html)
        self.assertNotIn("Nothing is billed after you cancel", html)

    async def test_cancel_is_never_the_primary_button(self):
        """fullfinity/fullfinity#395 — staying is the primary action; cancelling is the quieter
        one, so the irreversible choice is not the one the page pushes."""
        self.act_as(await self.ensure_admin_user())
        with as_company(self.company.id):
            html = await self._cancel_page(await self._trial())
        self.assertIsNotNone(re.search(r'class="portal-btn portal-btn-primary"[^>]*>\s*Keep My Subscription', html))
        self.assertIsNotNone(re.search(r'class="portal-btn portal-btn-secondary">\s*Cancel Subscription', html))
