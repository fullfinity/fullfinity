# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Bank-feed data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per DB via the id clock."""

from fullfinity.modules.integrations.migrations import carry_mode_column


async def bank_feed_mode_to_integration_mode(env):
    """Fold `bank_feed_mode` into the shared `Integration.integration_mode`.

    Banking called the two environments Sandbox and Production; they are the same two the
    rest of the app calls Test and Live.
    """
    return await carry_mode_column(
        env, "bank_feed_mode", {"Sandbox": "Test", "Production": "Live"}
    )
