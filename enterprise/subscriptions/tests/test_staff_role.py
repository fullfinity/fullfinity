# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Recurring revenue is shown to the people given a Subscriptions role — not to every
employee. The ordinary staff group used to imply the Subscriptions user role, so a
warehouse clerk could open MRR Movement and Recurring Revenue."""
from fullfinity.engine.base import elevate, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestSubscriptionsStaffRole(TestCase):
    async def _staff_implies_role(self):
        Group = get_model("Group")
        with elevate():
            staff = await Group.filter(identifier="core_internal").prefetch_related("implied_groups").first()
            return "subscriptions_user" in {g.identifier for g in staff.implied_groups}

    async def test_staff_are_not_given_subscriptions(self):
        self.assertFalse(await self._staff_implies_role())

    async def test_a_plain_staff_user_cannot_read_subscriptions(self):
        async with self.act_as_role("core_internal"):
            for model in ("Subscription", "SubscriptionMrrLog"):
                self.assertFalse(get_model(model).probe_access("read"), model)

    async def test_upgrade_removes_the_link_an_existing_database_made(self):
        from fullfinity.enterprise.subscriptions.migrations import staff_no_longer_read_subscriptions

        Group = get_model("Group")
        with elevate():
            staff = await Group.filter(identifier="core_internal").first()
            role = await Group.filter(identifier="subscriptions_user").first()
            await staff.update(implied_groups=[["link", [role.id]]])
        self.assertTrue(await self._staff_implies_role())
        await staff_no_longer_read_subscriptions(env_ctx.get())
        self.assertFalse(await self._staff_implies_role())
