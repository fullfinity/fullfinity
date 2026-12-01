# SPDX-License-Identifier: Apache-2.0
"""Sale-Inventory data migrations — hooks referenced by this module's schema-change ledger.

Each hook takes ``env``, is idempotent, and is a no-op where it does not apply, so it
replays safely once per database via the id clock.
"""

import logging

logger = logging.getLogger(__name__)


async def release_default_lead_time_to_inherit_the_product(env):
    """Free every variant that never chose a lead time, so it inherits the product's.

    `customer_lead_time` moved from a variant-only field with ``default=0`` to a per-variant
    OVERRIDE of a new product-level setting, where blank means inherit. Existing rows all
    carry a stored ``0`` — the old default — and a stored value now reads as a deliberate
    "promise same-day". Left alone, setting a product's lead time would change nothing:
    every variant would keep overriding it back to zero, which is the exact complaint the
    product-level setting was added to fix.

    Converting those to NULL is safe because the two states were indistinguishable before
    this change: nobody could have set 0 to mean anything other than what the default
    already meant, and an inheriting variant under a product that is also 0 behaves
    identically. A non-zero lead time is never touched — that one IS a choice somebody made.

    Idempotent: only rows still holding 0 are touched.
    """
    conn = env.conn
    result = await conn.execute(
        "UPDATE productvariant SET customer_lead_time = NULL WHERE customer_lead_time = 0"
    )
    logger.info("Variant lead time released to inherit the product (%s)", result)


async def rename_on_order_line_procurement_to_on_demand(env):
    """Carry the sale line's stored procurement override "On Order" across to "On Demand".

    The line's `procurement` mirrors the product's trigger and stores the same verbatim
    label, so it has to move when the product's does. Left behind, a line a salesperson
    had deliberately marked for demand-driven supply holds a value no longer offered: the
    picker renders blank and the procurement guard stops matching, so the line silently
    reverts to being served from stock — the opposite of what was asked for.

    Written by hand rather than recorded as a `rename_selection`: the product side is
    carried by that mechanism, but this field is absent from the module's schema baseline
    (it was added additively, and nothing has forced a re-snapshot since), so the gate
    cannot see the choice change and `resolve` has nothing to record against.

    Idempotent: only rows still holding the old value are touched.
    """
    conn = env.conn
    result = await conn.execute(
        "UPDATE saleorderline SET procurement = 'On Demand' WHERE procurement = 'On Order'"
    )
    logger.info("Sale line procurement 'On Order' renamed to 'On Demand' (%s)", result)


async def clear_kit_line_procurement(env):
    """Drop the Procurement value that was COPIED onto a kit line from the kit product.

    A kit line's Procurement is a real instruction — it decides how the components are
    sourced, and it is the same field that carries Dropship — so this does not touch a
    choice a salesperson made. What it removes is the one nobody made: picking a kit
    product used to copy that product's own Procurement into the cell, and a kit product
    is a phantom whose Procurement means nothing (it is never stocked, bought or made).
    Copied down, it overrode components that plainly said "To Stock", procuring goods
    meant to come off the shelf — and failing outright where the component had a Buy
    route and no vendor.

    Deliberate values are kept by matching the copy's signature: the line's value is
    cleared only where it still equals the kit product's own trigger, which is exactly
    what the effect wrote. A salesperson who chose something different chose it.

    Idempotent: only rows still holding the copied value are touched.
    """
    conn = env.conn
    result = await conn.execute(
        "UPDATE saleorderline sol SET procurement = NULL "
        "FROM productvariant pv JOIN product p ON p.id = pv.product_id "
        "WHERE sol.product_variant_id = pv.id AND p.is_kit = TRUE "
        "AND sol.procurement IS NOT NULL AND sol.procurement = p.procurement_trigger"
    )
    logger.info("Copied kit-line procurement cleared (%s)", result)


async def attribute_existing_deliveries_to_their_sale_order(env):
    """Fill `Transfer.sale_order` on transfers that predate the field.

    "Which transfers belong to this order?" used to be answered by walking `origin_transfer`
    hop by hop from the legs the order's demand pointed at. It is now a foreign key set when
    the order raises the delivery and carried down the chain — one indexed lookup instead of
    a query per hop. Rows created before the field exists carry NULL, so without this every
    order already in the database reports no deliveries at all.

    The old answer is reconstructed exactly as the walk did: start from the legs the order's
    lines actually point at through their transfer plans, keep the outbound ones (a return's
    restock receipt hangs off the same lines and is not a delivery), then expand each through
    its chain so the pick and pack legs are attributed too.

    Idempotent: only rows still NULL are written, so a replay after a partial run finishes
    the job rather than redoing it.
    """
    SaleOrder = env("SaleOrder")
    Transfer = env("Transfer")

    orders = await SaleOrder.filter().skip_calculated_fields().all()
    filled = 0
    for order in orders:
        await order.fetch_related("lines", "lines__transfer_plans")
        seeds = list({
            plan.transfer_id
            for line in (order.lines or [])
            for plan in (line.transfer_plans or [])
            if plan.transfer_id
        })
        if not seeds:
            continue

        outbound = [
            transfer.id
            for transfer in await Transfer.filter(id__in=seeds).prefetch_related("transfer_type").all()
            if transfer.transfer_type and transfer.transfer_type.direction == "Outbound"
        ]
        if not outbound:
            continue

        leg_ids = await Transfer.chain_transfer_ids(outbound)
        if not leg_ids:
            continue

        unattributed = await Transfer.filter(id__in=leg_ids, sale_order__isnull=True).all()
        if not unattributed:
            continue
        await Transfer.update(unattributed, sale_order=order.id)
        filled += len(unattributed)

    if filled:
        logger.info("Attributed %s existing transfer(s) to their sale order.", filled)
