from fullfinity.engine.base import *


class ProductPurchase(Model):
    """Extend Product with vendor pricelist and purchase-specific fields."""

    __inherit__ = "Product"

    # === Vendor Pricelists (O2M) ===
    vendor_pricelists = OneToMany(
        related_model="ProductVendor",
        related_name="product",
        description="Vendor Pricelists",
    )

    # === Purchase Description ===
    purchase_description = Text(
        description="Purchase Description",
        hint="Description shown on purchase orders. If empty, product name is used.",
    )
