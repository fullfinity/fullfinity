from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityControlPoint(Model):
    """The template: *what* to check, *where* it triggers, *how often*, and *what happens*
    when it isn't passed. A control point produces ``QualityCheck`` instances when goods reach
    its binding (a control location for inventory; an operation/work center for manufacturing,
    added by the ``mrp_quality`` bridge)."""

    _verbose_name = "Quality Control Point"
    _name_field = "name"
    _order_by = ["name ASC"]

    name = Char(max_length=255, required=True, description="Title")

    # --- What to check (a point matches a line by product OR its category; blank = any) ---
    product = ManyToOne(
        "Product",
        related_name="quality_control_points",
        description="Product",
        on_delete="CASCADE",
    )
    product_category = ManyToOne(
        "ProductCategory",
        related_name="quality_control_points",
        description="Product Category",
        on_delete="CASCADE",
    )

    # --- Where it triggers: the inventory binding (the manufacturing binding -
    #     operation / work_center - is added by the mrp_quality bridge via __inherit__) ---
    control_location = ManyToOne(
        "Location",
        related_name="quality_control_points",
        description="Control Location",
        hint="The quality/control location goods pass through. Defaults to the warehouse "
        "Quality location; checks are generated when goods arrive here and the gate fires "
        "when they are released from it.",
        on_delete="SET NULL",
    )

    # --- How to check ---
    check_type = Selection(
        choices=["Pass-Fail", "Measure", "Instruction"],
        default="Pass-Fail",
        required=True,
        max_length=20,
        description="Type",
        hint="Pass-Fail: a binary verdict. Measure: a reading checked against tolerance. "
        "Instruction: a step the operator acknowledges.",
    )
    instruction = Text(
        description="Instructions",
        hint="Shown to the operator for an Instruction check.",
    )
    tolerance_min = Float(description="Min Tolerance")
    tolerance_max = Float(description="Max Tolerance")
    uom = ManyToOne(
        "UoM",
        related_name="quality_control_points",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # --- How often ---
    frequency = Selection(
        choices=["Every", "Periodic", "Random"],
        default="Every",
        required=True,
        max_length=20,
        description="Frequency",
    )
    frequency_value = Integer(
        default=1,
        description="Frequency Value",
        hint="Periodic: generate on every Nth line. Random: percent chance 0-100.",
    )

    # --- Gating ---
    is_mandatory = Boolean(
        default=True,
        description="Mandatory",
        hint="Only a mandatory check can hold a transition.",
    )
    gate_policy = Selection(
        choices=["Block", "Warn", "Quarantine"],
        default="Block",
        required=True,
        max_length=20,
        description="On Open / Fail",
        hint="Block: hold the line (it backorders in the control location). "
        "Warn: notify but release. Quarantine: never blocks; goods rest in the control "
        "location until released.",
    )

    # --- Assignment ---
    team = ManyToOne(
        "QualityTeam",
        related_name="control_points",
        description="Team",
        on_delete="SET NULL",
    )
    responsible = ManyToOne(
        "User",
        related_name="quality_control_points",
        description="Responsible",
        on_delete="SET NULL",
    )

    active = Boolean(default=True, description="Active")

    def matches_product(self, product_id, category_id):
        """A blank product/category means 'any'; otherwise it must match the line."""
        if self.product_id and self.product_id != product_id:
            return False
        if self.product_category_id and self.product_category_id != category_id:
            return False
        return True

    def should_generate(self, index):
        """Deterministic per-line decision for the frequency policy. ``index`` is the line's
        stable position (so the choice never re-rolls on re-render)."""
        if self.frequency == "Every":
            return True
        if self.frequency == "Periodic":
            n = self.frequency_value or 1
            return n > 0 and (index % n == 0)
        if self.frequency == "Random":
            pct = max(0, min(100, self.frequency_value or 0))
            # Deterministic pseudo-random off the index + control point id (no Math.random equiv).
            bucket = ((index + 1) * 2654435761 + (self.id or 0) * 40503) % 100
            return bucket < pct
        return True
