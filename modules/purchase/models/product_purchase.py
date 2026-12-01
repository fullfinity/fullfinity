# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._product_stats import _open_purchase_orders, _purchase_stats



class ProductPurchase(Model):
    """Extend Product with vendor pricelist and purchase-specific fields."""

    __inherit__ = "Product"

    # === Vendor Pricelists (O2M) ===
    vendor_pricelists = OneToMany(
        related_model="ProductVendor",
        related_name="product",
        description="Vendor Pricelists",
        clone=True,
    )

    # === Purchase Description ===
    purchase_description = Text(
        description="Purchase Description",
        hint="Description shown on purchase orders. If empty, product name is used.",
    )

    # === Billing ===
    # Per-product override of the purchase order's billing policy. "Follow the
    # Purchase Order" (the default) means the product states no opinion and the
    # line takes its order's policy — itself defaulted from the company's Purchase
    # setting. Set one of the other two when the product's nature decides the
    # basis regardless of the order: a licence or a retainer is billed as ordered;
    # goods matched against the receipt are billed as received. The same shape as
    # the product's sales-side invoicing policy, for the same reason: "no opinion"
    # is a named value because the radio group that edits it has no blank state.
    bill_policy = Selection(
        choices=["Follow the Purchase Order", "Ordered Quantities", "Received Quantities"],
        max_length=50,
        default="Follow the Purchase Order",
        description="Billing Policy",
        hint="Billing basis for this product's lines. Follow the Purchase Order takes the policy of each order it is bought on; the other two apply whatever the order says.",
    )

    # === Purchase Statistics — confirmed purchase orders only (an RFQ is not a purchase). ===
    purchase_count = Integer(
        description="Purchase Count",
        calculate="compute_purchase_stats",
        store=False,
    )
    total_qty_purchased = Float(
        description="Total Qty Purchased",
        calculate="compute_purchase_stats",
        store=False,
        precision="uom__rounding",
        suffix_field="uom",
    )

    @Model.calculate()
    async def compute_purchase_stats(self):
        await _purchase_stats([record for record in self], "product_variant__product")

    async def action_view_purchases(self):
        """The confirmed purchase orders buying any variant of this product."""
        return await _open_purchase_orders(Q(product_variant__product=self.id))
