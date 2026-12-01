# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TransferMoveInventoryAccounting(Model):
    """A stock movement is closed by the same date that closes the books.

    The movement's value is a journal entry dated on its effective date, and the stock it
    leaves on hand is what the closed period's balance sheet reports — so a movement dated
    on or before the accounting lock date is refused exactly as that entry would be. Asked
    of `JournalEntry.locked_through`, the one answer to "how far are this company's books
    closed", whether or not the company posts its stock to the ledger.

    The tax lock date does not apply: it closes a filed tax return, and refuses only entries
    carrying a tax line (see the journal entry lock). A stock valuation entry never carries
    one.
    """

    __inherit__ = "TransferMove"

    async def locked_through(cls, company):
        locked = await super().locked_through(company)
        books = await get_model("JournalEntry").locked_through(company.id) if company else None
        if locked and books:
            return max(locked, books)
        return locked or books
