from fullfinity.engine.base import *


class ProductInventorySales(Model):
    """Extension of ProductVariant to add delivery lead time."""

    __inherit__ = "ProductVariant"

    # === Sales Lead Times ===
    sale_delay = Integer(
        default=0,
        description="Customer Lead Time (Days)",
        hint="Number of days from order confirmation to delivery",
    )
