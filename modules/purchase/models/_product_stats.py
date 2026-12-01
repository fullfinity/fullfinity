# SPDX-License-Identifier: Apache-2.0
"""Purchase statistics shared by the product and variant forms (one answer for both)."""

from fullfinity.engine.base import *


_CONFIRMED_PURCHASE_STATES = ["Purchase Order", "Done"]


async def _purchase_stats(records, path):
    """Assign `purchase_count` / `total_qty_purchased` on a page of products or variants:
    the confirmed purchase order lines for each, in one grouped query. ``path`` is the line's
    path to the record (`product_variant` or `product_variant__product`)."""
    for record in records:
        record.purchase_count = 0
        record.total_qty_purchased = 0.0
    ids = [record.id for record in records if record.id]
    if not ids:
        return
    key = f"{path}__id"
    rows = (
        await get_model("PurchaseOrderLine").filter(
            Q(**{f"{path}__in": ids}) & Q(order__state__in=_CONFIRMED_PURCHASE_STATES)
        )
        .order_by()
        .annotate(lines_count=Count(), qty_total=Sum("quantity"))
        .group_by(key)
        .all()
    )
    by_id = {row[key]: row for row in rows}
    for record in records:
        row = by_id.get(record.id) or {}
        record.purchase_count = row.get("lines_count") or 0
        record.total_qty_purchased = row.get("qty_total") or 0.0


async def _open_purchase_orders(line_filter):
    """Open the confirmed purchase orders holding lines that match ``line_filter`` — the
    orders the Purchase Orders count counts; one opens as that order."""
    from fullfinity.engine.action_builder import get_action

    order_ids = sorted(set(
        await get_model("PurchaseOrderLine").filter(
            line_filter & Q(order__state__in=_CONFIRMED_PURCHASE_STATES)
        ).values_list("order", flat=True).all()
    ) - {None})
    if not order_ids:
        raise UserError(t("No purchase orders found for this product."))
    if len(order_ids) == 1:
        return await get_action(model="PurchaseOrder", record_id=order_ids[0])
    return await get_action(identifier="purchase_order_action", global_filter=f"Q(id__in={order_ids})")
