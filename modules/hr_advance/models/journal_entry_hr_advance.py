# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryHrAdvance(Model):
    """A write-off entry belongs to the advance it wrote off: cancelling it by hand would put
    the debt back in the books while the advance still read Written Off. (Disbursement and
    repayment entries are their Payments', which invoicing already names.)"""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("AdvanceMovement").filter(Q(journal_entry__in=list(entry_ids)) & Q(kind="Write-off"))
                .prefetch_related("advance"),
                lambda movement: [movement.journal_entry_id],
                lambda movement: movement.advance,
            )
        return owners
