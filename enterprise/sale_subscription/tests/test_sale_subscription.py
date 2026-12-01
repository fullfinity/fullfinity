# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Confirming a quote with subscription products spins up subscriptions."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestSaleSubscriptionBridge(TestCase):
    async def _subscription_product(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        RecurringPlan = get_model("RecurringPlan")
        # In Arrears so confirming does not try to bill immediately (no journal setup).
        plan = await RecurringPlan.create(
            name="Bridge Monthly", code="bm", interval_count=1, interval_unit="Month",
            billing_timing="In Arrears", auto_post=False, auto_charge=False,
        )
        product = await Product.create(
            name="Bridge SaaS", track_inventory=False, sale_price=40.0,
            is_subscription=True, recurring_plan=plan.id,
        )
        variant = await ProductVariant.filter(product=product.id).first()
        return variant, plan

    async def test_confirm_spins_up_subscription(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Subscription = get_model("Subscription")

        variant, plan = await self._subscription_product()
        customer = await Contact.create(name="Bridge Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Bridge SaaS",
            product_variant=variant, quantity=3, unit_price=40.0,
        )

        await order.action_confirm()

        subs = await Subscription.filter(sale_order=order.id).prefetch_related("lines").all()
        self.assertEqual(len(subs), 1)
        sub = subs[0]
        self.assertEqual(len(sub.lines), 1)
        self.assertEqual(sub.lines[0].quantity, 3)
        self.assertEqual(sub.state, "Active")

    async def test_a_salesperson_confirming_starts_the_subscription(self):
        """A salesperson may read subscriptions, not create them — the subscription is a
        consequence of the confirmation they ARE allowed to make, so it must not be refused."""
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Subscription = get_model("Subscription")

        variant, plan = await self._subscription_product()
        customer = await get_model("Contact").create(name="Bridge Customer", is_customer=True)
        async with self.act_as_role("sales_user_group"):
            order = await SaleOrder.create(contact=customer)
            await SaleOrderLine.create(
                order=order, display_type="Product", description="Bridge SaaS",
                product_variant=variant, quantity=2, unit_price=40.0,
            )
            await order.action_confirm()

        sub = await Subscription.filter(sale_order=order.id).first()
        self.assertIsNotNone(sub)
        self.assertEqual(sub.state, "Active")

    async def test_non_subscription_order_creates_nothing(self):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Subscription = get_model("Subscription")

        product = await Product.create(name="One-Off Widget", track_inventory=False, sale_price=10.0)
        variant = await ProductVariant.filter(product=product.id).first()
        customer = await Contact.create(name="Plain Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="One-Off Widget",
            product_variant=variant, quantity=1, unit_price=10.0,
        )
        await order.action_confirm()
        subs = await Subscription.filter(sale_order=order.id).all()
        self.assertEqual(len(subs), 0)

    async def test_a_subscription_that_cannot_start_stays_draft_and_says_so(self):
        """action_confirm saves the subscription Active before its later steps; a failure in one
        of them used to leave it Active and half-started, with only a log line."""
        from unittest import mock

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Subscription = get_model("Subscription")
        variant, plan = await self._subscription_product()
        customer = await get_model("Contact").create(name="Stalled Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Bridge SaaS",
            product_variant=variant, quantity=1, unit_price=40.0,
        )

        async def failing(self, *args, **kwargs):
            raise RuntimeError("MRR log unavailable")

        with mock.patch.object(Subscription, "_log_mrr", failing):
            await order.action_confirm()

        sub = await Subscription.filter(sale_order=order.id).first()
        self.assertEqual(sub.state, "Draft", "left half-started instead of in Draft")
        notes = await get_model("Message").filter(
            model="SaleOrder", document=order.id, message_type="Note").all()
        self.assertTrue(any("MRR log unavailable" in (n.content or "") for n in notes))

    async def test_a_subscription_product_with_no_plan_refuses_to_confirm(self):
        """With no Default Plan there is nothing saying how often to bill. The line used to be
        skipped in silence: the order confirmed and no subscription was ever created or billed."""
        from fullfinity.engine.base import UserError

        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        product = await get_model("Product").create(
            name="Planless SaaS", track_inventory=False, sale_price=40.0, is_subscription=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        customer = await get_model("Contact").create(name="Planless Customer", is_customer=True)
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Planless SaaS",
            product_variant=variant, quantity=1, unit_price=40.0,
        )
        with self.assertRaises(UserError) as caught:
            await order.action_confirm()
        self.assertIn("Planless SaaS", str(caught.exception))
        self.assertFalse(await get_model("Subscription").filter(sale_order=order.id).exists())
