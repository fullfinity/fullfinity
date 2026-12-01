# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalEntryAccountingOwners(Model):
    """Entries this app's own records book belong to those records:

    - a bank statement line's entry (its direct categorization, or the clearing entry of a
      payment match) is undone by unmatching the line, which leaves it free to match again;
    - a currency revaluation's entry and its next-day reversal are a pair: cancelling either
      alone leaves an unrealized gain or loss that never reverses, or reverses twice."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            ids = list(entry_ids)
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("BankStatementLine").filter(entry__in=ids),
                lambda line: [line.entry_id],
            )
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("CurrencyRevaluation").filter(
                    Q(revaluation_entry__in=ids) | Q(reversal_entry__in=ids)
                ),
                lambda revaluation: [revaluation.revaluation_entry_id, revaluation.reversal_entry_id],
            )
        return owners
