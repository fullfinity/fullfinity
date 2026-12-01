# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Where the Anthropic credential comes from, and whether AI is set up at all.

This is the app's half of the seam. The assistant itself — the loop, the tools, extraction,
matching, the schema builder — is engine machinery: it works over whatever models a database
happens to have and knows nothing about invoicing, helpdesk or anything else, so it belongs
beside the ORM rather than inside an app. What is genuinely app-shaped is the CREDENTIAL: it
lives on an `Integration` record this module defines, is company-scoped, and is edited on a form
this module contributes. The engine is handed a client and never learns where it came from.

Nothing else reads the key, so a second credential source (a hosted key for Cloud tenants) is a
change to this file alone.
"""
from fullfinity.engine.assistant.client import MODEL_FAST, as_user_error, build_client
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


async def _integration():
    """The AI integration record, if this company has one enabled.

    `enabled` and the key are `company_scoped`, so this resolves against the company in
    force — one company having AI on says nothing about another, and each bills its own
    Anthropic account.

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


async def is_enabled() -> bool:
    """True when AI is SET UP for this company: switched on, and holding a key.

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
    return bool(integration and integration.ai_api_key)


async def get_client():
    """An `AsyncAnthropic` bound to this company's key.

    Raises `UserError` (a toast, no traceback) when unconfigured — this is a setup
    problem an administrator can fix, not a bug.
    """
    integration = await _integration()
    if not integration:
        raise UserError(t("AI is not switched on. An administrator can enable it under Integrations."))
    if not integration.ai_api_key:
        raise UserError(t("No Anthropic API key is set. Add one under Integrations to use AI."))

    return build_client(integration.ai_api_key)


async def probe_key(api_key: str, client=None) -> dict:
    """Validate a key with the cheapest possible call.

    Behind the integration form's Test API Key button, so an admin finds out the key is
    wrong while they are looking at the field, rather than the first time someone drags in a
    document. Returns a `notify` action so the outcome is reportable either way.

    `client` is for tests, which must not reach Anthropic; everything else passes the key.
    """
    from anthropic import APIError, RateLimitError

    client = client or build_client(api_key)
    try:
        await client.messages.create(
            model=MODEL_FAST,
            max_tokens=1,
            messages=[{"role": "user", "content": "."}],
        )
    except APIError as e:
        # `reload: False` on every branch: a probe stores nothing, and the admin is
        # typing the key when they press Test. Refetching the settings form would reset
        # it to what is saved and throw the key they just entered away.
        if isinstance(e, RateLimitError):
            message = t("The key works, but your Anthropic account is currently rate limited.")
        else:
            # The same sentences every other AI surface uses — never Anthropic's own error
            # body, which is written for a developer and can run to a paragraph of JSON.
            said = as_user_error(e)
            message = str(said) if isinstance(said, UserError) else t(
                "Anthropic refused the test request. Check the key and the account at "
                "console.anthropic.com."
            )
        return {"type": "notify", "color": "red", "message": message, "reload": False}

    return {
        "type": "notify",
        "color": "green",
        "message": t("Your API key works."),
        "reload": False,
    }
