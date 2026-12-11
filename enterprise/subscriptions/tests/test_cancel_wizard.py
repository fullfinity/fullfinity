# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""The Cancel wizard captures a churn reason at cancel time, so it flows into
the subscription AND the MRR-movement Churn event for reporting."""

from fullfinity.engine.base import get_model

from fullfinity.enterprise.subscriptions.tests.test_subscriptions import SubscriptionTestBase


class TestCancelWizard(SubscriptionTestBase):
    async def test_opener_returns_wizard_action(self):
        sub = await self._make_sub()
        action = await sub.action_open_cancel_wizard()
        self.assertEqual(action.get("type"), "wizard")
        self.assertEqual(action.get("model"), "SubscriptionCancelWizard")
        self.assertEqual(action["ctx"]["default_subscription"], sub.id)

    async def test_confirm_churns_with_reason_captured_on_log(self):
        Subscription = get_model("Subscription")
        Wizard = get_model("SubscriptionCancelWizard")
        Reason = get_model("SubscriptionCloseReason")
        MrrLog = get_model("SubscriptionMrrLog")

        reason = await Reason.filter(code="too_expensive").first()
        self.assertIsNotNone(reason, "baseline close reasons should be loaded from data/")

        sub = await self._make_sub()
        await sub.action_confirm()

        wizard = await Wizard.new(
            {"subscription": sub.id, "close_reason": reason.id, "note": "Switching vendors"}
        )
        result = await wizard.action_confirm()
        # `notify` is what the client dispatches on; a "success" type fell through to its
        # default branch and replaced this message with a generic one.
        self.assertEqual(result.get("type"), "notify")

        sub = await Subscription.filter(id=sub.id).prefetch_related("close_reason").first()
        self.assertEqual(sub.state, "Cancelled")
        self.assertTrue(sub.close_reason and sub.close_reason.code == "too_expensive")

        # The reason is captured on the Churn movement (not left null).
        churn = (
            await MrrLog.filter(subscription=sub.id, event_type="Churn")
            .prefetch_related("close_reason")
            .all()
        )
        self.assertEqual(len(churn), 1)
        self.assertTrue(churn[0].close_reason and churn[0].close_reason.code == "too_expensive")
