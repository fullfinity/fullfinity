from fullfinity.engine.base import *


class BomOperation(Model):
    """
    BOM Operation - defines a production step in the routing.

    Operations are templates that create WorkOrders when a ManufacturingOrder
    is created from this BOM. Each operation specifies what work center to use
    and how long it takes.
    """

    _verbose_name = "BOM Operation"
    _order_by = ["sequence ASC", "id ASC"]

    bom = ManyToOne(
        "Bom",
        related_name="operations",
        required=True,
        description="Bill of Materials",
        on_delete="CASCADE",
    )
    name = Char(
        max_length=255,
        required=True,
        description="Operation Name",
        hint="E.g., 'Assembly', 'Welding', 'Quality Check'",
    )
    sequence = Integer(default=10, description="Sequence")

    work_center = ManyToOne(
        "WorkCenter",
        related_name="bom_operations",
        required=True,
        description="Work Center",
        on_delete="RESTRICT",
        hint="Work center where this operation takes place.",
    )

    # Timing (minutes)
    setup_time = Float(
        default=0.0,
        description="Setup Time (min)",
        hint="Time to set up the work center before production.",
    )
    duration_per_unit = Float(
        default=0.0,
        required=True,
        description="Duration per Unit (min)",
        hint="Time to process one unit of the finished product.",
    )
    cleanup_time = Float(
        default=0.0,
        description="Cleanup Time (min)",
        hint="Time to clean up after production.",
    )

    note = Text(description="Instructions")

    @Model.validate("duration_per_unit")
    async def validate_duration(self):
        if (self.duration_per_unit or 0) < 0:
            raise UserError("Duration per unit cannot be negative.")

    def get_total_duration(self, quantity):
        """Calculate total expected duration for a given production quantity."""
        setup = self.setup_time or 0
        per_unit = self.duration_per_unit or 0
        cleanup = self.cleanup_time or 0
        return setup + (per_unit * quantity) + cleanup
