# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class TimesheetInvoicing(Model):
    """The billable-time layer on Timesheet, shared by every billing bridge.

    Whether a logged hour is billable, and the invoice line it was eventually billed on,
    are the same concept whichever app owns the work — a project task or a support ticket.
    Housing them here (once) lets `project_invoicing` and `helpdesk_sale` each add only
    their app-specific *invoicing logic* without redeclaring these columns and colliding.
    """

    __inherit__ = "Timesheet"

    # Once time has been invoiced it is a billed financial fact: the hours, date, task and
    # billable flag are exactly what the customer's invoice was drawn from. Silently editing
    # any of them (including via the weekly grid, which writes hours straight into the record)
    # would desync the billed amount from the recorded time. So freeze every field on an
    # invoiced entry — the only writable field is `invoice_line` itself, which billing sets
    # and un-billing (credit/cancel) clears to lift the freeze. Bypassed under elevate() for
    # system flows. The same freeze blocks deletion (the engine refuses to delete a record a
    # `_controlled_edits` rule matches), so zeroing a grid cell can't delete billed time either.
    # One rule among however many the installed modules contribute (`timesheet_approval`
    # adds its own). The id is what another module would target to override or disable this
    # freeze; leaving `invoice_line` writable is what lets crediting an invoice unlink the
    # time and lift the freeze.
    _controlled_edits = [
        {
            "id": "invoiced",
            "condition": "Q(invoiced=True)",
            "exclusions": ["invoice_line"],
            "message": "This time has been invoiced. Reverse or credit the invoice to edit it.",
        },
    ]

    def billable_filter(cls):
        """The Q selecting time that counts commercially — the ONE seam every billing path
        filters on.

        Both billing apps (`project_invoicing`, `helpdesk_sale`) depend on this module, so a
        layer that changes what "billable" means extends this single method instead of
        hunting down each query. `timesheet_approval_invoicing` uses it to exclude
        unapproved time from billing, delivered-quantity sync and contract draw-down at
        once — miss one of those and unapproved time still reaches an invoice.

        Callers AND their own scoping (task/ticket, un-invoiced, …) on top of this.
        """
        return Q(is_billable=True)

    is_billable = Boolean(default=True, description="Billable")
    invoice_line = ManyToOne(
        "FinancialDocumentLine",
        related_name="timesheets",
        on_delete="SET NULL",
        description="Invoice Line",
        hint="Set once this time has been invoiced.",
    )
    invoiced = Boolean(
        default=False,
        calculate="compute_invoiced",
        track=True,
        store=True,
        description="Invoiced",
    )

    @Model.calculate("invoice_line")
    async def compute_invoiced(self):
        for record in self:
            record.invoiced = bool(record.invoice_line_id)
