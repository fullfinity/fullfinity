# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryDeferredCogs(Model):
    """A cost-of-goods-sold recognition entry belongs to the sale line it recognizes for.

    The recognition engine posts one entry per change in a line's delivered-vs-invoiced
    position (an invoice, a credit note, a late delivery, a recost, a return), always as a
    delta against the figures it keeps on the line. So the entry is linked to that LINE, not
    to whichever document happened to trigger it: an invoice finds every entry for the lines
    it bills, including the one its delivery posted after it.

    The link also makes the entry the sale's: cancelling one by hand would leave the line
    believing it had recognized cost it no longer has, and the next recompute would post
    from that wrong base. It changes through the invoice, credit note or delivery instead.
    """

    __inherit__ = "JournalEntry"

    cogs_sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="cogs_entries",
        description="Sale Order Line",
        hint="The sale order line whose cost of goods sold this entry recognizes.",
        on_delete="SET NULL",
        readonly=True,
        clone=False,
    )
    cogs_sale_order = ManyToOne(
        "SaleOrder",
        related_name="cogs_journal_entries",
        description="Sale Order",
        hint="The sale order whose cost of goods sold this entry recognizes.",
        related_field="cogs_sale_line__order",
        on_delete="SET NULL",
    )

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            # Named by its ORDER: that is the record a user opens to see the sale, and the
            # refusal tells them to correct it there (through its invoice or delivery).
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("JournalEntry").filter(
                    id__in=list(entry_ids), cogs_sale_line__isnull=False,
                ).prefetch_related("cogs_sale_line", "cogs_sale_line__order"),
                lambda entry: [entry.id],
                owner_of=lambda entry: entry.cogs_sale_line.order,
            )
        return owners
