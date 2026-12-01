# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class FinancialDocumentDeferredCogs(Model):
    """Recognize Deferred COGS when a customer invoice or credit note posts, and unwind it
    when one is cancelled. Both call the same per-sale-line recompute, which reconciles the
    line's delivered-vs-invoiced position — so a post recognizes, a credit lowers the
    target (reversing entry), and a cancel drops the invoiced qty back out.

    The recognition is a separate entry on the inventory journal, so the invoice links to
    it: ``cogs_entry_count`` / ``action_view_cogs_entries`` reach every recognition entry of
    the sale lines the document bills, whichever event posted it."""

    __inherit__ = "FinancialDocument"

    cogs_entry_count = Integer(
        default=0,
        description="Cost of Goods Sold Entries",
        hint="Journal entries recognizing the cost of the goods this document bills.",
        calculate="_compute_cogs_entry_count",
        store=False,
    )

    async def post(self):
        result = await super().post()
        if self.type in ("Customer Invoice", "Credit Note"):
            from ._recognition_engine import recognize_for_invoice

            await recognize_for_invoice(self)
        return result

    async def cancel(self):
        result = await super().cancel()
        if self.type in ("Customer Invoice", "Credit Note"):
            from ._recognition_engine import recognize_for_invoice

            # The doc is no longer Posted, so its lines drop out of qty_invoiced and the
            # recompute backs out exactly what this document had recognized.
            await recognize_for_invoice(self)
        return result

    @Model.calculate("lines", "lines__sale_lines")
    async def _compute_cogs_entry_count(self):
        records = [record for record in self]
        by_document = await _cogs_sale_line_ids(records)
        wanted = {line_id for ids in by_document.values() for line_id in ids}
        per_line = {}
        if wanted:
            # Elevated: the count is a fact about the books, and an invoicing user must see
            # it without needing read access to every entry's journal.
            with elevate():
                entries = await get_model("JournalEntry").filter(
                    cogs_sale_line__in=list(wanted), state="Posted",
                ).all()
            for entry in entries:
                per_line[entry.cogs_sale_line_id] = per_line.get(entry.cogs_sale_line_id, 0) + 1
        for record in records:
            # Each entry recognizes for exactly one line, so summing per line never counts
            # an entry twice.
            record.cogs_entry_count = sum(per_line.get(i, 0) for i in by_document.get(record.id, ()))

    async def action_view_cogs_entries(self):
        """Open the entries recognizing the cost of the goods this document bills."""
        line_ids = sorted((await _cogs_sale_line_ids([self])).get(self.id, ()))
        if not line_ids:
            raise UserError(t("This document bills no sale order lines."))
        return await get_action(
            identifier="journal_entry_action",
            global_filter=f"Q(cogs_sale_line__in={line_ids})",
        )


async def _cogs_sale_line_ids(records):
    """Document id -> the ids of the sale lines it bills (customer invoices and credit notes
    only), for the whole page in one query per level."""
    ids = [r.id for r in records if r.id and r.type in ("Customer Invoice", "Credit Note")]
    result = {}
    if not ids:
        return result
    lines = await get_model("FinancialDocumentLine").filter(
        financial_document__in=ids,
    ).prefetch_related("sale_lines").all()
    for line in lines:
        for sale_line in line.sale_lines or []:
            result.setdefault(line.financial_document_id, set()).add(sale_line.id)
    return result
