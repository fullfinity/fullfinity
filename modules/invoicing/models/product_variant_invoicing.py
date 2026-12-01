# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductVariantInvoicing(Model):
    """Extends ProductVariant with tax fields from product template."""

    __inherit__ = "ProductVariant"

    # Taxes - non-stored related field from product template (editable)
    # Edits write back to the product template, affecting all variants
    sale_taxes = ManyToMany(
        "Tax",
        related_name="product_variants_sale",
        description="Customer Taxes",
        related_field="product__sale_taxes",
        store=False,
        readonly=False,
        filter="Q(applies_on__in=['Sale', 'Both'])",
    )
    purchase_taxes = ManyToMany(
        "Tax",
        related_name="product_variants_purchase",
        description="Vendor Taxes",
        related_field="product__purchase_taxes",
        store=False,
        readonly=False,
        filter="Q(applies_on__in=['Purchase', 'Both'])",
    )
