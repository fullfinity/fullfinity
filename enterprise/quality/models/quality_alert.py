from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class QualityAlert(Model):
    """A non-conformance / corrective-action record (NCR), raised from a failed check or
    manually. Can spawn a ``ScrapOrder`` as the disposition of the failed goods."""

    _verbose_name = "Quality Alert"
    _track = True
    _order_by = ["name DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    title = Char(max_length=255, required=True, description="Title")
    state = Selection(
        choices=["New", "In Progress", "Solved", "Cancelled"],
        default="New",
        max_length=20,
        description="Status",
    )
    severity = Selection(
        choices=["Low", "Medium", "High", "Critical"],
        default="Medium",
        max_length=20,
        description="Severity",
    )

    check = ManyToOne(
        "QualityCheck",
        related_name="alerts",
        description="Source Check",
        on_delete="SET NULL",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="quality_alerts",
        description="Transfer",
        on_delete="SET NULL",
    )
    product = ManyToOne(
        "Product",
        related_name="quality_alerts",
        description="Product",
        on_delete="SET NULL",
    )

    root_cause = Text(description="Root Cause")
    corrective_action = Text(description="Corrective Action")
    responsible = ManyToOne(
        "User",
        related_name="quality_alerts",
        description="Responsible",
        on_delete="SET NULL",
    )
    team = ManyToOne(
        "QualityTeam",
        related_name="alerts",
        description="Team",
        on_delete="SET NULL",
    )

    @Model.calculate("title")
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"QA/{str(record.id).zfill(5)}"

    async def action_in_progress(self):
        self.state = "In Progress"
        await self.save()

    async def action_solve(self):
        self.state = "Solved"
        await self.save()

    async def action_cancel(self):
        self.state = "Cancelled"
        await self.save()

    async def action_scrap(self):
        """Create a scrap order for the failed goods from the linked check's line."""
        if not self.check:
            raise UserError("This alert has no source check to scrap from.")
        await self.fetch_related("check")
        check = self.check
        await check.fetch_related("product_variant", "uom", "lot", "transfer_line", "location")
        if not check.product_variant:
            raise UserError("The source check has no product to scrap.")
        line = check.transfer_line
        qty = 1.0
        if line:
            await line.fetch_related("uom")
            qty = line.done_qty or line.planned_qty or 1.0
        ScrapOrder = get_model("ScrapOrder")
        vals = {
            "product_variant": check.product_variant_id,
            "lot": check.lot_id,
            "quantity": qty,
            "reason": "Defective",
        }
        if check.location_id:
            vals["source_location"] = check.location_id
        await ScrapOrder.create(vals)
        self.state = "In Progress"
        await self.save()
        return {"type": "close", "reload": True}
