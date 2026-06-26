from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityCheck(Model):
    """A single check instance, per line (product/lot). Type, mandatory flag, gate policy and
    tolerance are copied from the control point at generation so the gate query and the
    inspection wizard never need to re-join the control point. ``state`` is the gate state."""

    _verbose_name = "Quality Check"
    _track = True
    _order_by = ["name DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["To Do", "Pass", "Fail"],
        default="To Do",
        max_length=20,
        description="Status",
    )
    control_point = ManyToOne(
        "QualityControlPoint",
        related_name="checks",
        required=True,
        description="Control Point",
        on_delete="CASCADE",
    )

    # --- Copied from the control point at generation ---
    check_type = Selection(
        choices=["Pass-Fail", "Measure", "Instruction"],
        default="Pass-Fail",
        max_length=20,
        description="Type",
    )
    is_mandatory = Boolean(default=True, description="Mandatory")
    gate_policy = Selection(
        choices=["Block", "Warn", "Quarantine"],
        default="Block",
        max_length=20,
        description="Policy",
    )
    tolerance_min = Float(description="Min Tolerance")
    tolerance_max = Float(description="Max Tolerance")
    instruction = Text(description="Instructions")
    uom = ManyToOne(
        "UoM",
        related_name="quality_checks",
        description="Unit of Measure",
        on_delete="SET NULL",
    )

    # --- What is being checked ---
    transfer = ManyToOne(
        "Transfer",
        related_name="quality_checks",
        description="Transfer",
        on_delete="CASCADE",
    )
    transfer_line = ManyToOne(
        "TransferLine",
        related_name="quality_checks",
        description="Transfer Line",
        on_delete="CASCADE",
    )
    location = ManyToOne(
        "Location",
        related_name="quality_checks",
        description="Control Location",
        hint="Where the goods rest while awaiting this check.",
        on_delete="SET NULL",
    )
    product = ManyToOne(
        "Product",
        related_name="quality_checks",
        description="Product",
        on_delete="SET NULL",
    )
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="quality_checks",
        description="Product",
        on_delete="SET NULL",
    )
    lot = ManyToOne(
        "Lot",
        related_name="quality_checks",
        description="Lot/Serial",
        on_delete="SET NULL",
    )

    # --- Result ---
    measured_value = Float(description="Measured Value")
    note = Text(description="Note")
    overridden = Boolean(default=False, description="Overridden", readonly=True)
    override_reason = Text(description="Override Reason")

    @Model.calculate("control_point")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"QC/{str(record.id).zfill(5)}"

    def evaluate(self):
        """Set Pass/Fail from the entered result. Measure is tolerance-driven; Pass-Fail and
        Instruction are set explicitly by the operator action before this is called."""
        if self.check_type == "Measure":
            v = self.measured_value
            lo = self.tolerance_min
            hi = self.tolerance_max
            in_tol = (
                v is not None
                and (lo is None or v >= lo)
                and (hi is None or v <= hi)
            )
            self.state = "Pass" if in_tol else "Fail"

    @property
    def blocks_release(self):
        """True when this check should hold its line at the gate (Block policy, mandatory,
        not overridden, not yet passed)."""
        return (
            self.is_mandatory
            and not self.overridden
            and self.gate_policy == "Block"
            and self.state in ("To Do", "Fail")
        )

    async def action_pass(self):
        self.state = "Pass"
        await self.save()

    async def action_fail(self):
        self.state = "Fail"
        await self.save()

    async def action_override(self):
        """Deviation/concession: a privileged user releases a failed mandatory check, recording
        who + why (via _track). The reason must be entered first."""
        if not (self.override_reason or "").strip():
            raise UserError("Enter an override reason before releasing a failed check.")
        self.overridden = True
        await self.save()
