# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Whether this workspace is open to assistants at all.

Kept beside the tools rather than on the model, for the same reason the AI module keeps its
own: the model declares WHAT is configurable, and this answers whether the feature is usable
right now. Every entry point consults it, so it is the one place the answer has to be right.
"""
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


async def is_enabled() -> bool:
    """True when this company has switched MCP on.

    `enabled` is `company_scoped`, so this resolves against the company in force — one
    company opening itself to an assistant says nothing about another.

    Deliberately not a licence question. An install past its grace is refused at the door,
    before any of this runs, so asking here would be a second answer to a settled question.

    Elevated: the caller is whoever holds the key or token — a sales service account, a
    person signing in — and `Integration` is readable by administrators only, so asked as
    the caller this refused every non-admin with a 500 at `initialize`. Elevation lifts
    permission, not company isolation, so `enabled` still resolves for the caller's company.
    """
    Integration = get_model("Integration")
    with elevate():
        integration = await Integration.filter(
            Q(identifier="mcp") & Q(enabled=True)
        ).first()
    return bool(integration)


def may_connect(group_identifiers) -> bool:
    """Whether an account may be connected to an assistant at all: staff only.

    The tools behind `/mcp` are the backoffice's own surface — search any model, create,
    update, run the actions a person runs — the same operations the generic API keeps to
    `core_internal` (`/api/create`, `/api/update`, `/api/name_search`). A portal contact
    reaches its own records through the portal's contact-scoped routes, never through that
    surface, and an API key can only belong to an internal account. So one answer, asked at
    the consent screen (no code is minted for anyone else) and again on every call (a token
    outlives a change of role).
    """
    from fullfinity.engine.middleware import GROUP_INTERNAL

    return GROUP_INTERNAL in (group_identifiers or ())
