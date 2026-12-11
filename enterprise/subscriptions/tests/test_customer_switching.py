# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What a customer may switch to themselves, and when it happens (fullfinity/fullfinity#377).

* HOW OFTEN it is billed — the whole subscription — changes with Change Plan, offered only the
  plans its plan lists under Customers Can Switch To (`RecurringPlan.switch_plans`). None
  listed: no Change Plan button, and a plan posted anyway is refused.
* WHAT A LINE SELLS changes with the line's Change, offered only the products its product lists
  (`Product.subscription_switch_to`); the other lines stay as they are.
* Either way the customer does not pick when: a change that costs more starts now, the
  difference charged for the rest of the period; one that costs less starts when the period they
  paid for ends. A trial changes at once — nothing paid to protect.

Run with:
    ./fullfinity-server -c config.yaml test --module subscriptions -k test_customer_switching
"""

import uuid
from types import SimpleNamespace
from unittest import mock

from fullfinity.engine.base import AccessError, UserError, get_model
from fullfinity.enterprise.subscriptions.tests.test_change_plan import ChangePlanBase
from fullfinity.enterprise.subscriptions.tests.test_portal_pages import _Composed
from fullfinity.modules.portal.utils.view_renderer import render_portal_detail_view


class _Form(dict):
    def get(self, key, default=None):
        value = super().get(key, default)
        return None if value is None else str(value)


class TestCustomerSwitching(ChangePlanBase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        u = uuid.uuid4().hex[:6]
        premium = await get_model("Product").create(
            name="Premium Fee", default_code=f"PRE-{u}", category=cls.category.id,
            sale_price=80.0, sale_allowed=True, is_subscription=True)
        await premium.update(sale_taxes=[["set", [cls.tax.id]]])
        cls.premium = await get_model("ProductVariant").filter(product=premium.id).first()
        cls.elsewhere = await cls._plan("Another Product", "Month", base=5.0, seat=1.0)

    def _controller(self, sub):
        controller = _Composed()

        async def scoped(record_id, action_name):
            return sub

        patch = mock.patch.object(controller, "_get_scoped_subscription", scoped)
        patch.start()
        self.addCleanup(patch.stop)
        return controller

    @staticmethod
    def _request(**form):
        async def read():
            return _Form(form)
        return SimpleNamespace(form=read)

    async def _offers(self, plan, *targets):
        await plan.update(switch_plans=[["set", [p.id for p in targets]]])

    async def _swappable(self, variant, *targets):
        template = await get_model("Product").filter(id=variant.product_id).first()
        await template.update(subscription_switch_to=[["set", [t.id for t in targets]]])

    async def _portal_methods(self, sub):
        controller = self._controller(sub)
        doc_config = (await controller._get_portal_documents())["subscriptions"]
        record, data = await controller._load_record_for_view(
            get_model("Subscription").filter(id=sub.id), doc_config["detail_view"])
        view_data = await render_portal_detail_view(
            doc_config["detail_view"], record, data, "Subscription")
        return {action["method"] for action in view_data["actions"]}

    # ------------------------------------------------------------------ which plans

    async def test_change_plan_offers_only_the_plans_the_plan_lists(self):
        await self._offers(self.team)
        sub = await self._subscribe(self.team)
        self.assertEqual(await sub.customer_plan_choices(), [])
        self.assertFalse((await self._reload(sub)).customer_may_change_plan)
        self.assertNotIn("action_portal_change_plan", await self._portal_methods(sub),
                         "nothing to switch to: no Change Plan button")

        await self._offers(self.team, self.business, self.team_yearly)
        sub = await self._reload(sub)
        self.assertEqual({p.id for p in await sub.customer_plan_choices()},
                         {self.business.id, self.team_yearly.id})
        self.assertTrue(sub.customer_may_change_plan)
        self.assertIn("action_portal_change_plan", await self._portal_methods(sub))

        # A plan the company sells, but not one this plan lists, is refused — by the model and
        # by the portal's own routes, whatever is posted.
        with self.assertRaises(UserError):
            await sub.customer_change_plan(self.elsewhere.id)
        controller = self._controller(sub)
        with self.assertRaises(AccessError):
            await controller.subscription_change_plan_submit(
                self._request(plan=self.elsewhere.id, quantity=5), sub.id)
        preview = await controller.subscription_change_plan_preview(
            self._request(plan=self.elsewhere.id), sub.id)
        self.assertEqual(preview.status_code, 400)
        self.assertEqual((await self._reload(sub)).recurring_plan_id, self.team.id)

    # ------------------------------------------------------------------ when a plan change happens

    async def test_a_plan_that_costs_more_starts_now(self):
        await self._offers(self.team, self.business)
        sub = await self._subscribe(self.team, seats=5)
        mark = await self._last_doc_id(sub)

        preview = await sub.customer_preview_plan_change(self.business.id)
        self.assertEqual(preview["timing"], "Now")
        self.assertTrue(preview["prorated"])
        outcome = await sub.customer_change_plan(self.business.id)

        sub = await self._reload(sub)
        self.assertEqual(outcome["timing"], "Now")
        self.assertEqual(sub.recurring_plan_id, self.business.id)
        self.assertIsNone(sub.scheduled_plan_id)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(inv.total_amount, preview["amount_now"])

    async def test_a_plan_that_costs_less_starts_when_the_paid_period_ends(self):
        await self._offers(self.business, self.team)
        sub = await self._subscribe(self.business, seats=5)
        mark = await self._last_doc_id(sub)

        preview = await sub.customer_preview_plan_change(self.team.id)
        self.assertEqual(preview["timing"], "At Period End")
        self.assertEqual(preview["amount_now"], 0.0)
        self.assertEqual(preview["takes_effect"], sub.current_period_end.isoformat())
        outcome = await sub.customer_change_plan(self.team.id)

        sub = await self._reload(sub)
        self.assertTrue(outcome["scheduled"])
        self.assertEqual(sub.recurring_plan_id, self.business.id, "kept until the period ends")
        self.assertEqual(sub.scheduled_plan_id, self.team.id)
        self.assertEqual(await self._docs(sub, "Credit Note", mark), [], "nothing credited now")

    async def test_a_longer_period_is_compared_by_the_day(self):
        # A year of Team Yearly (500 + 100 a seat) costs less by the day than twelve months of
        # Team (50 + 10 a seat): it waits for the month that was paid for.
        await self._offers(self.team, self.team_yearly)
        sub = await self._subscribe(self.team, seats=5)
        preview = await sub.customer_preview_plan_change(self.team_yearly.id)
        self.assertEqual(preview["timing"], "At Period End")

    async def test_a_trial_changes_plan_at_once(self):
        trial_business = await self._plan("Business Trial", "Month", base=80.0, seat=15.0,
                                          trial_days=14)
        await self._offers(trial_business, self.team)
        sub = await self._subscribe(trial_business, seats=3)
        self.assertEqual(sub.state, "Trial")

        outcome = await sub.customer_change_plan(self.team.id)

        sub = await self._reload(sub)
        self.assertEqual(outcome["timing"], "Now")
        self.assertEqual(sub.recurring_plan_id, self.team.id, "a cheaper plan, but nothing paid")
        self.assertIsNone(sub.scheduled_plan_id)

    # ------------------------------------------------------------------ swapping one line

    async def test_a_line_offers_only_the_products_its_product_lists(self):
        sub = await self._subscribe(self.team, seats=5)
        base = self._line(sub, self.base)
        await self._swappable(self.base)
        self.assertIsNone(await sub.line_change_choices(base),
                          "a fixed fee with nothing to swap to has no Change")
        self.assertFalse((await get_model("SubscriptionLine").filter(id=base.id).first())
                         .portal_changeable)

        await self._swappable(self.base, self.premium)
        choices = await sub.line_change_choices(base)
        self.assertEqual([c["product"].id for c in choices["products"]],
                         [self.base.id, self.premium.id])
        with self.assertRaises(UserError):
            await sub.customer_change_line(base, product=self.setup.id)

    async def test_a_dearer_product_is_swapped_now_and_the_other_lines_stay(self):
        await self._swappable(self.base, self.premium)
        sub = await self._subscribe(self.team, seats=5)
        base, seats = self._line(sub, self.base), self._line(sub, self.seat)
        mark = await self._last_doc_id(sub)

        preview = await sub.customer_preview_line_change(base, product=self.premium.id)
        self.assertEqual(preview["timing"], "Now")
        outcome = await sub.customer_change_line(base, product=self.premium.id)

        sub = await self._reload(sub)
        self.assertEqual(outcome["timing"], "Now")
        swapped = next(line for line in sub.lines if line.id == base.id)
        self.assertEqual(swapped.product_id, self.premium.id)
        self.assertAlmostEqual(swapped.unit_price, 80.0, msg="priced as the new product")
        kept = next(line for line in sub.lines if line.id == seats.id)
        self.assertEqual((kept.product_id, kept.quantity), (self.seat.id, 5))
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertAlmostEqual(inv.total_amount, preview["amount_now"])

    async def test_a_cheaper_product_waits_for_the_period_end_and_is_billed_from_then(self):
        await self._swappable(self.base, self.premium)
        await self._swappable(self.premium, self.base)
        sub = await self._subscribe(self.team, seats=5)
        base = self._line(sub, self.base)
        await sub.customer_change_line(base, product=self.premium.id)
        sub = await self._reload(sub)
        line = next(l for l in sub.lines if l.id == base.id)
        mark = await self._last_doc_id(sub)

        preview = await sub.customer_preview_line_change(line, product=self.base.id)
        self.assertEqual(preview["timing"], "At Period End")
        self.assertEqual(preview["amount_now"], 0.0)
        outcome = await sub.customer_change_line(line, product=self.base.id)

        self.assertTrue(outcome["scheduled"])
        line = await get_model("SubscriptionLine").filter(id=base.id).first()
        self.assertEqual(line.product_id, self.premium.id, "kept until the period ends")
        self.assertEqual(line.scheduled_product_id, self.base.id)
        self.assertIn("Base Fee", line.scheduled_change)
        self.assertEqual(await self._docs(sub, "Credit Note", mark), [], "nothing credited now")

        # The next period is billed with the line as the customer chose it.
        sub = await self._reload(sub)
        await sub._bill_period()
        line = await get_model("SubscriptionLine").filter(id=base.id).first()
        self.assertEqual(line.product_id, self.base.id)
        self.assertIsNone(line.scheduled_product_id)
        [inv] = await self._docs(sub, "Customer Invoice", mark)
        self.assertIn(self.base.id, [l.product_id for l in inv.lines])
        self.assertNotIn(self.premium.id, [l.product_id for l in inv.lines])

    async def test_keeping_the_line_calls_off_a_scheduled_change(self):
        await self._swappable(self.base, self.premium)
        await self._swappable(self.premium, self.base)
        sub = await self._subscribe(self.team, seats=5)
        base = self._line(sub, self.base)
        await sub.customer_change_line(base, product=self.premium.id)
        sub = await self._reload(sub)
        await sub.customer_change_line(base, product=self.base.id)
        line = await get_model("SubscriptionLine").filter(id=base.id).first()
        self.assertEqual(line.scheduled_product_id, self.base.id)

        outcome = await (await self._reload(sub)).customer_change_line(line, product=self.premium.id)

        self.assertTrue(outcome["kept"])
        line = await get_model("SubscriptionLine").filter(id=base.id).first()
        self.assertIsNone(line.scheduled_product_id)
        self.assertFalse(line.scheduled_change)

    async def test_fewer_seats_wait_for_the_period_end(self):
        sub = await self._subscribe(self.team, seats=5)
        seats = self._line(sub, self.seat)
        outcome = await sub.customer_change_line(seats, quantity=3)
        self.assertTrue(outcome["scheduled"])
        line = await get_model("SubscriptionLine").filter(id=seats.id).first()
        self.assertEqual((line.quantity, line.scheduled_quantity), (5, 3))

    # ------------------------------------------------------------------ the scheduled unit

    async def _unit(self, name):
        return await get_model("UoM").create(name=f"{name} {uuid.uuid4().hex[:4]}", rounding=1.0)

    async def test_a_scheduled_quantity_is_counted_in_the_line_unit(self):
        sub = await self._subscribe(self.team, seats=5)
        seats = self._line(sub, self.seat)
        await sub.customer_change_line(seats, quantity=3)

        line = await get_model("SubscriptionLine").filter(id=seats.id).first()
        await line.fetch_related("uom")
        self.assertTrue(line.uom_id)
        self.assertEqual(line.scheduled_uom.id, line.uom_id)
        self.assertIn(f"3 {line.uom.display_name}", line.scheduled_change)

    async def test_a_scheduled_product_brings_its_own_unit(self):
        packs = await self._unit("Packs")
        packed = await get_model("Product").create(
            name="Seat Pack", default_code=f"PCK-{uuid.uuid4().hex[:6]}", category=self.category.id,
            sale_price=5.0, sale_allowed=True, is_subscription=True, uom=packs.id)
        pack = await get_model("ProductVariant").filter(product=packed.id).first()
        await self._swappable(self.seat, pack)
        sub = await self._subscribe(self.team, seats=5)
        seats = self._line(sub, self.seat)
        await sub.customer_change_line(seats, product=pack.id, quantity=2)

        line = await get_model("SubscriptionLine").filter(id=seats.id).first()
        self.assertEqual(line.scheduled_product_id, pack.id, "a cheaper product waits")
        self.assertEqual(line.scheduled_uom.id, packs.id, "counted in the unit the line will have")
        self.assertIn(f"2 {packs.display_name}", line.scheduled_change)

        # When the period ends the line takes that unit, so the two agree.
        await (await self._reload(sub))._bill_period()
        line = await get_model("SubscriptionLine").filter(id=seats.id).first()
        self.assertEqual((line.uom_id, line.quantity), (packs.id, 2))

    async def test_the_switch_list_set_on_a_variant_is_the_products(self):
        await self.seat.update(subscription_switch_to=[["set", [self.premium.id]]])
        template = await get_model("Product").filter(id=self.seat.product_id).prefetch_related(
            "subscription_switch_to").first()
        self.assertEqual([v.id for v in template.subscription_switch_to], [self.premium.id])
        variant = await get_model("ProductVariant").filter(id=self.seat.id).prefetch_related(
            "subscription_switch_to").first()
        self.assertEqual([v.id for v in variant.subscription_switch_to], [self.premium.id])
