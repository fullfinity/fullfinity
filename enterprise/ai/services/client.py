# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Where the AI settings come from, and whether AI is set up at all.

This is the app's half of the seam. The assistant itself — the loop, the tools, extraction,
matching, the schema builder, and the providers that speak to each AI service — is engine
machinery: it works over whatever models a database happens to have and knows nothing about
invoicing, helpdesk or anything else, so it belongs beside the ORM rather than inside an app.
What is genuinely app-shaped is the CONFIGURATION: which provider, which key and (for Azure)
which resource and deployments live on an `Integration` record this module defines,
company-scoped, edited on a form this module contributes. The engine is handed a provider and never learns where it came
from.

Nothing else reads these settings, so a second source (a hosted key for Cloud tenants) is a
change to this file alone.
"""
from fullfinity.engine.assistant.providers import build_provider, setup_problem
from fullfinity.engine.base import *
from fullfinity.engine.logging import logger
from fullfinity.engine.Q import Q


async def _integration():
    """The AI integration record, if this company has one enabled.

    `enabled` and the settings are `company_scoped`, so this resolves against the company in
    force — one company having AI on says nothing about another, and each bills its own
    account with its own provider.

    Read elevated: it answers for every signed-in user (the profile every client loads asks
    it), and most staff may not read integrations. Read as them, it refused the whole profile
    — a cashier's or a salesperson's app could not load its permissions at all. It reads one
    record, and nothing of it reaches the user but a yes or no (the key is also Encrypted, so
    it never leaves the server).
    """
    Integration = get_model("Integration")
    with elevate():
        return await Integration.filter(
            Q(identifier="ai") & Q(enabled=True)
        ).first()


def configuration_problem(integration) -> str | None:
    """What stops this integration's settings from working, or None when they are complete."""
    return setup_problem(
        integration.ai_provider, integration.ai_api_key, integration.ai_azure_resource,
        integration.ai_azure_deployment,
    )


def provider_for(integration):
    """The provider an integration record's settings describe."""
    return build_provider(
        integration.ai_provider, integration.ai_api_key, integration.ai_azure_resource,
        integration.ai_azure_deployment, integration.ai_azure_fast_deployment,
    )


async def is_enabled() -> bool:
    """True when AI is SET UP for this company: switched on, and its settings complete.

    Every AI entry point consults this — the availability probe the top bar asks, the thread
    summariser, the ask endpoint, and the invoicing extractor — so it is the one place the answer
    has to be right.

    Deliberately NOT a licence question. This used to ask the gate as well, because nothing else
    would: the assistant reads the free `Integration` record for its key and then works over
    whatever free model the user is looking at, so no licensed row is ever touched and the ORM's
    data gate never fired. That is no longer how the licence is enforced — an install past its
    grace refuses every request from the licensee's own staff at the door, before any of this
    runs, so a licence check here would be a second answer to a question already settled.
    """
    integration = await _integration()
    return bool(integration and configuration_problem(integration) is None)


async def get_provider():
    """The provider this company's settings describe.

    Raises `UserError` (a toast, no traceback) when unconfigured — this is a setup
    problem an administrator can fix, not a bug.
    """
    integration = await _integration()
    if not integration:
        raise UserError(t("AI is not switched on. An administrator can enable it under Integrations."))
    return provider_for(integration)


async def probe(provider) -> dict:
    """Ask the provider for the cheapest possible answer.

    Behind the integration form's Test Connection button, so an admin finds out the key, the
    Azure deployment is wrong while they are looking at the fields, rather than the
    first time someone drags in a document. Returns a `notify` action so the outcome is
    reportable either way.
    """
    try:
        await provider.probe()
    except UserError as e:
        # `reload: False` on every branch: a probe stores nothing, and the admin is
        # looking at the fields when they press it. Refetching the form would reset it.
        # The provider already said the failure in our words — never the service's own error
        # body, which is written for a developer and can run to a paragraph of JSON.
        return {"type": "notify", "color": "red", "message": str(e), "reload": False}
    except Exception:
        logger.exception("AI connection test failed")
        return {
            "type": "notify",
            "color": "red",
            "message": t("{provider} refused the test request. Check the settings and the "
                         "account.", provider=provider.label),
            "reload": False,
        }

    return {
        "type": "notify",
        "color": "green",
        "message": t("Connected to {provider}.", provider=provider.label),
        "reload": False,
    }
