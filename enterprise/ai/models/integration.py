# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class AiIntegration(Model):
    """Anthropic, as an integration.

    AI is a third-party service reached with an API key — the same shape as Gmail, Plaid
    or a carrier account — so it belongs where every other such credential lives rather
    than behind a settings tab of its own. That also means it inherits the machinery those
    already have: the Installed/Enabled state, and per-company enablement.

    The key is `company_scoped` like every other integration credential: on a
    multi-company install each company bills its own Anthropic account, and one company
    turning AI on says nothing about another.
    """

    _verbose_name = "AI Integration"
    __inherit__ = "Integration"

    ai_api_key = Encrypted(
        max_length=512,
        description="Anthropic API Key",
        hint="Create one at console.anthropic.com. Calls are made from this server directly to "
             "Anthropic and billed to your own account — the key is never sent to the browser.",
        company_scoped=True,
    )

    async def enable_integration(self):
        """Refuse to enable without a key.

        Enabling a credential-less integration produces something that reports Enabled and
        fails on first use — and every surface that gates on "is AI on" would start
        offering itself. The key is what makes it usable, so it is what enabling requires.
        """
        if self.identifier == "ai" and not self.ai_api_key:
            raise UserError(t("Add your Anthropic API key before enabling AI."))
        result = await super().enable_integration()
        await self._mirror_ai_usable(self)
        return result

    async def action_test_ai_key(self):
        """Ask Anthropic whether the stored key works, without waiting for a real question."""
        from ..services.client import probe_key

        for record in self:
            if record.identifier != "ai":
                raise UserError(t("Only the AI integration has an Anthropic key to test."))
            if not record.ai_api_key:
                raise UserError(t("Add your Anthropic API key before testing it."))
            return await probe_key(record.ai_api_key)

    async def disable_integration(self):
        result = await super().disable_integration()
        await self._mirror_ai_usable(self)
        return result

    async def update(cls, records, **vals):
        """Catch the credential being edited directly, which the two verbs above miss."""
        result = await super().update(records, **vals)
        if "enabled" in vals or "ai_api_key" in vals:
            for record in records:
                if record.identifier == "ai":
                    await cls._mirror_ai_usable(record)
        return result

    async def _mirror_ai_usable(cls, integration):
        """Write whether AI is usable for the acting company.

        Called from every path that can change the answer — enable, disable, and a direct
        write — because `enable_integration` goes through `save()` and would otherwise skip
        the `update` hook entirely, leaving the gate stale exactly when someone had just
        turned AI on.

        Usable means switched on AND holding a key: a half-configured integration must not
        surface an affordance that can only fail.
        """
        if integration.identifier != "ai":
            return
        CompanyConfig = get_model("CompanyConfig")
        usable = bool(integration.enabled and integration.ai_api_key)
        await CompanyConfig.set_value("ai_usable", usable)


class ConfigurationAi(Model):
    """Where the view-gate mirror lives.

    `visible_setting` resolves `Configuration` keys and nothing else — that restriction is
    what lets the gate keys be pulled out of an arch statically and fetched in one batch,
    which is why view composition stays cheap and cacheable. So a gate on "is AI usable"
    needs a Configuration key, even though the truth lives on the Integration.

    Derived, never a setting: it is absent from every settings form on purpose. A user
    toggling it would change nothing except which buttons appear, which is worse than
    not offering the toggle.
    """

    __inherit__ = "Configuration"

    ai_usable = Boolean(
        default=False,
        description="AI Usable",
        hint="Set from the AI integration — not edited directly.",
        company_scoped=True,
    )
