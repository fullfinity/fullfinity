# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class SaleOrderLineDimensions(Model):
    """An order line carries the split its invoice lines will take: the decision is made where
    the order is, and copied onto each invoice line raised from it that has no split of its own.
    The order line's split counts for nothing itself (an order is not in the books); it is
    the invoice line's copy that counts once the invoice is posted."""

    __inherit__ = "SaleOrderLine"

    dimension_splits = OneToMany(
        "DimensionSplit", related_name="sale_line", description="Dimensions"
    )


class SaleLineInvoiceLinkDimensions(Model):
    """The split is carried when an invoice line is LINKED to the order line, whichever side
    makes the link: the invoice wizard creates its lines already linked, while other paths link
    from the order line. Both create this row, so this is the one place that sees every link."""

    __inherit__ = "FkSaleLineInvoiceLine"

    async def create(cls, records):
        result = await super().create(records)
        DimensionSplit = get_model("DimensionSplit")
        with elevate():
            invoice_lines_by_sale_line = {}
            for link in result:
                invoice_lines_by_sale_line.setdefault(link.sale_line_id, []).append(link.invoice_line_id)
            splits = await DimensionSplit.filter(
                Q(sale_line__in=list(invoice_lines_by_sale_line))).all()
            splits_by_sale_line = {}
            for split in splits:
                splits_by_sale_line.setdefault(split.sale_line_id, []).append(split)
            for sale_line_id, line_splits in splits_by_sale_line.items():
                await DimensionSplit.carry_to_document_lines(
                    line_splits, invoice_lines_by_sale_line[sale_line_id])
        return result


class DimensionSplitSaleOrderLine(Model):
    __inherit__ = "DimensionSplit"

    sale_line = ManyToOne(
        "SaleOrderLine",
        related_name="dimension_splits",
        on_delete="CASCADE",
        description="Sales Order Line",
    )

    def _split_parent(self):
        if self.sale_line_id:
            return {"sale_line": self.sale_line_id}
        return super()._split_parent()
