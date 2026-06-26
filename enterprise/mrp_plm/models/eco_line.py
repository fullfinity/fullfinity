from fullfinity.engine.base import *


class EcoLine(Model):
    """A single proposed change on an Engineering Change Order: add, remove, or
    update a component line or an operation on the BOM. Applying the ECO turns
    these into real lines/operations on the new revision."""

    _verbose_name = "ECO Change"
    _order_by = ["sequence ASC", "id ASC"]

    eco = ManyToOne(
        "EngineeringChangeOrder",
        related_name="lines",
        required=True,
        on_delete="CASCADE",
        description="ECO",
    )
    sequence = Integer(default=10, description="Sequence")
    target = Selection(
        choices=["Component", "Operation"],
        default="Component",
        description="Element",
    )
    change_action = Selection(
        choices=["Add", "Remove", "Update"],
        default="Add",
        description="Action",
    )

    # --- Component changes ---
    component_variant = ManyToOne(
        "ProductVariant",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Component",
        hint="The component to add (for Add/Update).",
    )
    bom_line = ManyToOne(
        "BomLine",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Existing Component Line",
        hint="The current BOM line to remove or update.",
    )
    quantity = Float(
        default=1.0,
        description="Quantity",
        hint="New quantity for the component (for Add/Update).",
    )

    # --- Operation changes ---
    bom_operation = ManyToOne(
        "BomOperation",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Existing Operation",
        hint="The current operation to remove or update.",
    )
    operation_name = Char(max_length=255, description="Operation Name")
    work_center = ManyToOne(
        "WorkCenter",
        related_name="eco_lines",
        on_delete="SET NULL",
        description="Work Center",
    )
    duration_per_unit = Float(description="Duration per Unit (min)")

    note = Char(max_length=255, description="Note")
