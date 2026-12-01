# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.utils import round_float


class MaintenanceRequestParts(Model):
    """Adds spare-part consumption to a maintenance request.

    Parts are recorded on the request while it is open and drawn from stock when it
    reaches a closing stage — moved out of the source stock location into the
    warehouse's virtual Maintenance location (a Production-type location), the same way
    manufacturing consumes components. Reopening a closed request returns the parts.
    """

    __inherit__ = "MaintenanceRequest"

    part_lines = OneToMany(
        "MaintenancePartLine",
        related_name="request",
        description="Parts",
    )

    warehouse = ManyToOne(
        "Warehouse",
        related_name="maintenance_requests",
        description="Warehouse",
        on_delete="RESTRICT",
        default=lambda self: self._default_warehouse(),
        hint="Warehouse spare parts are drawn from.",
    )
    source_location = ManyToOne(
        "Location",
        related_name="maintenance_requests_source",
        description="Parts Source Location",
        on_delete="RESTRICT",
        hint="Stock location spare parts are consumed from.",
        filter="Q(location_type='Storage')",
        calculate="compute_source_location",
        store=True,
        readonly=False,
    )

    currency = ManyToOne(
        "Currency",
        related_name="maintenance_requests_currency",
        description="Currency",
        related_field="company__currency",
        store=False,
        on_delete="SET NULL",
    )
    parts_cost = Monetary(
        description="Parts Cost",
        calculate="compute_parts_cost",
        store=True,
        currency_field="currency",
        hint="Total cost of the spare parts consumed on this request.",
    )

    # =========================================================================
    # Defaults
    # =========================================================================
    async def _default_warehouse(self):
        # Scope to the request's OWN company (derived from its equipment), not the acting
        # user's — else the warehouse belongs to a different company than the request and
        # the same-company reference check rejects it.
        company = None
        if self.equipment_id:
            await self.fetch_related("equipment", "equipment__company")
            if self.equipment and self.equipment.company:
                company = self.equipment.company
        if not company:
            company = await get_user_company(self)
        if not company:
            return None
        return await get_model("Warehouse").default_for(company.id, "maintenance_default_warehouse")

    # =========================================================================
    # Computed
    # =========================================================================
    @Model.calculate("part_lines", "part_lines__subtotal")
    async def compute_parts_cost(self):
        for record in self:
            await record.fetch_related("company", "company__currency")
            rounding = 0.01
            if record.company and record.company.currency:
                rounding = record.company.currency.rounding or 0.01
            total = sum(l.subtotal for l in (record.part_lines or []))
            record.parts_cost = round_float(total, rounding=rounding)

    @Model.calculate("warehouse")
    async def compute_source_location(self):
        """The warehouse's stock location, on every path — a request raised through the API
        or an import draws from where one raised on the form does. A location the caller
        names stands (an editable compute); a change of warehouse derives it again. With no
        warehouse the request keeps what it holds."""
        await self.fetch_related("warehouse", "warehouse__location_stock")
        for request in self:
            warehouse = request.warehouse
            request.source_location = (
                warehouse.location_stock if warehouse and warehouse.location_stock
                else request.source_location
            )

    # =========================================================================
    # Onchange
    # =========================================================================
    @Model.ui_effect("warehouse")
    async def on_warehouse_change(self):
        # The location was read off the warehouse, so it goes with it rather than drawing
        # parts from a warehouse the request no longer names. (Picking a warehouse derives
        # the location through `compute_source_location`.)
        if not self.warehouse:
            self.source_location = None

    # =========================================================================
    # Lifecycle — consume/return parts as the request opens and closes
    # =========================================================================
    async def update(cls, records, **vals):
        result = await super().update(records, **vals)
        if "stage" in vals:
            for request in records:
                await request.fetch_related("stage")
                if request.stage and request.stage.is_done:
                    await request._execute_part_moves()
                else:
                    await request._reverse_part_moves()
        return result

    # =========================================================================
    # Stock movement
    # =========================================================================
    async def _resolve_locations(self):
        await self.fetch_related("warehouse", "source_location")
        warehouse = self.warehouse
        if not warehouse:
            raise UserError("Set a warehouse before consuming parts.")
        source = self.source_location
        if not source:
            await warehouse.fetch_related("location_stock")
            source = warehouse.location_stock
        if not source:
            raise UserError("This warehouse has no stock location to consume parts from.")
        maint_loc = await warehouse.ensure_maintenance_location()
        if not maint_loc:
            raise UserError("Could not resolve the warehouse's Maintenance location.")
        return source, maint_loc

    async def _execute_part_moves(self):
        """Consume every not-yet-moved part from stock into the Maintenance location.

        Idempotent — a line already moved (``move_done``) is skipped, so re-entering a
        closing stage never double-consumes."""
        await self.fetch_related("part_lines")
        pending = [l for l in (self.part_lines or []) if not l.move_done]
        if not pending:
            return
        source, maint_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")
        # Consuming at close is a system action (the part is already physically fitted) and
        # may be triggered by a locked-down technician who has no stock rights — elevate the
        # movement, exactly as invoice posting elevates.
        with elevate():
            for line in pending:
                await line.fetch_related("product_variant", "uom", "lot")
                if not line.product_variant:
                    continue
                qty = await line.get_qty_in_product_uom()
                if qty <= 0:
                    continue
                move = await TransferMove.record(
                    product_variant=line.product_variant,
                    quantity=qty,
                    source_location=source,
                    dest_location=maint_loc,
                    move_type="Internal",
                    lot=line.lot,
                    origin=self.name,
                    # allow_negative=True ON PURPOSE — the technician has already physically
                    # fitted the part to the equipment; the goods are gone. Vetoing on a
                    # warehouse on-hand count would strand the job with no way to close. We
                    # record the physical truth; a resulting negative on-hand is the correct,
                    # visible signal to replenish the store.
                    allow_negative=True,
                )
                await line.update(move_done=True, transfer_move=move)

    async def _reverse_part_moves(self):
        """Return already-consumed parts to stock (a closed request reopened)."""
        await self.fetch_related("part_lines")
        moved = [l for l in (self.part_lines or []) if l.move_done]
        if not moved:
            return
        source, maint_loc = await self._resolve_locations()
        TransferMove = get_model("TransferMove")
        with elevate():
            for line in moved:
                await line.fetch_related("product_variant", "uom", "lot")
                qty = await line.get_qty_in_product_uom()
                if qty <= 0 or not line.product_variant:
                    await line.update(move_done=False, transfer_move=None)
                    continue
                move = await TransferMove.record(
                    product_variant=line.product_variant,
                    quantity=qty,
                    source_location=maint_loc,
                    dest_location=source,
                    move_type="Internal",
                    lot=line.lot,
                    origin=f"{self.name} (reversal)",
                )
                await line.update(move_done=False, transfer_move=move)
