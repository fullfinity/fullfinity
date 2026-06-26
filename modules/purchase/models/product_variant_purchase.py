from fullfinity.engine.base import *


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
    )

    # Purchase description (related to product template)
    purchase_description = Text(
        description="Purchase Description",
        related_field="product__purchase_description",
        store=False,
        readonly=False,
    )
