# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class JournalEntryHrExpense(Model):
    """A posted expense report's entry belongs to the report; it is cancelled by cancelling
    the report. (The reimbursement entry is its Payment's, which invoicing already names.)"""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("ExpenseReport").filter(journal_entry__in=list(entry_ids)),
                lambda report: [report.journal_entry_id],
            )
        return owners
