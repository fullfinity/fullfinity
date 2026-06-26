from fullfinity.engine.base import *
from fullfinity.engine.core.models.action_builder import get_action
from datetime import datetime, timedelta, time


class PickingBatch(Model):
    """
    Batch picking groups multiple transfers for efficient warehouse operations.

    Features:
    - Manual batch creation or auto-generation via wave schedules
    - Zone-based picking with dedicated pickers per zone
    - Optimized pick path based on bin coordinates
    - Line-by-line pick confirmation
    - Partial pick handling with auto-backorder
    """

    _verbose_name = "Batch Picking"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_date DESC", "name DESC"]

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    state = Selection(
        choices=["Draft", "Waiting", "In Progress", "Done", "Cancelled"],
        default="Draft",
        max_length=20,
        description="Status",
    )

    # Batch type
    batch_type = Selection(
        choices=["Manual", "Wave"],
        default="Manual",
        max_length=20,
        description="Batch Type",
        hint="Manual: created by user. Wave: auto-generated from schedule.",
    )

    # Wave reference (if created by wave schedule)
    wave_schedule = ManyToOne(
        "WaveSchedule",
        related_name="picking_batches",
        description="Wave Schedule",
        on_delete="SET NULL",
    )

    # Scheduling
    scheduled_date = Datetime(
        description="Scheduled Date",
        hint="Planned date/time for this batch",
    )
    start_date = Datetime(
        description="Start Date",
        hint="When picking actually started",
    )
    done_date = Datetime(
        description="Completed Date",
    )

    # Assignment
    picker = ManyToOne(
        "User",
        related_name="picking_batches",
        description="Assigned Picker",
        on_delete="SET NULL",
    )

    # Zone picking
    zone = ManyToOne(
        "Location",
        related_name="picking_batches_zone",
        description="Zone",
        on_delete="SET NULL",
        hint="Limit picks to this zone/parent location",
    )

    # Warehouse scope
    warehouse = ManyToOne(
        "Warehouse",
        related_name="picking_batches",
        description="Warehouse",
        on_delete="CASCADE",
    )

    # Transfer type filter
    transfer_type = ManyToOne(
        "TransferType",
        related_name="picking_batches",
        description="Transfer Type",
        on_delete="SET NULL",
        hint="Only include transfers of this type",
    )

    # Transfers in this batch
    transfers = ManyToMany(
        "Transfer",
        through="FkPickingBatchTransfer",
        related_name="picking_batches",
        description="Transfers",
    )

    # Pick lines (flattened for efficient picking)
    pick_lines = OneToMany(
        related_model="BatchPickLine",
        related_name="batch",
        description="Pick Lines",
    )

    # Computed stats
    transfer_count = Integer(
        default=0,
        calculate="compute_transfer_count",
        store=False,
        description="Transfer Count",
    )
    line_count = Integer(
        default=0,
        calculate="compute_line_count",
        store=False,
        description="Lines",
    )
    done_line_count = Integer(
        default=0,
        calculate="compute_done_line_count",
        store=False,
        description="Done",
    )
    progress = Float(
        default=0,
        precision=1,
        calculate="compute_progress",
        store=False,
        description="Progress %",
    )

    note = Text(description="Notes")

    # Company
    company = ManyToOne(
        "Company",
        related_name="picking_batches",
        description="Company",
        on_delete="CASCADE",
    )

    @Model.calculate()
    async def compute_name(self):
        """Generate sequence-based name."""
        if not self.id:
            self.name = "New"
            return
        self.name = f"BATCH/{str(self.id).zfill(5)}"

    async def compute_transfer_count(self):
        """Count transfers in batch using database aggregation."""
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        self.transfer_count = await FkPickingBatchTransfer.filter(picking_batch=self).count()

    async def compute_line_count(self):
        """Count total pick lines using database aggregation."""
        BatchPickLine = get_model("BatchPickLine")
        self.line_count = await BatchPickLine.filter(batch=self).count()

    async def compute_done_line_count(self):
        """Count completed pick lines using database aggregation."""
        BatchPickLine = get_model("BatchPickLine")
        self.done_line_count = await BatchPickLine.filter(batch=self, state="Done").count()

    async def compute_progress(self):
        """Calculate batch completion progress based on pick lines.

        Uses database aggregation for efficiency.
        """
        BatchPickLine = get_model("BatchPickLine")

        total_count = await BatchPickLine.filter(batch=self).count()
        if total_count == 0:
            self.progress = 0
            return

        done_count = await BatchPickLine.filter(batch=self, state="Done").count()
        self.progress = (done_count / total_count) * 100

    async def action_confirm(self):
        """Confirm the batch and generate pick lines."""
        if self.state != "Draft":
            raise UserError("Only draft batches can be confirmed.")

        await self.fetch_related("transfers")
        if not self.transfers:
            raise UserError("Cannot confirm an empty batch. Add transfers first.")

        # Confirm all draft transfers
        for transfer in self.transfers or []:
            if transfer.state == "Draft":
                await transfer.action_confirm()

        # Generate pick lines from transfer lines
        await self._generate_pick_lines()

        self.state = "Waiting"
        await self.save()

    async def _generate_pick_lines(self):
        """Generate flattened pick lines from all transfer lines."""
        BatchPickLine = get_model("BatchPickLine")

        await self.fetch_related("transfers", "zone")

        for transfer in self.transfers or []:
            await transfer.fetch_related("lines", "source_location")

            for line in transfer.lines or []:
                await line.fetch_related("product_variant", "lot")

                # Get source location for this line (may differ from transfer source)
                source_loc = transfer.source_location

                # Zone filtering: skip if not in zone
                if self.zone:
                    if not await self._is_location_in_zone(source_loc, self.zone):
                        continue

                # Get bin coordinates for pick optimization
                posx, posy, posz = 0, 0, 0
                if source_loc:
                    posx = source_loc.posx or 0
                    posy = source_loc.posy or 0
                    posz = source_loc.posz or 0

                await BatchPickLine.create(
                    batch=self,
                    transfer=transfer,
                    transfer_line=line,
                    product_variant=line.product_variant,
                    lot=line.lot,
                    source_location=source_loc,
                    planned_qty=line.planned_qty,
                    # Store coordinates for sorting
                    location_posx=posx,
                    location_posy=posy,
                    location_posz=posz,
                )

    async def _is_location_in_zone(self, location, zone):
        """Check if location is within the zone (zone or child of zone).

        Uses cycle detection to prevent infinite loops if location
        hierarchy has circular references.
        """
        if not location or not zone:
            return False

        if location.id == zone.id:
            return True

        # Walk up parent chain with cycle detection
        visited = {location.id}
        current = location

        while current.parent_id:
            await current.fetch_related("parent")
            current = current.parent

            # Prevent infinite loop from circular hierarchy
            if current.id in visited:
                break
            visited.add(current.id)

            if current.id == zone.id:
                return True

        return False

    async def action_start(self):
        """Start picking - assigns picker and optimizes pick sequence."""
        if self.state != "Waiting":
            raise UserError("Only waiting batches can be started.")

        # Optimize pick sequence based on location coordinates
        await self._optimize_pick_sequence()

        self.state = "In Progress"
        self.start_date = datetime.now()
        await self.save()

    async def _optimize_pick_sequence(self):
        """
        Optimize pick line sequence for efficient warehouse traversal.
        Uses serpentine/S-pattern: alternate direction each aisle.
        """
        await self.fetch_related("pick_lines")

        if not self.pick_lines:
            return

        # Sort by aisle (posx), then alternate posy direction per aisle
        lines_with_coords = []
        for line in self.pick_lines:
            lines_with_coords.append(
                {
                    "line": line,
                    "posx": line.location_posx or 0,
                    "posy": line.location_posy or 0,
                    "posz": line.location_posz or 0,
                }
            )

        # Group by aisle (posx)
        aisles = {}
        for item in lines_with_coords:
            aisle = item["posx"]
            if aisle not in aisles:
                aisles[aisle] = []
            aisles[aisle].append(item)

        # Sort aisles
        sorted_aisles = sorted(aisles.keys())

        # Build optimized sequence with serpentine pattern
        sequence = 1
        for i, aisle in enumerate(sorted_aisles):
            aisle_lines = aisles[aisle]
            # Alternate direction: even aisles go up, odd go down
            reverse = i % 2 == 1
            aisle_lines.sort(key=lambda x: (x["posy"], x["posz"]), reverse=reverse)

            for item in aisle_lines:
                await item["line"].update(pick_sequence=sequence)
                sequence += 1

    async def action_done(self):
        """Mark batch as done and process partial picks."""
        if self.state != "In Progress":
            raise UserError("Only in-progress batches can be completed.")

        await self.fetch_related("pick_lines")

        # Check for incomplete picks
        has_incomplete = False
        for pick_line in self.pick_lines or []:
            if pick_line.state not in ["Done", "Cancelled"]:
                has_incomplete = True
                break

        if has_incomplete:
            raise UserError("Some pick lines are incomplete. Complete or skip all lines before closing the batch.")

        # Update transfer done quantities and create backorders if needed
        await self._finalize_transfers()

        self.state = "Done"
        self.done_date = datetime.now()
        await self.save()

    async def _finalize_transfers(self):
        """Update transfers with picked quantities and create backorders."""
        await self.fetch_related("pick_lines")

        # Group pick lines by transfer line
        by_transfer_line = {}
        for pick_line in self.pick_lines or []:
            tl_id = pick_line.transfer_line_id
            if tl_id not in by_transfer_line:
                by_transfer_line[tl_id] = []
            by_transfer_line[tl_id].append(pick_line)

        # Update each transfer line's done_qty
        TransferLine = get_model("TransferLine")
        for tl_id, pick_lines in by_transfer_line.items():
            total_done = sum(pl.done_qty or 0 for pl in pick_lines)
            transfer_line = await TransferLine.filter(id=tl_id).first()
            if transfer_line:
                await transfer_line.update(done_qty=total_done)

        # Validate each transfer (will create backorders for partials)
        await self.fetch_related("transfers")
        for transfer in self.transfers or []:
            if transfer.state not in ["Done", "Cancelled"]:
                try:
                    await transfer.action_validate()
                except Exception:
                    # Transfer may already be validated or have issues
                    pass

    async def action_cancel(self):
        """Cancel the batch."""
        if self.state == "Done":
            raise UserError("Cannot cancel a completed batch.")

        # Cancel all pick lines
        await self.fetch_related("pick_lines")
        for pick_line in self.pick_lines or []:
            if pick_line.state != "Cancelled":
                await pick_line.update(state="Cancelled")

        self.state = "Cancelled"
        await self.save()

    async def action_add_ready_transfers(self, max_transfers=None):
        """
        Add all ready transfers matching criteria to this batch.

        Args:
            max_transfers: Optional limit on number of transfers to add

        Returns:
            Number of transfers added
        """
        Transfer = get_model("Transfer")

        filters = {
            "state": "Ready",
        }
        if self.warehouse:
            filters["warehouse"] = self.warehouse
        if self.transfer_type:
            filters["transfer_type"] = self.transfer_type

        query = Transfer.filter(**filters).order_by("scheduled_date ASC")
        if max_transfers:
            ready_transfers = await query.limit(max_transfers).all()
        else:
            ready_transfers = await query.all()

        # Link transfers to batch
        added = 0
        for transfer in ready_transfers:
            # Check if already in any batch
            existing = await FkPickingBatchTransfer.filter(transfer=transfer).first()
            if not existing:
                await FkPickingBatchTransfer.create(
                    picking_batch=self,
                    transfer=transfer,
                )
                added += 1

        return added

    async def get_pick_list(self, include_done=False):
        """
        Get optimized pick list for the batch.

        Args:
            include_done: Include completed pick lines

        Returns:
            List of pick line data sorted by pick sequence
        """
        await self.fetch_related("pick_lines")

        pick_list = []
        for line in sorted(self.pick_lines or [], key=lambda x: x.pick_sequence or 0):
            if not include_done and line.state == "Done":
                continue

            await line.fetch_related("product_variant", "lot", "source_location", "transfer")

            pick_list.append(
                {
                    "id": line.id,
                    "sequence": line.pick_sequence,
                    "transfer": line.transfer.name if line.transfer else "",
                    "product": line.product_variant.name if line.product_variant else "",
                    "lot": line.lot.name if line.lot else "",
                    "location": line.source_location.name if line.source_location else "",
                    "location_barcode": line.source_location.barcode if line.source_location else "",
                    "planned_qty": line.planned_qty,
                    "done_qty": line.done_qty,
                    "state": line.state,
                }
            )

        return pick_list


