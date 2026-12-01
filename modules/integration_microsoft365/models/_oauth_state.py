# SPDX-License-Identifier: Apache-2.0
"""OAuth `state` for the Microsoft 365 consent flows — the shared implementation
(`fullfinity.modules.integrations.oauth_state`), bound to this module's namespace."""

from fullfinity.modules.integrations.oauth_state import (
    consume_state as _consume_state,
    issue_state as _issue_state,
    safe_return_url,
)

_OWNER = "integration_microsoft365"

__all__ = ["issue_state", "consume_state", "safe_return_url"]


async def issue_state(purpose: str, **payload):
    return await _issue_state(_OWNER, purpose, **payload)


async def consume_state(purpose: str, state: str) -> dict:
    return await _consume_state(_OWNER, purpose, state)
