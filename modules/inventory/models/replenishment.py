from fullfinity.engine.base import *


class ReplenishmentHistory(Model):
    """
    Tracks replenishment actions for audit and analysis.
    """

    _verbose_name = "Replenishment History"
    _order_by = ["created_date DESC"]

    replenishment_rule = ManyToOne(
        "ReplenishmentRule",
        related_name="history",
        description="Replenishment Rule",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="replenishment_history",
        description="Product",
        on_delete="SET NULL",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="replenishment_history",
        description="Warehouse",
        on_delete="SET NULL",
    )

    # Quantities at time of replenishment
    qty_on_hand = Float(default=0, precision=3, description="On Hand (at trigger)")
    qty_ordered = Float(default=0, precision=3, description="Quantity Ordered")

    # Result
    transfer = ManyToOne(
        "Transfer",
        related_name="replenishment_history",
        description="Created Transfer",
        on_delete="SET NULL",
    )

    # Trigger info
    trigger_type = Selection(
        choices=["Scheduled", "Manual"],
        default="Scheduled",
        max_length=20,
        description="Trigger Type",
    )
    triggered_by = ManyToOne(
        "User",
        related_name="triggered_replenishments",
        description="Triggered By",
        on_delete="SET NULL",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="replenishment_history",
        description="Company",
        on_delete="CASCADE",
    )
