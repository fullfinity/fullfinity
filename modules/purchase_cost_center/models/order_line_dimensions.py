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

    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "bill_lines" in vals:
            DimensionSplit = get_model("DimensionSplit")
            with elevate():
                for record in records:
                    splits = await DimensionSplit.filter(Q(purchase_line=record.id)).all()
                    if not splits:
                        continue
                    await record.fetch_related("bill_lines")
                    await DimensionSplit.carry_to_document_lines(
                        splits, [line.id for line in (record.bill_lines or [])]
                    )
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
