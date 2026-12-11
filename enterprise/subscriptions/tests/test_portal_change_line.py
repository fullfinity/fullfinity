# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The portal's Change on one subscription line (fullfinity/fullfinity#259): which lines offer
it and to what (`Subscription.line_change_choices`, the one answer for the page and the routes),
what the preview says, and how a confirmed change ends — done, or declined with nothing changed.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_portal_change_line
"""

import json
import uuid
from types import SimpleNamespace
from unittest import mock

from fullfinity.engine.base import MissingError, UserError, get_model
from fullfinity.enterprise.subscriptions.routes.subscription_portal import SubscriptionPortalController
from fullfinity.enterprise.subscriptions.tests.test_itemised_proration import ItemisedProrationBase
from fullfinity.modules.portal.utils.view_renderer import render_portal_lines


class _Form(dict):
    def get(self, key, default=None):
        value = super().get(key, default)
        return None if value is None else str(value)


class TestPortalChangeLine(ItemisedProrationBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # A second tier of the subscribed product: another variant of it.
        cls.tier = (await get_model("ProductVariant").create(
            product=cls.product.id, default_code=f"SUB-T-{uuid.uuid4().hex[:6]}",
            ctx={"skip_variant_merge": True}))[0]
        # Customers may move between the two (Customers Can Switch To).
        await cls.product.update(subscription_switch_to=[["set", [cls.variant.id, cls.tier.id]]])

    def _controller(self, sub):
        controller = SubscriptionPortalController.__new__(SubscriptionPortalController)

        async def scoped(record_id, action_name):
            self.assertEqual(action_name, "action_portal_change",
                             "the page and its routes ask about the row button's own action")
            return sub

        self._patch = mock.patch.object(controller, "_get_scoped_subscription", scoped)
        self._patch.start()
        self.addCleanup(self._patch.stop)
        return controller

    @staticmethod
    def _request(**form):
        async def read():
            return _Form(form)
        return SimpleNamespace(form=read)

    @staticmethod
    def _json(response):
        return json.loads(response.body)

    async def _reload_line(self, line):
        return await get_model("SubscriptionLine").filter(id=line.id).first()

    async def test_which_lines_offer_change_and_to_what(self):
        sub = await self._active(qty=2, price=30.0)
        line = await self._line(sub, self.variant)
        fixed = (await get_model("SubscriptionLine").create(
            subscription=sub.id, description="Onboarding support", charge_type="Recurring",
            quantity=1, unit_price=20.0))[0]
        setup = (await get_model("SubscriptionLine").create(
            subscription=sub.id, product=self.variant.id, description="Setup",
            charge_type="One-Time", quantity=1, unit_price=10.0))[0]

        choices = await sub.line_change_choices(line)
        self.assertEqual([c["product"].id for c in choices["products"]], [self.variant.id, self.tier.id])
        self.assertTrue(choices["quantity"])
        self.assertIsNone(await sub.line_change_choices(fixed), "a hand-written charge has no Change")
        self.assertIsNone(await sub.line_change_choices(setup), "a one-time charge has no Change")

        # The page draws Change on exactly those rows, linked to the line's own page.
        sub = await get_model("Subscription").filter(id=sub.id).first()
        lines = await render_portal_lines(
            {"name": "lines", "view": "subscription_line_portal_list"}, sub)
        drawn = {row["record"].id: row["actions"] for row in lines["rows"]}
        self.assertTrue(lines["row_actions"])
        self.assertEqual([a["link"] for a in drawn[line.id]],
                         [f"/portal/subscriptions/{sub.id}/lines/{line.id}/change"])
        self.assertEqual(drawn[fixed.id], [])
        self.assertEqual(drawn[setup.id], [])

        controller = self._controller(sub)
        with self.assertRaises(MissingError):
            await controller.subscription_change_line_page(self._request(), sub.id, fixed.id)

    async def test_the_preview_says_what_the_change_bills(self):
        sub = await self._active(qty=2, price=30.0)
        line = await self._line(sub, self.variant)
        controller = self._controller(sub)

        preview = self._json(await controller.subscription_change_line_preview(
            self._request(quantity=3), sub.id, line.id))

        self.assertTrue(preview["prorated"])
        self.assertFalse(preview["is_credit"])
        self.assertAlmostEqual(preview["amount_now"], 22.0)          # one unit, 20 of 30 days, + tax
        self.assertAlmostEqual(preview["new_recurring_amount"], 90.0)
        self.assertIsNone(preview["note"])
        self.assertEqual(await get_model("FinancialDocument").filter(
            subscription=sub.id, reference=f"{sub.code} proration").count(), 0, "a preview bills nothing")
        self.assertEqual((await self._reload_line(line)).quantity, 2)

    async def test_a_confirmed_change_is_made_and_billed(self):
        sub = await self._active(qty=2, price=30.0)
        line = await self._line(sub, self.variant)
        controller = self._controller(sub)

        answer = self._json(await controller.subscription_change_line_submit(
            self._request(quantity=3), sub.id, line.id))

        self.assertEqual(answer["status"], "done")
        self.assertEqual(answer["redirect"], f"/portal/subscriptions/{sub.id}")
        self.assertEqual((await self._reload_line(line)).quantity, 3)
        [inv] = await self._proration(sub, "Customer Invoice")
        self.assertAlmostEqual(inv.total_amount, 22.0)

    async def test_only_what_the_line_offers_may_be_asked_for(self):
        sub = await self._active(qty=2, price=30.0)
        line = await self._line(sub, self.variant)
        controller = self._controller(sub)
        with self.assertRaises(UserError):
            await controller.subscription_change_line_submit(
                self._request(product=self.storage.id), sub.id, line.id)
        with self.assertRaises(UserError):
            await controller.subscription_change_line_submit(
                self._request(quantity="0.5"), sub.id, line.id)
        self.assertEqual((await self._reload_line(line)).quantity, 2)

    async def test_a_declined_card_changes_nothing(self):
        Integration = get_model("Integration")
        integration = await Integration.create(
            name="Failing Gateway", integration_category="Online Payment",
            provides=await Integration.provides_commands("payments"), enabled=True)
        token = await get_model("PaymentToken").create(
            token_reference=f"tok_{uuid.uuid4().hex[:8]}", integration=integration.id,
            contact=self.customer.id, company=self.company.id,
            payment_method_type="card", state="Active", verification_status="Verified")
        sub = await self._active(qty=2, auto_charge=True, token=token)
        await sub.update(billing_status="Current", dunning_attempts=0)
        line = await self._line(sub, self.variant)
        controller = self._controller(sub)

        answer = self._json(await controller.subscription_change_line_submit(
            self._request(quantity=3), sub.id, line.id))

        self.assertEqual(answer["status"], "declined")
        self.assertEqual(answer["card_url"], f"/portal/subscriptions/{sub.id}/update-card")
        self.assertEqual((await self._reload_line(line)).quantity, 2, "the line is as it was")
        self.assertEqual(len(await self._proration(sub, "Customer Invoice")), 0, "nothing is billed")
        sub = await get_model("Subscription").filter(id=sub.id).first()
        self.assertEqual((sub.billing_status, sub.dunning_attempts), ("Current", 0),
                         "and nothing is chased")
