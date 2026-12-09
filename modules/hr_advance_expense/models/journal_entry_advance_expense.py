# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryAdvanceExpense(Model):
    """The entry that sets an expense report against a cash advance belongs to the report:
    it is undone by cancelling the report, never by hand."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("ExpenseReport").filter(advance_settlement_entry__in=list(entry_ids)),
                lambda report: [report.advance_settlement_entry_id],
            )
        return owners
