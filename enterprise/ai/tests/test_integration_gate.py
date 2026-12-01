# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Enabling AI requires a key, and the view gate follows the integration.

Two failures this pins, both of which shipped:

  * The form let you press Enable with no key, producing an integration that reported
    Enabled and could only fail on first use.
  * The gate mirror was written from `update()` only — but `enable_integration` goes
    through `save()`, so turning AI on left the gate stale exactly when someone had
    just turned it on.

Run with:
    ./fullfinity-server -c config.yaml test --module ai -k integration_gate
"""

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestEnableRequiresAKey(TestCase):
    async def _integration(self, **vals):
        """The AI integration is seeded when the module installs — take that one rather
        than creating a second, which collides on the unique identifier."""
        Integration = get_model("Integration")
        integration = await Integration.filter(identifier="ai").first()
        if integration is None:
            integration = (await Integration.create(
                name="AI", identifier="ai", integration_category="AI"))[0]
        reset = {"enabled": False, "ai_api_key": None}
        reset.update(vals)
        await integration.update(**reset)
        return integration

    async def test_enabling_without_a_key_is_refused(self):
        integration = await self._integration()
        with self.assertRaises(UserError):
            await integration.enable_integration()

    async def test_enabling_with_a_key_works(self):
        integration = await self._integration(ai_api_key="sk-ant-test")
        await integration.enable_integration()
        self.assertTrue(integration.enabled)


class TestGateMirror(TestCase):
    async def _usable(self):
        CompanyConfig = get_model("CompanyConfig")
        return await CompanyConfig.get_value("ai_usable")

    async def _integration(self, **vals):
        Integration = get_model("Integration")
        integration = await Integration.filter(identifier="ai").first()
        if integration is None:
            integration = (await Integration.create(
                name="AI", identifier="ai", integration_category="AI"))[0]
        reset = {"enabled": False, "ai_api_key": None}
        reset.update(vals)
        await integration.update(**reset)
        return integration

    async def test_enabling_marks_ai_usable(self):
        """`enable_integration` uses save(), not update() — the mirror must catch it."""
        integration = await self._integration(ai_api_key="sk-ant-test")
        await integration.enable_integration()
        self.assertTrue(await self._usable())

    async def test_disabling_clears_it(self):
        integration = await self._integration(ai_api_key="sk-ant-test")
        await integration.enable_integration()
        await integration.disable_integration()
        self.assertFalse(await self._usable())

    async def test_clearing_the_key_clears_it(self):
        """Usable means switched on AND holding a key — losing either is losing both."""
        integration = await self._integration(ai_api_key="sk-ant-test")
        await integration.enable_integration()
        await integration.update(ai_api_key=None)
        self.assertFalse(await self._usable())
