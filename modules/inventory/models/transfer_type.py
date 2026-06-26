from fullfinity.engine.base import *


class TransferType(Model):
    _verbose_name = "Transfer Type"
    _order_by = ["sequence ASC", "name ASC"]
    _unique_together = [("code", "warehouse")]

    name = Char(max_length=100, required=True, description="Name")
    code = Char(max_length=20, required=True, description="Code")
    sequence = Integer(default=10, description="Sequence")
    direction = Selection(
        choices=["Inbound", "Outbound", "Internal"],
        required=True,
        max_length=20,
        description="Direction",
    )
    move_type = Selection(
        choices=["Receipt", "Delivery", "Internal", "Dropship"],
        required=True,
        max_length=20,
        description="Move Type",
        hint="The type of transfer move this transfer type creates",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="transfer_types",
        description="Warehouse",
        on_delete="CASCADE",
        hint="Leave empty for global types, or select a warehouse to restrict",
    )
    default_source_location = ManyToOne(
        "Location",
        related_name="transfer_types_as_source",
        description="Default Source Location",
        on_delete="SET NULL",
    )
    default_dest_location = ManyToOne(
        "Location",
        related_name="transfer_types_as_dest",
        description="Default Destination Location",
        on_delete="SET NULL",
    )
    create_backorder = Boolean(
        default=True,
        description="Create Backorder",
        hint="If enabled, create backorder for remaining quantities on partial validation",
    )
    reservation_policy = Selection(
        choices=["Strict", "Partial", "None"],
        default="Strict",
        max_length=20,
        description="Reservation Policy",
        hint="Strict: require full reservation. Partial: reserve what is available. None: skip reservations.",
    )
    color = Char(max_length=20, description="Color", default="#6366F1")

    async def get_internal_transfer_type(cls, warehouse=None):
        """Resolve an internal transfer type, preferring warehouse-specific types."""
        if warehouse:
            # First try warehouse-specific internal transfer type
            internal = await cls.filter(
                warehouse=warehouse,
                direction="Internal",
            ).first()
            if internal:
                return internal
        # Fall back to global internal transfer type
        return await cls.filter(code="INT", warehouse__isnull=True).first()
