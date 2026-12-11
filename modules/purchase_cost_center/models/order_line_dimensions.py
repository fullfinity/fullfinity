# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.Q import Q


class PurchaseOrderLineDimensions(Model):
    """An order line carries the split its bill lines will take: the decision is made where
    the order is, and copied onto each bill line raised from it that has no split of its own.
    The order line's split counts for nothing itself (an order is not in the books); it is
    the bill line's copy that counts once the bill is posted."""

    __inherit__ = "PurchaseOrderLine"

    dimension_splits = OneToMany(
        "DimensionSplit", related_name="purchase_line", description="Dimensions"
    )



class PurchaseLineBillLinkDimensions(Model):
    """The split is carried when a bill line is LINKED to the order line, whichever side makes
    the link (from the order line, or a bill line created already linked). Both create this
    row, so this is the one place that sees every link."""

    __inherit__ = "FkPurchaseLineBillLine"

    async def create(cls, records):
        result = await super().create(records)
        DimensionSplit = get_model("DimensionSplit")
        with elevate():
            bill_lines_by_purchase_line = {}
            for link in result:
                bill_lines_by_purchase_line.setdefault(link.purchase_line_id, []).append(link.bill_line_id)
            splits = await DimensionSplit.filter(
                Q(purchase_line__in=list(bill_lines_by_purchase_line))).all()
            splits_by_purchase_line = {}
            for split in splits:
                splits_by_purchase_line.setdefault(split.purchase_line_id, []).append(split)
            for purchase_line_id, line_splits in splits_by_purchase_line.items():
                await DimensionSplit.carry_to_document_lines(
                    line_splits, bill_lines_by_purchase_line[purchase_line_id])
        return result


class DimensionSplitPurchaseOrderLine(Model):
    __inherit__ = "DimensionSplit"

    purchase_line = ManyToOne(
        "PurchaseOrderLine",
        related_name="dimension_splits",
        on_delete="CASCADE",
        description="Purchase Order Line",
    )

    def _split_parent(self):
        if self.purchase_line_id:
            return {"purchase_line": self.purchase_line_id}
        return super()._split_parent()
