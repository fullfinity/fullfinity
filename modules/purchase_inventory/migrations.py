# SPDX-License-Identifier: Apache-2.0
"""Purchase-Inventory data migrations — hooks referenced by this module's schema-change ledger.

Each hook takes ``env``, is idempotent, and is a no-op where it does not apply, so it
replays safely once per database via the id clock.
"""

import logging

logger = logging.getLogger(__name__)


async def attribute_existing_receipts_to_their_purchase_order(env):
    """Fill `Transfer.purchase_order` on transfers that predate the field.

    The counterpart of the sale-side backfill: "which transfers belong to this order?" used
    to be a walk up `origin_transfer` from the legs the order's lines pointed at, and is now
    a foreign key carried down the chain. Rows created before the field exists carry NULL,
    so without this every purchase order already in the database reports no receipts.

    Reconstructed the way the walk did it — from the move lines that name the order's lines,
    then expanded through the chain so the inspection and put-away legs are attributed too.
    Idempotent: only rows still NULL are written.
    """
    PurchaseOrder = env("PurchaseOrder")
    Transfer = env("Transfer")

    orders = await PurchaseOrder.filter().skip_calculated_fields().all()
    filled = 0
    for order in orders:
        await order.fetch_related("lines", "lines__move_lines")
        seeds = list({
            move.transfer_id
            for line in (order.lines or [])
            for move in (line.move_lines or [])
            if move.transfer_id
        })
        if not seeds:
            continue

        leg_ids = await Transfer.chain_transfer_ids(seeds)
        if not leg_ids:
            continue

        unattributed = await Transfer.filter(id__in=leg_ids, purchase_order__isnull=True).all()
        if not unattributed:
            continue
        await Transfer.update(unattributed, purchase_order=order.id)
        filled += len(unattributed)

    if filled:
        logger.info("Attributed %s existing transfer(s) to their purchase order.", filled)