class BatchPickLine(Model):
    """
    Individual pick line within a batch.
    Flattened from transfer lines for efficient picking operations.
    """

    _verbose_name = "Batch Pick Line"
    _order_by = ["pick_sequence ASC"]

    batch = ManyToOne(
        "PickingBatch",
        related_name="pick_lines",
        required=True,
        on_delete="CASCADE",
        description="Batch",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="batch_pick_lines",
        required=True,
        on_delete="CASCADE",
        description="Transfer",
    )
    transfer_line = ManyToOne(
        "TransferLine",
        related_name="batch_pick_lines",
        required=True,
        on_delete="CASCADE",
        description="Transfer Line",
    )

    # Product info (denormalized for speed)
    product_variant = ManyToOne(
        "ProductVariant",
        related_name="batch_pick_lines",
        description="Product",
        on_delete="CASCADE",
    )
    lot = ManyToOne(
        "Lot",
        related_name="batch_pick_lines",
        description="Lot/Serial",
        on_delete="SET NULL",
    )
    source_location = ManyToOne(
        "Location",
        related_name="batch_pick_lines",
        description="Source Location",
        on_delete="SET NULL",
    )

    # Quantities
    planned_qty = Float(
        default=0,
        precision=3,
        description="Reserved",
    )
    done_qty = Float(
        default=0,
        precision=3,
        description="Done",
    )

    # Pick sequence (optimized order)
    pick_sequence = Integer(
        default=0,
        description="Pick Sequence",
    )

    # Location coordinates (for optimization)
    location_posx = Integer(default=0, description="Aisle")
    location_posy = Integer(default=0, description="Rack")
    location_posz = Integer(default=0, description="Level")

    # State
    state = Selection(
        choices=["Pending", "In Progress", "Done", "Cancelled"],
        default="Pending",
        max_length=20,
        description="Status",
    )

    # Pick tracking
    picked_by = ManyToOne(
        "User",
        related_name="picked_lines",
        description="Picked By",
        on_delete="SET NULL",
    )
    picked_at = Datetime(description="Picked At")

    # Shortage handling
    shortage_reason = Selection(
        choices=["None", "Not Found", "Damaged", "Wrong Location", "Other"],
        default="None",
        max_length=20,
        description="Shortage Reason",
    )
    shortage_note = Text(description="Shortage Note")

    async def action_pick(self, quantity, user=None):
        """
        Record a pick for this line.

        Args:
            quantity: Quantity picked
            user: User who picked (optional, uses current user)
        """
        if self.state == "Done":
            raise UserError("This line is already picked.")

        if self.state == "Cancelled":
            raise UserError("Cannot pick a cancelled line.")

        if quantity < 0:
            raise UserError("Pick quantity cannot be negative.")

        if quantity > self.planned_qty:
            raise UserError(f"Pick quantity ({quantity}) exceeds planned quantity ({self.planned_qty}).")

        self.done_qty = quantity
        self.state = "Done"
        self.picked_at = datetime.now()

        if user:
            self.picked_by = user

        await self.save()

    async def action_skip(self, reason="Not Found", note=None):
        """
        Skip this pick line due to shortage.

        Args:
            reason: Shortage reason
            note: Additional notes
        """
        if self.state == "Done":
            raise UserError("Cannot skip an already picked line.")

        self.done_qty = 0
        self.state = "Done"
        self.shortage_reason = reason
        if note:
            self.shortage_note = note
        self.picked_at = datetime.now()

        await self.save()

    async def action_partial_pick(self, quantity, reason="Not Found", note=None, user=None):
        """
        Record a partial pick with shortage.

        Args:
            quantity: Quantity actually picked
            reason: Reason for shortage
            note: Additional notes
            user: User who picked
        """
        if quantity >= self.planned_qty:
            return await self.action_pick(quantity, user)

        self.done_qty = quantity
        self.state = "Done"
        self.shortage_reason = reason
        if note:
            self.shortage_note = note
        self.picked_at = datetime.now()

        if user:
            self.picked_by = user

        await self.save()


