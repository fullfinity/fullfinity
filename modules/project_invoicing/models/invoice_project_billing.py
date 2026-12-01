# SPDX-License-Identifier: Apache-2.0
"""Freeze project/sales-billed time by linking it to the invoice.

Project time is billed through the sale order's *delivered quantity*, not per timesheet
(see project_invoicing.py) — so unlike the helpdesk path, nothing here ever pointed a
timesheet at the invoice line it was billed on, and `timesheet_invoicing`'s freeze on
invoiced time could never bite. This closes that gap.

Delivered-quantity billing can't say *which* hours a partial invoice covers, so the freeze
is all-or-nothing per order line:

- **Freeze on post.** When a customer invoice is posted and its timesheet-delivered line is
  now *fully* invoiced (invoiced qty covers delivered qty), the task's billable timesheets
  are linked to that invoice line — making them `invoiced` and freezing them. A partially
  billed line stays editable (you may still be delivering the rest).
- **Unfreeze on reversal.** Posted invoices are immutable (their state is a controlled edit),
  so the only un-billing path is a credit note. Posting one unlinks exactly the timesheets
  billed on the source invoice it reverses — reopening them for edit.

Caveat: a line billed across *several* partial invoices links all its time to the last
(completing) invoice line, so crediting that last invoice reopens all of it. Single-invoice
billing — the overwhelmingly common case — is exact.
"""

from fullfinity.engine.base import *

# Quantity comparison tolerance — delivered/invoiced are floats in the line's UoM.
_QTY_TOL = 1e-4


class InvoiceProjectBilling(Model):
    __inherit__ = "FinancialDocument"

    async def post(self):
        result = await super().post()
        if self.type == "Credit Note":
            await _unfreeze_reversed_time(self)
        elif self.type == "Customer Invoice":
            await _freeze_fully_billed_time(self)
        return result


async def _touched_sale_lines(document):
    """Order lines this document bills, via each invoice line's back-link to its order line."""
    await document.fetch_related("lines")
    sale_line_ids = set()
    for il in document.lines or []:
        await il.fetch_related("sale_lines")
        for sl in il.sale_lines or []:
            sale_line_ids.add(sl.id)
    return sale_line_ids


async def _freeze_fully_billed_time(invoice):
    SaleOrderLine = get_model("SaleOrderLine")
    ProjectTask = get_model("ProjectTask")
    Timesheet = get_model("Timesheet")

    for lid in await _touched_sale_lines(invoice):
        task = await ProjectTask.filter(sale_line__id__eq=lid).first()
        if not task:
            continue  # not a project/timesheet-delivered line
        line = await SaleOrderLine.filter(id=lid).first()
        if not line:
            continue

        delivered = line.qty_delivered
        invoiced = line.qty_invoiced
        if not (delivered > _QTY_TOL and invoiced + _QTY_TOL >= delivered):
            continue  # partially billed — still editable

        target = await _posted_invoice_line_for(line)
        if not target:
            continue
        to_link = await Timesheet.filter(
            Timesheet.billable_filter() & Q(task__id__eq=task.id) & Q(invoice_line__isnull=True)
        ).all()
        if to_link:
            await Timesheet.update(list(to_link), invoice_line=target.id)


async def _unfreeze_reversed_time(credit_note):
    """Unlink the time billed on the invoice this credit note reverses."""
    if not credit_note.source_document:
        return
    FinancialDocument = get_model("FinancialDocument")
    Timesheet = get_model("Timesheet")

    # Scoped to the credit note's own company: `number` is not unique across companies
    # (each journal numbers from its own sequence), so an unscoped `.first()` can resolve
    # to another company's invoice for a user with more than one ticked.
    source = await FinancialDocument.filter(
        number=credit_note.source_document, company=credit_note.company_id
    ).first()
    if not source:
        return
    await source.fetch_related("lines")
    source_line_ids = [il.id for il in (source.lines or [])]
    if not source_line_ids:
        return
    billed = await Timesheet.filter(invoice_line__id__in=source_line_ids).all()
    if billed:
        await Timesheet.update(list(billed), invoice_line=None)


async def _posted_invoice_line_for(line):
    """The order line's most recent posted, non-credit invoice line — what its billed
    timesheets attach to (SET NULL, so deleting that invoice line lifts the freeze)."""
    await line.fetch_related("invoice_lines", "invoice_lines__financial_document")
    candidates = [
        il
        for il in (line.invoice_lines or [])
        if il.financial_document
        and il.financial_document.state == "Posted"
        and il.financial_document.type not in ("Credit Note", "Debit Note")
    ]
    return candidates[-1] if candidates else None
