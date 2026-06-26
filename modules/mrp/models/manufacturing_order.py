from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime, timedelta


class ManufacturingOrder(Model):
    """
    Manufacturing Order - the core production document.

    Lifecycle: Draft -> Confirmed -> In Progress -> Done / Cancelled

    On Confirm:
    1. Creates component picking transfer with plans from BOM
    2. Creates WorkOrders from BOM operations
    3. Creates a Transfer (component picking) from Stock -> Production location
    4. Confirms the Transfer (reserves stock via existing reservation system)

    On Produce:
    1. Consumes components (validates the picking Transfer)
    2. Produces finished goods (TransferMove: Production -> Stock)
    3. Creates backorder if partial production
    """

    _verbose_name = "Manufacturing Order"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_start DESC", "name DESC"]
    _controlled_edits = {
        "exclusions": ["state"],
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["Draft", "Confirmed", "In Progress", "Done", "Cancelled"],
        default="Draft",
        description="Status",
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Higher numbers indicate higher priority for scheduling.",
    )

    # Product to manufacture
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="manufacturing_orders",
        required=True,
        description="Product",
        on_delete="RESTRICT",
    )
    # Product template behind the variant (used by the form for the lot filter
    # / default_product and for grouping/reporting).
    product = ManyToOne(
        "Product",
        related_name="manufacturing_orders_product",
        related_field="product_variant__product",
        store=False,
        description="Product",
        on_delete="SET NULL",
    )
    bom = ManyToOne(
        "Bom",
        related_name="manufacturing_orders",
        required=True,
        description="Bill of Materials",
        on_delete="RESTRICT",
    )
    subcontractor = ManyToOne(
        "Contact",
        related_name="subcontract_manufacturing_orders",
        on_delete="SET NULL",
        description="Subcontractor",
        hint="Set for subcontracted production — the vendor manufactures the product. "
        "Defaults from the BoM's subcontractor when the BoM is a Subcontract BoM.",
    )
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity to Produce",
        precision="uom__rounding",
        suffix_field="uom",
    )
    qty_produced = Float(
        default=0.0,
        description="Quantity Produced",
        precision="uom__rounding",
        suffix_field="uom",
    )
    uom = ManyToOne(
        "UoM",
        related_name="manufacturing_orders",
        description="Unit of Measure",
        on_delete="RESTRICT",
    )

    # Lot for finished product
    lot = ManyToOne(
        "Lot",
        related_name="manufacturing_orders",
        description="Lot/Serial Number",
        on_delete="SET NULL",
        hint="Lot or serial number for the produced product.",
    )

    # Dates
    scheduled_start = Datetime(
        description="Scheduled Start",
        default=lambda self: datetime.now(),
    )
    scheduled_end = Datetime(
        description="Scheduled End",
        calculate="compute_scheduled_end",
        store=True,
    )
    actual_start = Datetime(description="Actual Start")
    actual_end = Datetime(description="Actual End")

    # Location fields
    warehouse = ManyToOne(
        "Warehouse",
        related_name="manufacturing_orders",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_warehouse(),
    )

    async def get_default_warehouse(self):
        company = await get_user_company(self)
        if company:
            Warehouse = get_model("Warehouse")
            return await Warehouse.filter(company=company).order_by("sequence ASC").first()
        return None

    production_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_production",
        description="Production Location",
        on_delete="RESTRICT",
        hint="Location where production happens (virtual Production location).",
    )
    source_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_source",
        description="Components Location",
        on_delete="RESTRICT",
        hint="Location where components are picked from (usually Stock).",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="manufacturing_orders_dest",
        description="Finished Goods Location",
        on_delete="RESTRICT",
        hint="Location where finished goods are stored (usually Stock).",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="manufacturing_orders",
        description="Company",
        on_delete="CASCADE",
        related_field="warehouse__company",
        store=True,
    )
    currency = ManyToOne(
        "Currency",
        related_name="manufacturing_orders",
        description="Currency",
        on_delete="RESTRICT",
        default=lambda self: self.get_default_currency(),
    )

    # Linked transfer for component picking
    picking_transfer = ManyToOne(
        "Transfer",
        related_name="manufacturing_orders_picking",
        description="Component Picking",
        on_delete="SET NULL",
    )

    # Backorder fields
    backorder_of = ManyToOne(
        "ManufacturingOrder",
        related_name="backorders",
        description="Back Order Of",
        on_delete="SET NULL",
    )

    # Multi-level MRP: parent/child MO hierarchy
    parent_manufacturing_order = ManyToOne(
        "ManufacturingOrder",
        related_name="child_manufacturing_orders",
        description="Parent Manufacturing Order",
        on_delete="SET NULL",
        hint="The parent MO that triggered creation of this child MO.",
    )

    # Origin document reference
    origin = Char(max_length=255, description="Source Document")
    note = Text(description="Notes")

    # Computed fields
    progress = Float(
        default=0.0,
        description="Progress (%)",
        calculate="compute_progress",
        store=False,
    )
    total_cost = Monetary(
        default=0.0,
        description="Total Cost",
        currency_field="currency",
        calculate="compute_total_cost",
        store=True,
    )
    is_late = Boolean(
        default=False,
        description="Is Late",
        calculate="compute_is_late",
        store=True,
    )
    is_on_time = Boolean(
        default=False,
        description="On Time",
        calculate="compute_is_on_time",
        store=True,
    )
    cycle_days = Float(
        default=0.0,
        description="Cycle Time (Days)",
        calculate="compute_cycle_days",
        store=True,
    )
    lead_time_days = Float(
        default=0.0,
        description="Lead Time (Days)",
        calculate="compute_lead_time_days",
        store=True,
    )
    components_ready = Boolean(
        default=False,
        description="Components Ready",
        calculate="compute_components_ready",
        store=False,
    )
    availability = Selection(
        choices=["Available", "Partial", "Waiting"],
        description="Availability",
        calculate="compute_availability",
        store=True,
    )
    picking_count = Integer(
        default=0,
        description="Pickings",
        calculate="compute_picking_count",
        store=False,
    )
    child_mo_count = Integer(
        default=0,
        description="Child MOs",
        calculate="compute_child_mo_count",
        store=False,
    )
    scrap_count = Integer(
        default=0,
        description="Scraps",
        calculate="compute_scrap_count",
        store=True,
    )

    async def get_default_currency(self):
        company = await get_user_company(self)
        if company:
            await company.fetch_related("currency")
            return company.currency
        return None

    # =========================================================================
    # COMPUTED FIELDS
    # =========================================================================

    @Model.calculate()
    async def compute_name(self):
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"MO/{str(record.id).zfill(5)}"

    @Model.calculate("quantity", "bom", "scheduled_start")
    async def compute_scheduled_end(self):
        """Estimate end date from BOM operations total duration."""
        for record in self:
            if not record.scheduled_start or not record.bom:
                record.scheduled_end = record.scheduled_start
                continue

            # Ensure scheduled_start is a datetime (may be string from UI effect)
            start = record.scheduled_start
            if isinstance(start, str):
                try:
                    start = datetime.fromisoformat(start)
                except (ValueError, TypeError):
                    record.scheduled_end = record.scheduled_start
                    continue

            await record.fetch_related("bom")
            await record.bom.fetch_related("operations")

            total_minutes = 0
            for op in record.bom.operations or []:
                total_minutes += op.get_total_duration(record.quantity or 1)

            if total_minutes > 0:
                record.scheduled_end = start + timedelta(minutes=total_minutes)
            else:
                record.scheduled_end = record.scheduled_start

    @Model.calculate("qty_produced", "quantity")
    async def compute_progress(self):
        for record in self:
            if not record.quantity or record.quantity <= 0:
                record.progress = 0
                continue
            record.progress = min(100.0, ((record.qty_produced or 0) / record.quantity) * 100)

    @Model.calculate()
    async def compute_total_cost(self):
        """Sum of component costs + work order costs."""
        for record in self:
            component_cost = 0
            work_cost = 0

            # Prefer TransferLines (carry actual `done_qty`); fall back to
            # MO lines (carry `consumed_qty`, or the planned `quantity` as
            # an estimate when nothing has been consumed yet).
            await record.fetch_related("component_lines", "lines", "work_orders")

            if record.component_lines:
                for line in record.component_lines:
                    consumed = line.done_qty or 0
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    unit_cost = await product.get_cost() if product else 0
                    component_cost += consumed * unit_cost
            else:
                for line in record.lines or []:
                    consumed = line.consumed_qty or line.quantity or 0
                    await line.fetch_related("product_variant")
                    await line.product_variant.fetch_related("product")
                    product = line.product_variant.product
                    unit_cost = await product.get_cost() if product else 0
                    component_cost += consumed * unit_cost

            for wo in record.work_orders or []:
                work_cost += wo.cost or 0

            record.total_cost = component_cost + work_cost

    @Model.calculate("scheduled_start", "state")
    async def compute_is_late(self):
        for record in self:
            if record.state in ["Done", "Cancelled"]:
                record.is_late = False
                continue
            if record.scheduled_start and record.scheduled_start < datetime.now():
                record.is_late = record.state in ["Draft", "Confirmed"]
            else:
                record.is_late = False

    @Model.calculate("actual_end", "scheduled_end", "state")
    async def compute_is_on_time(self):
        for record in self:
            if record.state != "Done":
                record.is_on_time = False
                continue
            if record.actual_end and record.scheduled_end:
                record.is_on_time = record.actual_end <= record.scheduled_end
            else:
                record.is_on_time = False

    @Model.calculate("actual_start", "actual_end", "state")
    async def compute_cycle_days(self):
        for record in self:
            if record.state == "Done" and record.actual_start and record.actual_end:
                delta = record.actual_end - record.actual_start
                record.cycle_days = round(delta.total_seconds() / 86400, 1)
            else:
                record.cycle_days = 0.0

    @Model.calculate("actual_end", "scheduled_start", "state")
    async def compute_lead_time_days(self):
        for record in self:
            if record.state == "Done" and record.actual_end and record.scheduled_start:
                delta = record.actual_end - record.scheduled_start
                record.lead_time_days = round(delta.total_seconds() / 86400, 1)
            else:
                record.lead_time_days = 0.0

    @Model.calculate("picking_transfer")
    async def compute_components_ready(self):
        """Check if components are available for production.

        For direct (single-step): ready when first transfer is Ready or Done
        (wizard auto-validates on produce).
        For multi-step: ready when entire chain is Done.
        """
        for record in self:
            if not record._data.get("picking_transfer") and not record._data.get("picking_transfer_id"):
                record.components_ready = False
                continue

            await record.fetch_related("picking_transfer", "warehouse")
            manufacturing_steps = record.warehouse.manufacturing_steps if record.warehouse else "Direct"

            if manufacturing_steps == "Direct":
                # Direct: produce button shows as long as transfer exists (wizard handles validation)
                record.components_ready = record.picking_transfer.state in ["Ready", "In Progress", "Done"]
            else:
                # Multi-step: all transfers in chain must be done
                current = record.picking_transfer
                while current:
                    await current.fetch_related("next_transfers")
                    nexts = current.next_transfers or []
                    if nexts:
                        current = nexts[0]
                    else:
                        break
                record.components_ready = current.state in ["Done", "Cancelled"]

    @Model.calculate("picking_transfer")
    async def compute_availability(self):
        """Aggregate availability from component picking transfer lines."""
        for record in self:
            if record.state in ["Done", "Cancelled"]:
                record.availability = None
                continue

            if not record.picking_transfer:
                record.availability = "Waiting"
                continue

            await record.picking_transfer.fetch_related("lines", "lines__transfer_plan")
            lines = record.picking_transfer.lines or []

            if not lines:
                record.availability = "Available"
                continue

            all_available = True
            any_reserved = False

            for line in lines:
                demand = line.transfer_plan.quantity if line.transfer_plan else (line.planned_qty or 0)
                reserved = line.planned_qty or 0
                if reserved >= demand and demand > 0:
                    any_reserved = True
                elif reserved > 0:
                    all_available = False
                    any_reserved = True
                else:
                    all_available = False

            if all_available and any_reserved:
                record.availability = "Available"
            elif any_reserved:
                record.availability = "Partial"
            else:
                record.availability = "Waiting"

    async def check_material_availability(self, produce_qty=None):
        """Block production when components aren't physically in stock (opt-in).

        Gated by the `mrp_check_material_availability` setting (off by default, so
        existing behaviour — produce reserves inline — is unchanged). When on, the
        on-hand quantity of each component at the MO's source location must cover
        the demand for the quantity being produced. We check on-hand (not reserved)
        so this MO's own reservation isn't double-counted and no pre-reservation
        step is required.
        """
        Configuration = get_model("Configuration")
        if not await Configuration.get_config("mrp_check_material_availability"):
            return

        await self.fetch_related("lines", "source_location")
        if not self.source_location:
            return

        StockLevel = get_model("StockLevel")
        mo_qty = self.quantity or 0
        ratio = (produce_qty / mo_qty) if (produce_qty and mo_qty) else 1.0

        shortages = []
        for line in self.lines or []:
            await line.fetch_related("product_variant")
            if not line.product_variant:
                continue
            required = (line.quantity or 0) * ratio
            if required <= 0:
                continue
            on_hand = (
                await StockLevel.filter(
                    product_variant=line.product_variant,
                    location=self.source_location,
                ).sum("quantity")
                or 0
            )
            if on_hand < required:
                await line.product_variant.get_display_name()
                shortages.append(f"  • {line.product_variant.display_name}: need {required:g}, on hand {on_hand:g}")

        if shortages:
            raise UserError(
                f"Cannot produce {self.name} — components short at "
                f"{self.source_location.complete_name or self.source_location.name}:\n"
                + "\n".join(shortages)
                + "\n\nReplenish stock, or turn off 'Check Material Availability' in Manufacturing settings."
            )

    @Model.calculate("picking_transfer")
    async def compute_picking_count(self):
        for record in self:
            record.picking_count = 1 if record.picking_transfer else 0

    @Model.calculate()
    async def compute_child_mo_count(self):
        ids = [r.id for r in self if r.id]
        if not ids:
            for record in self:
                record.child_mo_count = 0
            return
        MO = get_model("ManufacturingOrder")
        rows = await MO.filter(parent_manufacturing_order__in=ids).values("parent_manufacturing_order").all()
        count_map = {}
        for row in rows:
            pid = row["parent_manufacturing_order"]
            count_map[pid] = count_map.get(pid, 0) + 1
        for record in self:
            record.child_mo_count = count_map.get(record.id, 0)

    @Model.calculate()
    async def compute_scrap_count(self):
        ids = [r.id for r in self if r.id]
        if not ids:
            for record in self:
                record.scrap_count = 0
            return
        ScrapOrder = get_model("ScrapOrder")
        rows = await ScrapOrder.filter(manufacturing_order__in=ids).values("manufacturing_order").all()
        count_map = {}
        for row in rows:
            mid = row["manufacturing_order"]
            count_map[mid] = count_map.get(mid, 0) + 1
        for record in self:
            record.scrap_count = count_map.get(record.id, 0)

    # =========================================================================
    # UI EFFECTS
    # =========================================================================

    @Model.ui_effect("product_variant")
    async def on_product_variant_change(self):
        """Resolve BOM and UoM when variant is selected."""
        if not self.product_variant:
            return

        await self.fetch_related("product_variant")
        await self.product_variant.fetch_related("product")
        product = self.product_variant.product

        # Set default BOM
        Bom = get_model("Bom")
        bom = await Bom.find_bom(product=product, product_variant=self.product_variant, type="Normal")
        if bom:
            self.bom = bom

        # Set UoM from product
        await product.fetch_related("uom")
        if product.uom:
            self.uom = product.uom

    @Model.ui_effect("bom", "quantity")
    async def on_bom_change(self):
        """Populate component lines from BOM."""
        if not self.bom:
            self.lines = []
            return

        await self.fetch_related("bom")
        await self.bom.fetch_related("lines")

        bom_qty = self.bom.quantity or 1.0
        ratio = (self.quantity or 1.0) / bom_qty

        MOLine = get_model("ManufacturingOrderLine")
        new_lines = []
        for bom_line in self.bom.lines or []:
            if bom_line.is_byproduct:
                continue
            await bom_line.fetch_related("component_variant", "uom")

            new_line = await MOLine.new(
                {
                    "product_variant": bom_line.component_variant.id,
                    "quantity": bom_line.quantity * ratio,
                    "uom": bom_line.uom.id if bom_line.uom else None,
                }
            )
            new_lines.append(new_line)

        self.lines = new_lines

    @Model.ui_effect("warehouse")
    async def on_warehouse_change(self):
        """Set default locations from warehouse."""
        if self.warehouse:
            await self.fetch_related("warehouse")
            await self.warehouse.fetch_related("location_stock", "location_production")
            if self.warehouse.location_stock:
                self.source_location = self.warehouse.location_stock
                self.dest_location = self.warehouse.location_stock
            if self.warehouse.location_production:
                self.production_location = self.warehouse.location_production

    # =========================================================================
    # VALIDATIONS
    # =========================================================================

    @Model.validate("quantity")
    async def validate_quantity(self):
        if (self.quantity or 0) <= 0:
            raise UserError("Quantity to produce must be greater than zero.")

    @Model.validate("bom", "product_variant")
    async def validate_bom_product_match(self):
        if self.bom and self.product_variant:
            await self.fetch_related("bom", "product_variant")
            await self.product_variant.fetch_related("product")
            await self.bom.fetch_related("product", "product_variant")
            if self.bom.product.id != self.product_variant.product.id:
                raise UserError("The selected BOM does not belong to this product.")
            if self.bom.product_variant and self.product_variant:
                if self.bom.product_variant.id != self.product_variant.id:
                    raise UserError("The selected BOM is for a different variant than the one selected.")

    @Model.validate("bom")
    async def validate_bom_type(self):
        if self.bom:
            await self.fetch_related("bom")
            if self.bom.type not in ("Normal", "Subcontract"):
                raise UserError("Manufacturing orders can only use Normal or Subcontract BOMs, not Kit BOMs.")

    # =========================================================================
    # LIFECYCLE HOOKS
    # =========================================================================

    async def create(cls, records):
        # Resolve default locations from the warehouse BEFORE the insert,
        # so the initial record already has them set. This avoids a noisy
        # "None → WH/Production" change entry in the chatter that would
        # otherwise appear immediately after "Record Created".
        Warehouse = get_model("Warehouse")
        Location = get_model("Location")

        fallback_production_loc = None
        for record in records:
            warehouse_ref = record.get("warehouse")
            if not warehouse_ref:
                continue
            warehouse = warehouse_ref
            if isinstance(warehouse, int):
                warehouse = await Warehouse.filter(id=warehouse_ref).first()
            if not warehouse:
                continue
            await warehouse.fetch_related("location_stock", "location_production")

            if not record.get("production_location"):
                if warehouse.location_production:
                    record["production_location"] = warehouse.location_production.id
                else:
                    if fallback_production_loc is None:
                        fallback_production_loc = await Location.filter(
                            location_type="Production",
                        ).first()
                    if fallback_production_loc:
                        record["production_location"] = fallback_production_loc.id

            if not record.get("source_location") and warehouse.location_stock:
                record["source_location"] = warehouse.location_stock.id

            if not record.get("dest_location") and warehouse.location_stock:
                record["dest_location"] = warehouse.location_stock.id

        result = await super().create(records)

        # Name depends on the auto-assigned id, so it can only be computed
        # after the insert. The `_from_compute_cascade` flag tells the ORM
        # this is a derived-value write, not a user edit, so the chatter
        # stays quiet (otherwise you'd see "Reference: None → MO/00069"
        # right after "Record Created").
        for mo in result:
            await mo.compute_name()
            await mo.with_ctx(_from_compute_cascade=True).update(name=mo.name)

        return result

    # =========================================================================
    # ACTIONS
    # =========================================================================

    async def action_confirm(self):
        """
        Confirm the manufacturing order.

        1. Create WorkOrders from BOM operations
        2. Create child MOs for components that have their own Normal BOMs (multi-level MRP)
        3. Create a Transfer for component picking (Stock -> Production)
        4. Confirm the picking transfer (reserves components)
        """
        if self.state != "Draft":
            raise UserError("Only draft manufacturing orders can be confirmed.")

        await self.fetch_related(
            "bom",
            "product_variant",
            "warehouse",
            "production_location",
            "source_location",
            "dest_location",
        )
        await self.bom.fetch_related("lines", "operations", "subcontractor")

        # Expand BOM into component lines if they haven't been populated yet.
        # In the UI flow the `on_bom_change` effect builds these lines before
        # confirm; child/backorder/split MOs expand them explicitly via
        # `_expand_bom_lines()` before calling `action_confirm()`. Guard against
        # double-expansion so this stays a no-op when lines already exist.
        await self.fetch_related("lines")
        if not self.lines:
            await self._expand_bom_lines()

        # Subcontracted production is performed by an external vendor, so the BoM's
        # subcontractor carries onto the order and no internal work orders are made.
        subcontracted = self.bom.type == "Subcontract"
        if subcontracted and not self.subcontractor_id and self.bom.subcontractor:
            await self.update(subcontractor=self.bom.subcontractor)

        # 1. Create work orders from operations (skipped when subcontracted —
        #    the vendor performs the labor, not internal work centers).
        if not subcontracted:
            await self._create_work_orders()

        # 2. Create child MOs for manufactured components (multi-level explosion)
        await self._create_child_mos()

        # 3. Create picking transfer for multi-step warehouses
        await self._create_picking_transfer()

        await self.update(state="Confirmed")

    async def _expand_bom_lines(self):
        """Expand BOM lines into ManufacturingOrderLines."""
        MOLine = get_model("ManufacturingOrderLine")

        await self.bom.fetch_related("lines")
        bom_qty = self.bom.quantity or 1.0
        ratio = (self.quantity or 1.0) / bom_qty

        lines_data = []
        for bom_line in self.bom.lines or []:
            if bom_line.is_byproduct:
                continue
            await bom_line.fetch_related("component_variant", "uom")

            lines_data.append(
                {
                    "manufacturing_order": self,
                    "product_variant": bom_line.component_variant,
                    "quantity": bom_line.quantity * ratio,
                    "uom": bom_line.uom.id if bom_line.uom else None,
                }
            )

        if lines_data:
            await MOLine.create(lines_data)

    async def _create_work_orders(self):
        """Create WorkOrders from BOM operations."""
        env = env_ctx.get()
        WorkOrder = get_model("WorkOrder")

        await self.bom.fetch_related("operations")
        operations = self.bom.operations or []

        if not operations:
            return

        wo_data = []
        for op in sorted(operations, key=lambda o: o.sequence):
            await op.fetch_related("work_center")
            wo_data.append(
                {
                    "manufacturing_order": self,
                    "name": op.name,
                    "sequence": op.sequence,
                    "work_center": op.work_center,
                    "bom_operation": op,
                    "expected_duration": op.get_total_duration(self.quantity or 1),
                    "quantity": self.quantity,
                }
            )

        if wo_data:
            await WorkOrder.create(wo_data)

    async def _create_child_mos(self):
        """
        Multi-level MRP explosion: create child MOs for components that
        have their own Normal BOM.

        For each MO line, if the component's product has an active Normal BOM,
        a child MO is created and auto-confirmed (which recursively triggers
        its own child MO creation down the BOM tree).

        Child MOs produce into the parent MO's source location (Stock),
        so the parent's picking transfer can reserve the output.
        """
        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")
        Bom = get_model("Bom")

        await self.fetch_related("lines")

        for line in self.lines or []:
            await line.fetch_related("product_variant", "uom")
            await line.product_variant.fetch_related("product")
            component_product = line.product_variant.product

            # Check if this component has a Normal BOM (manufactured item)
            child_bom = await Bom.find_bom(
                product=component_product,
                product_variant=line.product_variant,
                type="Normal",
            )

            if not child_bom:
                continue

            # Create a child MO to produce this component
            child_mo = await MO.create(
                product_variant=line.product_variant,
                bom=child_bom,
                quantity=line.quantity,
                uom=line.uom.id if line.uom else None,
                warehouse=self.warehouse,
                production_location=self.production_location,
                source_location=self.source_location,
                dest_location=self.source_location,  # produce into parent's source (Stock)
                scheduled_start=self.scheduled_start,
                parent_manufacturing_order=self,
                origin=self.name,
            )

            # Expand BOM into lines, then confirm (which triggers child's own _create_child_mos)
            await child_mo.fetch_related("bom")
            await child_mo.bom.fetch_related("lines")
            await child_mo._expand_bom_lines()
            await child_mo.action_confirm()

    async def _create_picking_transfer(self):
        """Create picking transfer from MO lines, confirm to get transfer lines.

        Always creates a transfer — even for direct (single-step) warehouses.
        The transfer is the execution engine for component consumption.
        Transfer lines appear on the MO form after confirm for lot/serial selection.

        For multi-step warehouses, creates a chain of transfers.
        """
        await self.fetch_related("lines", "source_location", "production_location", "warehouse")
        await self.warehouse.fetch_related(
            "location_stock",
            "location_production",
            "location_pre_production",
            "location_pick_qc",
        )

        if not self.lines:
            return

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")

        transfer_type = await TransferType.get_internal_transfer_type(warehouse=self.warehouse)
        if not transfer_type:
            raise UserError("No internal transfer type found for component picking.")

        chain = self.warehouse.get_manufacturing_pick_chain()

        # Build plan data from MO lines
        plans_data = []
        for line in self.lines:
            await line.fetch_related("product_variant", "uom", "route")
            if (line.quantity or 0) <= 0:
                continue
            plans_data.append(
                {
                    "product_variant": line.product_variant,
                    "quantity": line.quantity,
                    "uom": line.uom,
                    "route": line.route,
                }
            )

        if not plans_data:
            return

        # Create the first transfer
        first_transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=self.warehouse,
            source_location=chain[0],
            dest_location=chain[1],
            scheduled_date=self.scheduled_start,
            origin=self.name,
        )

        for plan in plans_data:
            await TransferPlan.create(transfer=first_transfer, **plan)

        # Create chained downstream transfers for multi-step
        previous_transfer = first_transfer
        for i in range(1, len(chain) - 1):
            next_transfer = await Transfer.create(
                transfer_type=transfer_type,
                warehouse=self.warehouse,
                source_location=chain[i],
                dest_location=chain[i + 1],
                origin_transfer=previous_transfer,
                chain_state="Pending",
                scheduled_date=self.scheduled_start,
                origin=self.name,
            )
            for plan in plans_data:
                await TransferPlan.create(transfer=next_transfer, **plan)
            previous_transfer = next_transfer

        # Confirm first transfer (reserves stock, creates transfer lines)
        await first_transfer.action_confirm()

        # Link all transfer lines in the chain to this MO
        TransferLine = get_model("TransferLine")
        current = first_transfer
        while current:
            tl_lines = await TransferLine.filter(transfer=current).all()
            for tl in tl_lines:
                await tl.update(manufacturing_order=self)
            await current.fetch_related("next_transfers")
            nexts = current.next_transfers or []
            current = nexts[0] if nexts else None

        await self.update(picking_transfer=first_transfer)

    async def action_start(self):
        """Start production."""
        if self.state != "Confirmed":
            raise UserError("Only confirmed manufacturing orders can be started.")

        updates = {"state": "In Progress", "actual_start": datetime.now()}
        await self.update(**updates)

        # Auto-start first work order
        await self.fetch_related("work_orders")
        work_orders = sorted(
            [wo for wo in (self.work_orders or []) if wo.state == "Pending"],
            key=lambda wo: wo.sequence,
        )
        if work_orders:
            await work_orders[0].action_start()

    async def action_produce(self):
        """Open the produce wizard."""
        if self.state not in ["In Progress", "Confirmed"]:
            raise UserError("Only confirmed or in-progress orders can be produced.")

        return {
            "type": "wizard",
            "model": "ProduceWizard",
            "title": "Produce",
            "ctx": {
                "active_id": self.id,
                "default_manufacturing_order": self.id,
            },
        }

    async def _create_backorder(self, produced_qty):
        """Create a backorder for remaining quantity."""
        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")

        remaining = (self.quantity or 0) - produced_qty
        if remaining <= 0:
            return

        backorder = await MO.create(
            product_variant=self.product_variant,
            bom=self.bom,
            quantity=remaining,
            warehouse=self.warehouse,
            production_location=self.production_location,
            source_location=self.source_location,
            dest_location=self.dest_location,
            scheduled_start=self.scheduled_start,
            backorder_of=self,
            origin=self.origin or self.name,
        )

        await backorder.fetch_related("bom")
        await backorder.bom.fetch_related("lines")
        await backorder._expand_bom_lines()
        await backorder.action_confirm()

    async def action_cancel(self):
        """Cancel the manufacturing order and its child MOs."""
        if self.state == "Done":
            raise UserError("Cannot cancel a completed manufacturing order.")

        # Cancel child manufacturing orders first
        await self.fetch_related("child_manufacturing_orders")
        for child_mo in self.child_manufacturing_orders or []:
            if child_mo.state not in ["Done", "Cancelled"]:
                await child_mo.action_cancel()

        # Cancel picking transfer
        await self.fetch_related("picking_transfer")
        if self.picking_transfer and self.picking_transfer.state not in ["Done", "Cancelled"]:
            await self.picking_transfer.action_cancel()

        # Cancel work orders
        await self.fetch_related("work_orders")
        for wo in self.work_orders or []:
            if wo.state not in ["Done", "Cancelled"]:
                await wo.action_cancel()

        await self.update(state="Cancelled")

    async def action_draft(self):
        """Reset to draft."""
        if self.state != "Cancelled":
            raise UserError("Only cancelled manufacturing orders can be reset to draft.")
        await self.update(state="Draft")

    async def action_scrap(self):
        """Create a scrap order linked to this MO."""
        if self.state not in ["In Progress", "Confirmed"]:
            raise UserError("Can only scrap from confirmed or in-progress manufacturing orders.")

        env = env_ctx.get()
        ScrapOrder = get_model("ScrapOrder")

        await self.fetch_related("product_variant", "production_location")

        scrap = await ScrapOrder.create(
            manufacturing_order=self,
            product_variant=self.product_variant,
            source_location=self.production_location,
        )

        return await get_action(model="ScrapOrder", record_id=scrap.id)

    async def action_view_picking(self):
        """Navigate to the component picking transfer."""
        await self.fetch_related("picking_transfer")
        if not self.picking_transfer:
            raise UserError("No component picking transfer linked.")
        return await get_action(
            model="Transfer",
            record_id=self.picking_transfer.id,
        )

    async def action_view_child_mos(self):
        """View child manufacturing orders."""
        return await get_action(
            identifier="manufacturing_order_action",
            global_filter=f"Q(parent_manufacturing_order__eq={self.id})",
            ctx={"default_parent_manufacturing_order": self.id},
        )

    async def action_view_scraps(self):
        """View scrap orders linked to this MO."""
        return await get_action(
            identifier="scrap_order_action",
            global_filter=f"Q(manufacturing_order__eq={self.id})",
        )

    async def action_split(self, split_qty=None):
        """
        Split this MO into two: keep split_qty here, create new MO for the rest.

        If split_qty is not provided, splits in half (floor).
        Only available on Confirmed or In Progress MOs.

        The new MO is created in Draft state for the split-off quantity.
        This MO's quantity and all related records are proportionally adjusted.
        """
        if self.state not in ["Confirmed", "In Progress"]:
            raise UserError("Only confirmed or in-progress orders can be split.")

        original_qty = self.quantity or 0
        if original_qty <= 1:
            raise UserError("Cannot split an order with quantity of 1 or less.")

        if split_qty is None:
            split_qty = original_qty / 2

        if split_qty <= 0 or split_qty >= original_qty:
            raise UserError("Split quantity must be between 0 and the current quantity.")

        remaining_qty = original_qty - split_qty
        ratio = remaining_qty / original_qty

        env = env_ctx.get()
        MO = get_model("ManufacturingOrder")

        await self.fetch_related(
            "product_variant",
            "bom",
            "warehouse",
            "production_location",
            "source_location",
            "dest_location",
            "lot",
            "parent_manufacturing_order",
        )

        # 1. Create a new MO in Draft for the split-off quantity
        new_mo = await MO.create(
            product_variant=self.product_variant,
            bom=self.bom,
            quantity=split_qty,
            uom=self.uom,
            warehouse=self.warehouse,
            production_location=self.production_location,
            source_location=self.source_location,
            dest_location=self.dest_location,
            lot=self.lot,
            scheduled_start=self.scheduled_start,
            parent_manufacturing_order=self.parent_manufacturing_order,
            origin=self.name,
        )

        # Expand BOM into lines for the new MO
        await new_mo.fetch_related("bom")
        await new_mo.bom.fetch_related("lines")
        await new_mo._expand_bom_lines()

        # 2. Adjust current MO's quantity
        await self.update(quantity=remaining_qty)

        # 3. Proportionally adjust component lines
        await self.fetch_related("lines")
        for line in self.lines or []:
            new_qty = (line.quantity or 0) * ratio
            await line.update(quantity=new_qty)

        # 4. Adjust picking transfer lines
        await self.fetch_related("picking_transfer")
        if self.picking_transfer:
            TransferLine = get_model("TransferLine")
            pick_lines = await TransferLine.filter(transfer=self.picking_transfer).all()
            for pl in pick_lines:
                new_planned = (pl.planned_qty or 0) * ratio
                await pl.update(planned_qty=new_planned)

        # 5. Adjust work order quantities and durations
        await self.fetch_related("work_orders")
        for wo in self.work_orders or []:
            new_wo_qty = (wo.quantity or 0) * ratio
            new_duration = (wo.expected_duration or 0) * ratio
            await wo.update(quantity=new_wo_qty, expected_duration=new_duration)

        return await get_action(model="ManufacturingOrder", record_id=new_mo.id)

    async def action_merge(cls, records):
        """
        Merge multiple MOs into one.

        All MOs must have the same product, variant, and BOM.
        All must be in Draft state. The first MO becomes the target;
        others are deleted after their quantities are summed.

        Returns the merged (target) MO.
        """
        if not records or len(records) < 2:
            raise UserError("Select at least two manufacturing orders to merge.")

        # Validate all MOs
        for mo in records:
            if mo.state != "Draft":
                raise UserError(f"All manufacturing orders must be in Draft state to merge. {mo.name} is {mo.state}.")

        # Fetch related data for comparison
        for mo in records:
            await mo.fetch_related("product_variant", "bom")

        target = records[0]
        for mo in records[1:]:
            if mo.product_variant.id != target.product_variant.id:
                raise UserError("All manufacturing orders must be for the same product variant.")
            if mo.bom.id != target.bom.id:
                raise UserError("All manufacturing orders must use the same Bill of Materials.")

        # Sum quantities and merge into target
        total_qty = sum(mo.quantity or 0 for mo in records)

        # Delete the other MOs (they're Draft, no related records to worry about)
        for mo in records[1:]:
            await mo.delete()

        await target.update(quantity=total_qty)

        return await get_action(model="ManufacturingOrder", record_id=target.id)

    # =========================================================================
    # FINITE CAPACITY SCHEDULING
    # =========================================================================

    async def run_scheduled_planning(cls):
        """
        Cron job: finite capacity forward-schedule confirmed MOs.

        Processes MOs in topological order: child MOs (leaf nodes) are
        scheduled first, then their parents. This ensures child MOs finish
        before their parent needs the components.

        Within each level, MOs are ordered by priority (highest first)
        then scheduled_start (earliest first).
        """
        mos = (
            await cls.filter(
                state="Confirmed",
            )
            .order_by("priority DESC", "scheduled_start ASC")
            .all()
        )

        # Topological sort: schedule child MOs before parents
        # Child MOs have parent_manufacturing_order set; parents don't
        children = []
        parents = []
        for mo in mos:
            if mo._data.get("parent_manufacturing_order") or mo._data.get("parent_manufacturing_order_id"):
                children.append(mo)
            else:
                parents.append(mo)

        # Schedule children first, then parents
        for mo in children + parents:
            await mo._schedule_forward()

    async def _schedule_forward(self):
        """Forward-schedule this MO's work orders using finite capacity."""
        await self.fetch_related("work_orders")
        work_orders = sorted(
            [wo for wo in (self.work_orders or []) if wo.state in ["Pending", "Ready"]],
            key=lambda wo: wo.sequence,
        )

        if not work_orders:
            return

        current_dt = self.scheduled_start or datetime.now()

        for wo in work_orders:
            await wo.fetch_related("work_center")
            wc = wo.work_center
            if not wc:
                continue

            # Adjust duration for work center efficiency
            raw_duration = wo.expected_duration or 0
            efficiency = (wc.time_efficiency or 100.0) / 100.0
            adjusted_duration = raw_duration / efficiency if efficiency > 0 else raw_duration

            # Find the next available slot on this work center
            slot = await wc.find_next_available_slot(
                after_dt=current_dt,
                duration_minutes=adjusted_duration,
            )

            if slot:
                slot_start, slot_end, shift = slot
                await wo.update(
                    scheduled_start=slot_start,
                    scheduled_end=slot_end,
                )
                # Next work order can start after this one finishes
                current_dt = slot_end
            else:
                # No slot found within max_days - schedule at current_dt as fallback
                await wo.update(
                    scheduled_start=current_dt,
                    scheduled_end=current_dt + timedelta(minutes=adjusted_duration),
                )
                current_dt = current_dt + timedelta(minutes=adjusted_duration)

        # Update MO scheduled_end to when the last work order finishes
        if work_orders:
            await self.update(scheduled_end=current_dt)

    async def _schedule_backward(self, deadline_dt):
        """
        Backward-schedule this MO's work orders from a deadline.

        Schedules in reverse order: last operation first, working backward
        to determine the latest possible start time.

        Args:
            deadline_dt: the datetime by which the MO must be complete
        """
        await self.fetch_related("work_orders")
        work_orders = sorted(
            [wo for wo in (self.work_orders or []) if wo.state in ["Pending", "Ready"]],
            key=lambda wo: wo.sequence,
            reverse=True,
        )

        if not work_orders:
            return

        current_deadline = deadline_dt

        for wo in work_orders:
            await wo.fetch_related("work_center")
            wc = wo.work_center
            if not wc:
                continue

            raw_duration = wo.expected_duration or 0
            efficiency = (wc.time_efficiency or 100.0) / 100.0
            adjusted_duration = raw_duration / efficiency if efficiency > 0 else raw_duration

            slot = await wc.schedule_backward(
                deadline_dt=current_deadline,
                duration_minutes=adjusted_duration,
            )

            if slot:
                slot_start, slot_end, shift = slot
                await wo.update(
                    scheduled_start=slot_start,
                    scheduled_end=slot_end,
                )
                current_deadline = slot_start
            else:
                # Fallback
                slot_start = current_deadline - timedelta(minutes=adjusted_duration)
                await wo.update(
                    scheduled_start=slot_start,
                    scheduled_end=current_deadline,
                )
                current_deadline = slot_start

        # Update MO scheduled_start to when the first work order starts
        await self.update(
            scheduled_start=current_deadline,
            scheduled_end=deadline_dt,
        )