class FkPickingBatchTransfer(Model):
    """Junction table for PickingBatch <-> Transfer many-to-many."""

    _verbose_name = "Batch Transfer Link"

    picking_batch = ManyToOne(
        "PickingBatch",
        related_name="batch_transfer_links",
        required=True,
        on_delete="CASCADE",
    )
    transfer = ManyToOne(
        "Transfer",
        related_name="transfer_batch_links",
        required=True,
        on_delete="CASCADE",
    )


class WaveSchedule(Model):
    """
    Wave schedule defines automatic batch creation rules.

    Waves group orders by time window for efficient processing.
    E.g., "All orders by 2pm ship same day" creates a wave at 2pm.
    """

    _verbose_name = "Wave Schedule"
    _order_by = ["sequence ASC"]

    name = Char(
        max_length=255,
        required=True,
        description="Schedule Name",
    )
    active = Boolean(default=True, description="Active")
    sequence = Integer(default=10, description="Sequence")

    # Timing
    cutoff_hour = Integer(
        default=14,
        description="Cutoff Hour (0-23)",
        hint="Orders received before this hour are included",
    )
    cutoff_minute = Integer(
        default=0,
        description="Cutoff Minute (0-59)",
    )
    process_delay_minutes = Integer(
        default=30,
        description="Process Delay (minutes)",
        hint="Minutes after cutoff to create the wave",
    )

    # Days of week (JSON array of weekday numbers, 0=Monday)
    weekdays = JSON(
        default=[0, 1, 2, 3, 4],
        description="Days of Week",
        hint="Days when this schedule runs (0=Mon, 6=Sun)",
    )

    # Scope
    warehouse = ManyToOne(
        "Warehouse",
        related_name="wave_schedules",
        required=True,
        description="Warehouse",
        on_delete="CASCADE",
    )
    transfer_type = ManyToOne(
        "TransferType",
        related_name="wave_schedules",
        description="Transfer Type",
        on_delete="SET NULL",
        hint="Only include transfers of this type",
    )

    # Zone (optional - for zone-based waves)
    zone = ManyToOne(
        "Location",
        related_name="wave_schedules",
        description="Zone",
        on_delete="SET NULL",
        hint="Limit to picks from this zone",
    )

    # Batch settings
    max_transfers_per_batch = Integer(
        default=0,
        description="Max Transfers per Batch",
        hint="0 = unlimited",
    )
    auto_confirm = Boolean(
        default=True,
        description="Auto-Confirm Batch",
        hint="Automatically confirm the created batch",
    )
    auto_assign_picker = Boolean(
        default=False,
        description="Auto-Assign Picker",
    )
    default_picker = ManyToOne(
        "User",
        related_name="wave_schedules",
        description="Default Picker",
        on_delete="SET NULL",
    )

    # Company
    company = ManyToOne(
        "Company",
        related_name="wave_schedules",
        description="Company",
        on_delete="CASCADE",
    )

    # Tracking
    last_run = Datetime(description="Last Run")
    next_run = Datetime(
        description="Next Run",
        calculate="compute_next_run",
        store=True,
    )

    @Model.calculate("cutoff_hour", "cutoff_minute", "process_delay_minutes", "weekdays")
    async def compute_next_run(self):
        """Calculate next scheduled run time."""
        now = datetime.now()
        for record in self:
            weekdays = record.weekdays or [0, 1, 2, 3, 4]

            # Start from today
            check_date = now.date()

            found = False
            for _ in range(8):  # Check up to 8 days ahead
                if check_date.weekday() in weekdays:
                    run_time = datetime.combine(
                        check_date,
                        time(
                            hour=record.cutoff_hour or 14,
                            minute=(record.cutoff_minute or 0) + (record.process_delay_minutes or 0),
                        ),
                    )
                    if run_time > now:
                        record.next_run = run_time
                        found = True
                        break

                check_date = check_date + timedelta(days=1)

            if not found:
                record.next_run = None

    async def action_run_now(self):
        """Manually trigger wave creation."""
        batch = await self._create_wave_batch()
        if batch:
            return await get_action(
                model="PickingBatch",
                record_id=batch.id,
            )
        raise UserError("No transfers found matching wave criteria.")

    async def _create_wave_batch(self):
        """Create a picking batch from this wave schedule."""
        PickingBatch = get_model("PickingBatch")
        Transfer = get_model("Transfer")

        # Find eligible transfers
        filters = {
            "state": "Ready",
            "warehouse": self.warehouse,
        }
        if self.transfer_type:
            filters["transfer_type"] = self.transfer_type

        query = Transfer.filter(**filters).order_by("scheduled_date ASC")

        if self.max_transfers_per_batch:
            transfers = await query.limit(self.max_transfers_per_batch).all()
        else:
            transfers = await query.all()

        if not transfers:
            return None

        # Create batch
        batch = await PickingBatch.create(
            batch_type="Wave",
            wave_schedule=self,
            warehouse=self.warehouse,
            transfer_type=self.transfer_type,
            zone=self.zone,
            scheduled_date=datetime.now(),
            picker=self.default_picker if self.auto_assign_picker else None,
        )

        # Add transfers
        for transfer in transfers:
            await FkPickingBatchTransfer.create(
                picking_batch=batch,
                transfer=transfer,
            )

        # Auto-confirm if configured
        if self.auto_confirm:
            await batch.action_confirm()

        # Update last run
        self.last_run = datetime.now()
        await self.compute_next_run()
        await self.save()

        return batch

    async def run_wave_schedules(cls):
        """
        Cron job to run due wave schedules.

        Called by the scheduler to check and execute wave schedules.

        Returns:
            Number of waves created
        """
        now = datetime.now()

        # Find due schedules
        schedules = await cls.filter(
            active=True,
            next_run__lte=now,
        ).all()

        created = 0
        for schedule in schedules:
            batch = await schedule._create_wave_batch()
            if batch:
                created += 1

        return created
