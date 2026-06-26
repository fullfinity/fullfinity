from fullfinity.engine.base import *


class ProductCategoryInventory(Model):
    """Extend ProductCategory with inventory-specific fields."""

    __inherit__ = "ProductCategory"

    costing_method = Selection(
        choices=["Standard", "Average", "FIFO"],
        default="Standard",
        max_length=20,
        description="Costing Method",
        hint="Standard: Fixed cost_price. Average: Weighted average from layers. FIFO: First-in-first-out layer consumption.",
    )
