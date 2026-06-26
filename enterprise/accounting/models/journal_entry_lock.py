from fullfinity.engine.base import *


class JournalEntryLock(Model):
    """
    Extends JournalEntry with period lock enforcement.
    Prevents posting journal entries in locked fiscal periods.
    """

    __inherit__ = "JournalEntry"

    async def post(self):
        """Check period lock before posting."""
        await self.fetch_related("company")
        company_id = self.company.id if self.company else None

        if company_id and self.date:
            fiscal_lock = await get_app_config("fiscal_lock_date", company_id)
            if fiscal_lock and self.date <= fiscal_lock:
                raise UserError(
                    f"Cannot post journal entry dated {self.date}: "
                    f"the fiscal period is locked through {fiscal_lock}. "
                    f"Contact your administrator to adjust the lock date."
                )

            tax_lock = await get_app_config("tax_lock_date", company_id)
            if tax_lock and self.date <= tax_lock:
                raise UserError(
                    f"Cannot post journal entry dated {self.date}: "
                    f"the tax period is locked through {tax_lock}. "
                    f"Contact your administrator to adjust the lock date."
                )

        return await super().post()
