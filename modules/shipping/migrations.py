# SPDX-License-Identifier: Apache-2.0
"""One-time data passes for the shipping module (replayed via `schema_changes.yaml`)."""


async def clear_zero_rule_ceilings(env):
    """A price rule's Maximum Value of 0 becomes blank ("no upper limit").

    Before `max_value` was nullable a blank maximum was stored as 0, and pricing read 0 as
    unlimited (`max_value or inf`). Pricing now reads 0 as a real ceiling of zero and blank
    as unlimited, so rows written the old way are carried to the value they always meant.
    Idempotent: a second pass finds nothing to change.
    """
    await env.conn.execute('UPDATE "shippingpricerule" SET max_value = NULL WHERE max_value = 0')
