from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action


class Lot(Model):
    _verbose_name = "Lot/Serial Number"
    _track = True
    _order_by = ["name ASC"]
    _unique_together = [("name", "product")]
    _controlled_edits = {
        "condition": "Q(id__isnull=False)",
        "exclusions": ["expiration_date", "alert_date", "manufacturing_date", "removal_date", "note", "lot_state"],
    }

    name = Char(
        max_length=100,
        required=True,
        description="Lot/Serial Number",
        hint="Unique identifier for this lot or serial number",
    )
    product = ManyToOne(
        "Product",
        related_name="lots",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="lots",
        required=True,
        description="Company",
        on_delete="CASCADE",
        default=lambda self: env_ctx.get().default_company_id or 1,
    )
    lot_type = Selection(
        choices=["Lot", "Serial"],
        default="Lot",
        max_length=20,
        description="Type",
        hint="Lot: Can have multiple units. Serial: Unique single unit.",
    )
    reference = Char(
        max_length=255,
        description="Internal Reference",
        hint="Optional internal reference code",
    )

    # Dates
    expiration_date = Date(
        description="Expiration Date",
        hint="Date when the lot expires",
    )
    alert_date = Date(
        description="Alert Date",
        hint="Date to trigger an expiration alert",
    )
    manufacturing_date = Date(
        description="Manufacturing Date",
        hint="Date when the lot was manufactured",
    )
    removal_date = Date(
        description="Removal Date",
        hint="Date when the lot should be removed from stock",
    )
    lot_state = Selection(
        choices=["Active", "On Hold", "Released", "Recalled"],
        default="Active",
        max_length=20,
        description="Status",
        hint="Active: available for use. On Hold: blocked pending inspection. Released: cleared after hold. Recalled: permanently blocked.",
    )

    # Notes
    note = Text(description="Description")

    # Computed: quantity on hand for this lot
    qty_on_hand = Float(
        default=0.0,
        precision=3,
        description="On Hand",
        calculate="compute_qty_on_hand",
        store=False,
    )
    is_expired = Boolean(
        default=False,
        description="Is Expired",
        calculate="compute_expiration_state",
        store=False,
    )
    expires_soon = Boolean(
        default=False,
        description="Expires Soon",
        calculate="compute_expiration_state",
        store=False,
    )

    @Model.calculate("product")
    async def compute_qty_on_hand(self):
        """Compute total quantity on hand for this lot across all locations.

        Uses database aggregation for efficiency instead of loading all stock levels.
        """
        StockLevel = get_model("StockLevel")
        for record in self:
            record.qty_on_hand = await StockLevel.filter(lot=record).sum("quantity") or 0

    @Model.calculate("expiration_date", "alert_date")
    async def compute_expiration_state(self):
        from datetime import date, timedelta

        today = date.today()
        for record in self:
            record.is_expired = bool(record.expiration_date and record.expiration_date < today)

            if record.alert_date:
                record.expires_soon = record.alert_date <= today
            elif record.expiration_date:
                record.expires_soon = record.expiration_date <= (today + timedelta(days=30))
            else:
                record.expires_soon = False

    @Model.validate("lot_type", "product")
    async def validate_lot_type_matches_tracking(self):
        """Ensure lot type matches product tracking setting."""
        if self.product:
            await self.fetch_related("product")
            if self.product.tracking == "Serial" and self.lot_type != "Serial":
                raise UserError("This product uses serial number tracking. Lot type must be 'Serial'.")
            elif self.product.tracking == "Lot" and self.lot_type != "Lot":
                raise UserError("This product uses lot tracking. Lot type must be 'Lot'.")

    @Model.ui_effect("product")
    async def on_product_change(self):
        """Set lot type based on product tracking."""
        if self.product:
            await self.fetch_related("product")
            if self.product.tracking == "Serial":
                self.lot_type = "Serial"
            elif self.product.tracking == "Lot":
                self.lot_type = "Lot"

    async def create(cls, records):
        """Auto-set lot_type from product tracking on creation."""
        Product = get_model("Product")
        for record in records:
            product_id = record.get("product")
            if product_id:
                pid = product_id if isinstance(product_id, int) else product_id.id
                product = await Product.filter(id=pid).first()
                if product and product.tracking in ("Lot", "Serial"):
                    record["lot_type"] = product.tracking
        return await super().create(records)

    async def action_open_traceability(self):
        """Open traceability report for this lot/serial."""
        LotTraceability = get_model("LotTraceability")
        await LotTraceability.rebuild_for_lot(self)
        return await get_action(
            identifier="lot_traceability_action",
            global_filter=f"Q(lot__id__eq={self.id})",
        )

    async def action_hold(self):
        """Put lot on hold — blocks it from being reserved or picked."""
        if self.lot_state not in ["Active", "Released"]:
            raise UserError(f"Cannot put lot '{self.name}' on hold: current status is '{self.lot_state}'.")
        await self.update(lot_state="On Hold")

    async def action_release(self):
        """Release a held lot back to Active — resumes normal availability."""
        if self.lot_state != "On Hold":
            raise UserError(
                f"Cannot release lot '{self.name}': current status is '{self.lot_state}' (must be 'On Hold')."
            )
        await self.update(lot_state="Active")

    async def action_recall(self):
        """Mark lot as recalled — permanently blocked from use.

        Returns a view of all delivery traceability entries for this lot,
        which lists every transfer that shipped units from this lot.
        Use this to identify affected customers for recall notification.
        """
        await self.update(lot_state="Recalled")
        return await get_action(
            identifier="lot_traceability_action",
            global_filter=f"Q(lot__id__eq={self.id}, move_type__eq='Delivery')",
        )
