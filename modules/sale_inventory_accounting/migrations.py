# SPDX-License-Identifier: Apache-2.0
"""Deferred-COGS data migrations — hooks referenced by `data` ledger entries (schema_changes.yaml)."""
import logging

from fullfinity.engine.base import elevate, get_model

logger = logging.getLogger(__name__)

_PREFIX = "DCOGS-"
_LABEL = "Deferred COGS: "


async def link_cogs_entries_to_sale_lines(env):
    """`data` id=1: link each recognition entry posted before the link existed to its line.

    The engine named an entry only by reference — ``DCOGS-<order>``, or ``DCOGS-SL<line id>``
    for a line with no order — and labelled its lines ``Deferred COGS: <product>``. The order
    and the product name identify the line whenever the order sold that product on one line,
    which is the usual case; an entry whose order sold the same product on several lines is
    left unlinked rather than guessed (it still balances; only the invoice's button misses
    it). Idempotent: a linked entry is never read again. Runs before any request, so the
    ORM holds no copy of these rows to go stale.
    """
    JournalEntry = get_model("JournalEntry")
    SaleOrderLine = get_model("SaleOrderLine")
    with elevate():
        entries = await JournalEntry.filter(
            reference__startswith=_PREFIX, cogs_sale_line__isnull=True,
        ).prefetch_related("lines", "journal").order_by("id").all()
        linked = skipped = 0
        for entry in entries:
            key = entry.reference[len(_PREFIX):]
            line = None
            if key.startswith("SL") and key[2:].isdigit():
                line = await SaleOrderLine.filter(id=int(key[2:]), order__isnull=True).first()
            if line is None:
                products = {
                    l.label[len(_LABEL):] for l in entry.lines or [] if (l.label or "").startswith(_LABEL)
                }
                if len(products) == 1:
                    candidates = await SaleOrderLine.filter(
                        order__name=key,
                        order__company=entry.journal.company_id,
                        product_variant__product__name=products.pop(),
                    ).all()
                    if len(candidates) == 1:
                        line = candidates[0]
            if line is None:
                skipped += 1
                continue
            # SQL, not `entry.update`: a posted entry refuses every write but its state, and
            # this one adds only the link the entry should have been posted with — no amount,
            # account or date changes.
            await env.conn.execute(
                "UPDATE journalentry SET cogs_sale_line_id = $1 WHERE id = $2 AND cogs_sale_line_id IS NULL",
                line.id, entry.id,
            )
            linked += 1
    if linked or skipped:
        logger.info(
            "Linked %s cost-of-goods-sold entries to their sale lines; %s could not be matched to one line",
            linked, skipped,
        )
