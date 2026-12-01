# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalEntryPayroll(Model):
    """A payslip's accrual and its salary payment belong to the payslip: the accrual is
    cancelled by cancelling the payslip, and the payment is money that really left."""

    __inherit__ = "JournalEntry"

    async def _entry_owners(cls, entry_ids) -> dict:
        owners = await super()._entry_owners(entry_ids)
        if entry_ids:
            ids = list(entry_ids)
            await cls._add_entry_owners(
                owners, entry_ids,
                get_model("Payslip").filter(Q(journal_entry__in=ids) | Q(payment_entry__in=ids)),
                lambda slip: [slip.journal_entry_id, slip.payment_entry_id],
            )
        return owners
