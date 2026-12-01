# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
from fullfinity.engine.base import *


class JournalEntryLock(Model):
    """
    Extends JournalEntry with period lock enforcement.
    Prevents posting journal entries in locked fiscal periods.
    """

    __inherit__ = "JournalEntry"

    async def post(self):
        """Refuse to post into a locked period."""
        await self._check_period_lock()
        return await super().post()

    async def cancel(self):
        """Refuse to cancel an entry in a locked period: taking it out of closed books
        changes them exactly as posting into them would."""
        await self._check_period_lock()
        return await super().cancel()

    async def locked_through(cls, company_id):
        """The company's Lock Date — the one answer to how far its books are closed."""
        if not company_id:
            return None
        return await get_app_config("fiscal_lock_date", company_id)

    async def _check_period_lock(self):
        await self.fetch_related("company")
        company_id = self.company.id if self.company else None
        if not company_id or not self.date:
            return

        fiscal_lock = await self.locked_through(company_id)
        if fiscal_lock and self.date <= fiscal_lock:
            raise UserError(
                t(
                    "The journal entry dated {date} is in a locked period: "
                    "the books are locked through {fiscal_lock}. "
                    "Contact your administrator to adjust the lock date.",
                    date=readable_date(self.date),
                    fiscal_lock=readable_date(fiscal_lock),
                )
            )

        # The tax lock closes the TAX RETURN, not the books: it refuses only an entry that
        # would change a filed return — one carrying a tax line, which is exactly what the
        # tax report aggregates (a tax line names its tax and its taxable base). A bank fee
        # or a salary accrual dated in a filed quarter changes nothing on the return, and
        # refusing it is what the general Lock Date is for.
        tax_lock = await get_app_config("tax_lock_date", company_id)
        if tax_lock and self.date <= tax_lock and await self._affects_tax_return():
            raise UserError(
                t(
                    "The journal entry dated {date} is in a locked tax period: "
                    "tax is locked through {tax_lock}. "
                    "Contact your administrator to adjust the lock date.",
                    date=readable_date(self.date),
                    tax_lock=readable_date(tax_lock),
                )
            )

    async def _affects_tax_return(self):
        """Whether this entry carries a tax line — the lines a tax return is built from."""
        return await get_model("JournalEntryLine").filter(entry=self.id, tax__isnull=False).exists()
