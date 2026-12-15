# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.assistant.providers import ANTHROPIC, PROVIDERS
from fullfinity.engine.base import *


class AiIntegration(Model):
    """The AI service, as an integration.

    AI is a third-party service reached with an API key — the same shape as Gmail, Plaid
    or a carrier account — so it belongs where every other such credential lives rather
    than behind a settings tab of its own. That also means it inherits the machinery those
    already have: the Installed/Enabled state, and per-company enablement.

    Every setting is `company_scoped` like every other integration credential: on a
    multi-company install each company chooses its own provider and bills its own account,
    and one company turning AI on says nothing about another.
    """

    _verbose_name = "AI Integration"
    __inherit__ = "Integration"

    ai_provider = Selection(
        list(PROVIDERS),
        default=ANTHROPIC,
        description="Provider",
        hint="The AI service that answers, billed to your own account with it. Fullfinity "
             "chooses the models — the ones each release is tested with — so answers stay as "
             "good as they were tested to be, and improve when you update.",
        company_scoped=True,
    )
    ai_api_key = Encrypted(
        max_length=512,
        description="API Key",
        hint="Create one in your provider's console — console.anthropic.com for Anthropic, "
             "platform.openai.com for OpenAI, or the resource's Keys and Endpoint page in the "
             "Azure portal. Calls are made from this server; the key is never sent to the "
             "browser.",
        company_scoped=True,
    )
    ai_azure_resource = Char(
        max_length=64,
        description="Azure Resource",
        hint="The name of your Azure OpenAI resource — the part before .openai.azure.com in its "
             "endpoint.",
        company_scoped=True,
    )
    ai_azure_deployment = Char(
        max_length=128,
        description="Deployment",
        hint="The deployment that answers questions and reads documents. It must run the OpenAI "
             "model Fullfinity is tested with — Test Connection names it — and AI refuses a "
             "deployment running any other model.",
        company_scoped=True,
    )
    ai_azure_fast_deployment = Char(
        max_length=128,
        description="Summaries Deployment",
        hint="Optional: a second deployment, running OpenAI's smaller tested model, for "
             "summaries and drafted replies, which costs less. Leave blank to use the main "
             "deployment for everything.",
        company_scoped=True,
    )

    async def enable_integration(self):
        """Refuse to enable with incomplete settings.

        Enabling an integration that cannot answer produces something that reports Enabled and
        fails on first use — and every surface that gates on "is AI on" would start offering
        itself. Complete settings are what make it usable, so they are what enabling requires.
        """
        from ..services.client import configuration_problem

        if self.identifier == "ai":
            problem = configuration_problem(self)
            if problem:
                raise UserError(problem)
        result = await super().enable_integration()
        await self._mirror_ai_usable(self)
        return result

    async def action_test_ai_key(self):
        """Ask the provider whether these settings work, without waiting for a real question."""
        from ..services.client import configuration_problem, probe, provider_for

        for record in self:
            if record.identifier != "ai":
                raise UserError(t("Only the AI integration can be tested this way."))
            problem = configuration_problem(record)
            if problem:
                raise UserError(problem)
            return await probe(provider_for(record))

    async def disable_integration(self):
        result = await super().disable_integration()
        await self._mirror_ai_usable(self)
        return result

    async def update(cls, records, **vals):
        """Catch the settings being edited directly, which the two verbs above miss."""
        result = await super().update(records, **vals)
        if {"enabled", "ai_provider", "ai_api_key", "ai_azure_resource", "ai_azure_deployment",
            "ai_azure_fast_deployment"} & set(vals):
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

        Usable means switched on AND completely set up: a half-configured integration must not
        surface an affordance that can only fail.
        """
        from ..services.client import configuration_problem

        if integration.identifier != "ai":
            return
        CompanyConfig = get_model("CompanyConfig")
        usable = bool(integration.enabled and configuration_problem(integration) is None)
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
