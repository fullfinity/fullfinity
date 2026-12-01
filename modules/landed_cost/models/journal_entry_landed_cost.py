# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryLandedCost(Model):
    """A landed cost's capitalization entry, and the reversal its cancellation posts, belong
    to the landed cost: the cost layers it moved are only undone through it."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            ids = list(entry_ids)
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("LandedCost").filter(Q(journal_entry__in=ids) | Q(reversal_entry__in=ids)),
                lambda cost: [cost.journal_entry_id, cost.reversal_entry_id],
            )
        return owners
