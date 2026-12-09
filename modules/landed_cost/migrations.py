# SPDX-License-Identifier: Apache-2.0
"""Landed cost data migrations — hooks referenced by `schema_changes.yaml`."""


async def landed_costs_say_what_they_apply_to(env):
    """`data` id=1: every landed cost written before `applies_to` existed applied to
    RECEIPTS (the mrp bridge moves its own to Manufacturing Orders after this runs).

    The column is added with the field's default, and that default is a resolver: on a
    database with Purchase installed it answers Purchase Orders, which no earlier landed
    cost could have meant — recomputing one would then have cleared the receipts it lists.
    """
    conn = env.conn
    await conn.execute("UPDATE landedcost SET applies_to = 'Receipts'")
