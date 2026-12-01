# SPDX-License-Identifier: Apache-2.0
"""Online-payment data migrations — hooks referenced by this module's schema-change ledger
(schema_changes.yaml). Each takes ``env`` and is a no-op where it doesn't apply, so it
replays safely once per DB via the id clock."""

from fullfinity.modules.integrations.migrations import carry_mode_column


async def payment_state_to_integration_mode(env):
    """Fold `payment_state` into the shared `Integration.integration_mode`.

    Payments already spoke the target vocabulary, so this is a straight carry — the point
    is that Live stays Live. A gateway silently demoted to Test would stop taking real
    money at the next charge.
    """
    return await carry_mode_column(env, "payment_state", {"Test": "Test", "Live": "Live"})
