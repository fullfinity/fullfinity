# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TimesheetApprovalInvoicing(Model):
    """Only approved time is billable.

    The whole point of approving time is that unapproved hours must not reach a customer.
    That takes more than filtering the invoice query: logged hours also push a sale order
    line's delivered quantity (which is what delivered-quantity billing invoices) and draw
    down a prepaid support contract. Gate only the invoice query and unapproved time still
    arrives on the invoice through delivery.

    So the gate goes on `billable_filter` — the single seam in `timesheet_invoicing` that
    every one of those paths filters through — and all of them tighten at once.
    """

    __inherit__ = "Timesheet"

    def billable_filter(cls):
        return super().billable_filter() & Q(approval_state="Approved")

    async def _reopen_guard(cls, records):
        """Refuse to reopen time that has already been invoiced.

        Approval can be undone right up until the hours become a billed financial fact. After
        that the invoice is the record of what the customer owes, so reopening would desync
        the two — reverse or credit the invoice first (which clears the link and lifts both
        this guard and the billing layer's own freeze).
        """
        for record in records:
            if record.invoiced:
                raise UserError(
                    t("This time has been invoiced. Reverse or credit the invoice before reopening it.")
                )
