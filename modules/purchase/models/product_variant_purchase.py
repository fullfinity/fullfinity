# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from ._product_stats import _open_purchase_orders, _purchase_stats


class ProductVariantPurchase(Model):
    """Extend ProductVariant with purchase fields from product template."""

    __inherit__ = "ProductVariant"

    # Vendor pricelists (O2M related to product template)
    vendor_pricelists = OneToMany(
        related_model="ProductVendor",
        related_name="product",
        description="Vendor Pricelists",
        related_field="product__vendor_pricelists",
        store=False,
        readonly=False,
        clone=True,
    )

    # Purchase description (related to product template)
    purchase_description = Text(
        description="Purchase Description",
        related_field="product__purchase_description",
        store=False,
        readonly=False,
    )

    # Billing policy — the product's setting, editable from here (writable related_field)
    # so it is answerable where a purchase order line lands. Shared by every variant.
    bill_policy = Selection(
        choices=["Follow the Purchase Order", "Ordered Quantities", "Received Quantities"],
        max_length=50,
        description="Billing Policy",
        hint="Billing basis for this product's lines, shared by every variant. Follow the Purchase Order takes the policy of each order it is bought on; the other two apply whatever the order says.",
        related_field="product__bill_policy",
        store=False,
        readonly=False,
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
        await _purchase_stats([record for record in self], "product_variant")

    async def action_view_purchases(self):
        """The confirmed purchase orders buying this variant."""
        return await _open_purchase_orders(Q(product_variant=self.id))
