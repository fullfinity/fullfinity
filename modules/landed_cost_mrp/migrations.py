# SPDX-License-Identifier: Apache-2.0
"""Landed cost (manufacturing) data migrations — hooks referenced by `schema_changes.yaml`."""


async def landed_costs_on_orders_apply_to_orders(env):
    """`data` id=1: a landed cost that lists manufacturing orders and no receipts applies
    to Manufacturing Orders. Runs after landed_cost's own step set every row to Receipts.

    A landed cost listing BOTH stays on Receipts — one of the two lists has to win, and a
    charge on bought goods is the common case. Its orders show again if it is switched.
    """
    conn = env.conn
    await conn.execute(
        """
        UPDATE landedcost lc SET applies_to = 'Manufacturing Orders'
        WHERE EXISTS (SELECT 1 FROM fklandedcostmanufacturingorder m WHERE m.landed_cost_id = lc.id)
          AND NOT EXISTS (SELECT 1 FROM fklandedcosttransfer t WHERE t.landed_cost_id = lc.id)
        """
    )
