# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from datetime import datetime, timedelta, time
import re

# A batch still laying claim to its transfers. A Cancelled batch keeps its links as its
# record of what it held, so "already batched" has to mean "held by one of these" — the
# same set the Add-Transfer picker's filter states.
_LIVE_BATCH_STATES = ["Draft", "Waiting", "In Progress", "Done"]

# "HH:MM" on a 24-hour clock — the storage format for WaveSchedule.release_time.
_RELEASE_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


def _fk_id(value):
    """The id behind a relational write value — a record, a RecordList, a bare id or None.

    `update(warehouse=...)` accepts any of those, and comparing the incoming value against
    the stored `*_id` needs them on the same footing. A Model and a RecordList both expose
    `.id` (the latter by delegation), so no type sniffing beyond the scalar case.
    """
    if value is None or isinstance(value, int):
        return value
    return value.id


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
    # A finished batch is the record of a walk that happened (its picks already landed on
    # the transfers); a cancelled one is kept as the record of what it held. Neither is
    # worked any further, so neither is edited.
    _controlled_edits = [{
        "id": "batch_closed",
        "condition": "Q(state__in=['Done', 'Cancelled'])",
        "exclusions": ["state"],
        "message": "This batch is closed. Start a new batch for the transfers still to pick.",
    }]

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
        hint="Manual: created by user.\nWave: auto-generated from schedule.",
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
        filter="Q(groups__identifier='core_internal')",
    )

    # Cluster picking: give each order in the batch its own tote on the cart, so the
    # picker sorts as they walk rather than dropping everything in one container and
    # separating it again at a bench. A tote is an ordinary Package, which is what makes
    # the assignment survive the pick — it lands on the transfer line's destination
    # package and travels with the goods.
    use_totes = Boolean(
        default=False,
        description="Cluster Picking",
        hint="Assign each order in this batch its own tote, so items are sorted into "
        "orders while picking instead of afterwards.",
    )
    current_tote = ManyToOne(
        "Package",
        related_name="picking_batches_current",
        description="Current Tote",
        on_delete="SET NULL",
        hint="The tote the picker is filling right now. Set by scanning a tote.",
    )

    # Zone picking
    zone = ManyToOne(
        "Location",
        related_name="picking_batches_zone",
        description="Zone",
        on_delete="SET NULL",
        hint="Restrict this batch to stock held in this location or anywhere inside it — "
             "pick a whole aisle or area and every bin under it is included. Leave blank to "
             "pick everything these transfers need, wherever it sits.",
        filter="Q(location_type__in=['Storage','Group']) & Q(warehouse__isnull=False)",
    )

    # Warehouse scope. REQUIRED, unlike the two optional narrowings below: a batch is one
    # picker's trip through one building, so a batch with no warehouse describes nothing.
    # It is also load-bearing for multi-company — `company` derives from it, and a blank
    # company means SHARED, which would put an operational document in every company's
    # books. Defaulted so the field is never empty in practice.
    warehouse = ManyToOne(
        "Warehouse",
        related_name="picking_batches",
        description="Warehouse",
        required=True,
        on_delete="CASCADE",
        default=lambda self: self.get_default_warehouse(),
        hint="The building this batch is picked in. Every transfer in it must belong here.",
    )

    # The kind of work this batch is. REQUIRED for the same reason `warehouse` is: batch
    # picking amortises ONE walk across many orders OF THE SAME KIND, because what happens
    # after the pick is what makes a batch coherent — deliveries go to a packing bench,
    # internal moves go to another shelf. Batching the two together leaves the picker
    # holding two totes bound for different downstream activities, which is a mistake
    # rather than a choice, so it is unreachable instead of merely discouraged.
    transfer_type = ManyToOne(
        "TransferType",
        related_name="picking_batches",
        description="Transfer Type",
        required=True,
        on_delete="RESTRICT",
        default=lambda self: self.get_default_transfer_type(),
        hint="The kind of work this batch is — one batch is one walk through the aisles for "
             "one kind of transfer.",
    )

    # Self-hiding Alert for the Transfers / Pick Lines tabs. Both of those tabs are
    # meaningless until the batch says what it is: the Add picker narrows by warehouse and
    # type, so with either blank it offers nothing useful, and the pick list is built from
    # transfers that do not exist yet. Empty string = no alert rendered.
    setup_notice = Text(
        description="Setup Notice",
        calculate="compute_setup_notice",
        store=False,
        hint="Prompt shown as an Alert on the Transfers and Pick Lines tabs while the batch "
        "has no Warehouse or Transfer Type, since neither tab can do anything until it does. "
        "Empty otherwise.",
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

    # Company
    company = ManyToOne(
        "Company",
        related_name="picking_batches",
        description="Company",
        on_delete="CASCADE",
        related_field="warehouse__company",
    )

    async def get_default_warehouse(self):
        """The warehouse a new batch starts in — the company's main one.

        Prefers the batch's own company when one is already known (a batch raised for
        another company defaults to THAT company's warehouse, not the creating user's,
        which would cross companies).
        """
        company = None
        if self.company_id:
            await self.fetch_related("company")
            company = self.company
        if not company:
            company = await get_user_company(self)
        if company:
            return await get_model("Warehouse").main_for_company(company.id)
        return None

    async def get_default_transfer_type(self):
        """The kind of work a new batch starts as — its warehouse's delivery type.

        Delivery is the classic batch-picking case (many customer orders, one walk), so it
        is the useful starting point; a multi-step warehouse that batches its pick stage
        changes it to that type.
        """
        warehouse = None
        if self.warehouse_id:
            await self.fetch_related("warehouse")
            warehouse = self.warehouse
        if not warehouse:
            warehouse = await self.get_default_warehouse()
        if not warehouse:
            return None

        TransferType = get_model("TransferType")
        return await (
            TransferType.filter(warehouse=warehouse, move_type="Delivery")
            .order_by("sequence ASC")
            .first()
        )

    @Model.ui_effect("warehouse", "transfer_type")
    async def on_scope_change(self):
        """Drop the collected transfers when the batch changes what it is.

        Warehouse and Transfer Type decide which transfers may be in the batch, so once
        either moves the existing set is no longer answerable to it — keeping the rows
        would leave a grid that Confirm is guaranteed to reject. Clearing is the honest
        response: the batch is now a different batch.
        """
        self.transfers = []

    async def update(cls, records, **vals):
        """Keep the transfer set answerable to the scope, whatever changed it.

        The `on_scope_change` UI effect covers someone editing the form; this covers every
        other path (the API, an automation, an import), so a re-scoped batch can never keep
        transfers from the scope it left.
        """
        rescoped = []
        if "warehouse" in vals or "transfer_type" in vals:
            for record in records:
                if record.state != "Draft":
                    continue
                moved = (
                    ("warehouse" in vals and _fk_id(vals["warehouse"]) != record.warehouse_id)
                    or ("transfer_type" in vals and _fk_id(vals["transfer_type"]) != record.transfer_type_id)
                )
                if moved:
                    rescoped.append(record)

        result = await super().update(records, **vals)

        if rescoped:
            FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
            await FkPickingBatchTransfer.filter(picking_batch__in=[r.id for r in rescoped]).delete()

        return result

    @Model.calculate("warehouse", "transfer_type")
    async def compute_setup_notice(self):
        """Name what is still missing before either tab can do anything.

        One phrasing per case rather than a joined list: the English text IS the
        translation key, so a sentence assembled from fragments cannot be translated
        into a language that orders or inflects them differently.
        """
        for record in self:
            has_warehouse = bool(record.warehouse_id)
            has_type = bool(record.transfer_type_id)

            if has_warehouse and has_type:
                record.setup_notice = ""
            elif not has_warehouse and not has_type:
                record.setup_notice = t(
                    "Choose a Warehouse and a Transfer Type first — together they decide "
                    "which transfers this batch can collect, so until they are set there "
                    "is nothing to add."
                )
            elif not has_warehouse:
                record.setup_notice = t(
                    "Choose a Warehouse first — a batch is one trip through one building, "
                    "and only transfers from it can be added."
                )
            else:
                record.setup_notice = t(
                    "Choose a Transfer Type first — a batch is one walk through the aisles "
                    "for one kind of work, and only transfers of that kind can be added."
                )

    @Model.calculate("id")
    async def compute_name(self):
        """Generate sequence-based name."""
        for record in self:
            if not record.id:
                record.name = "New"
                continue
            record.name = f"BATCH-{str(record.id).zfill(5)}"

    async def compute_transfer_count(self):
        """Count transfers in batch using database aggregation."""
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        for record in self:
            record.transfer_count = await FkPickingBatchTransfer.filter(picking_batch=record).count()

    async def compute_line_count(self):
        """Count total pick lines using database aggregation."""
        BatchPickLine = get_model("BatchPickLine")
        for record in self:
            record.line_count = await BatchPickLine.filter(batch=record).count()

    async def compute_done_line_count(self):
        """Count completed pick lines using database aggregation."""
        BatchPickLine = get_model("BatchPickLine")
        for record in self:
            record.done_line_count = await BatchPickLine.filter(batch=record, state="Done").count()

    async def compute_progress(self):
        """Calculate batch completion progress based on pick lines.

        Uses database aggregation for efficiency.
        """
        BatchPickLine = get_model("BatchPickLine")

        for record in self:
            total_count = await BatchPickLine.filter(batch=record).count()
            if total_count == 0:
                record.progress = 0
                continue

            done_count = await BatchPickLine.filter(batch=record, state="Done").count()
            record.progress = (done_count / total_count) * 100

    async def action_confirm(self):
        """Confirm the batch and generate pick lines."""
        if self.state != "Draft":
            raise UserError("Only draft batches can be confirmed.")

        await self.fetch_related("transfers")
        if not self.transfers:
            raise UserError("Cannot confirm an empty batch. Add transfers first.")

        # A finished transfer has nothing left to pick — a pick line built from one would
        # re-move stock that already moved. The picker only offers outstanding transfers;
        # this is the same rule enforced where it counts.
        settled = [t.name for t in self.transfers if t.state in ["Done", "Cancelled"]]
        if settled:
            raise UserError(
                t(
                    "Remove {transfers} from this batch — those transfers are already "
                    "finished and have nothing left to pick.",
                    transfers=summarize_list(settled),
                )
            )

        await self._assert_transfers_match_scope()

        # Confirm all draft transfers
        for transfer in self.transfers or []:
            if transfer.state == "Draft":
                await transfer.action_confirm()

        # Generate pick lines from transfer lines
        await self._generate_pick_lines()

        # Warehouse/type/zone are the batch's declared scope, and the zone narrows at the
        # LINE level — so a batch can hold transfers and still explode into nothing. Saying
        # so here is the difference between "your zone excluded this work" and a Waiting
        # batch with a mysteriously empty pick list.
        BatchPickLine = get_model("BatchPickLine")
        if not await BatchPickLine.filter(batch=self).count():
            if self.zone:
                await self.fetch_related("zone")
                raise UserError(
                    t(
                        "Nothing to pick: no reserved line in these transfers sits inside "
                        "{zone}. Clear the Zone, or batch transfers that pick from it.",
                        zone=self.zone.name,
                    )
                )
            raise UserError(
                "Nothing to pick: none of these transfers has stock reserved yet. "
                "Reserve them first, then confirm this batch."
            )

        self.state = "Waiting"
        await self.save()

    async def _assert_transfers_match_scope(self):
        """Hold every transfer in the batch to the scope the batch declares.

        Warehouse and Transfer Type are not decoration and not merely the criteria the
        "Add Ready Transfers" button searches by — they say what this batch IS. A picker
        walks one building, and the batch derives its company from its warehouse, so a
        transfer from somewhere else does not belong in it however it got added.
        """
        await self.fetch_related("transfers", "warehouse", "transfer_type")

        foreign = [t.name for t in self.transfers if t.warehouse_id != self.warehouse_id]
        if foreign:
            raise UserError(
                t(
                    "{transfers} do not belong to {warehouse}. A batch is one trip through "
                    "one warehouse — remove them, or change this batch's Warehouse.",
                    transfers=summarize_list(foreign),
                    warehouse=self.warehouse.name,
                )
            )

        wrong_type = [
            t.name for t in self.transfers if t.transfer_type_id != self.transfer_type_id
        ]
        if wrong_type:
            raise UserError(
                t(
                    "{transfers} are not {transfer_type}. A batch is one walk through the "
                    "aisles for one kind of work — remove them, or change this batch's "
                    "Transfer Type.",
                    transfers=summarize_list(wrong_type),
                    transfer_type=self.transfer_type.name,
                )
            )

    async def _generate_pick_lines(self):
        """Generate flattened pick lines from all transfer lines.

        Idempotent: a transfer line already exploded onto this batch is skipped, so
        adding transfers to a live batch tops it up instead of duplicating the picks
        already on the cart.
        """
        BatchPickLine = get_model("BatchPickLine")

        await self.fetch_related("transfers", "zone")

        already_exploded = {
            row.transfer_line_id for row in await BatchPickLine.filter(batch=self.id).all()
        }

        for transfer in self.transfers or []:
            await transfer.fetch_related("lines", "source_location")

            for line in transfer.lines or []:
                if line.id in already_exploded:
                    continue
                await line.fetch_related("product_variant", "lot", "source_location")

                # A transfer line's planned_qty IS its reserved quantity. Nothing reserved
                # means there is no stock allocated to walk to, so there is nothing to put
                # on a pick list — reserve the transfer first and re-confirm.
                if not line.planned_qty:
                    continue

                # The BIN this line is reserved in, not the transfer's blanket source. A
                # transfer's lines are exploded one per reservation, each carrying the
                # location the stock was actually found in, so they routinely sit in
                # different aisles. Reading the transfer's source instead gave every line
                # of a transfer the same coordinates — which flattened the pick-path
                # optimiser to a no-op, told the picker (and the barcode scanner, via
                # get_pick_list) the wrong bin, and made zone filtering judge the wrong
                # location. Same resolution the reservation/validation paths already use.
                source_loc = line.source_location or transfer.source_location

                # Zone filtering: skip if not in zone
                if self.zone:
                    if not self._is_location_in_zone(source_loc, self.zone):
                        continue

                # Get bin coordinates for pick optimization
                posx, posy, posz, routed_seq = 0, 0, 0, 0
                if source_loc:
                    posx = source_loc.posx
                    posy = source_loc.posy
                    posz = source_loc.posz
                    routed_seq = source_loc.pick_sequence

                await BatchPickLine.create(
                    batch=self,
                    transfer=transfer,
                    transfer_line=line,
                    product_variant=line.product_variant,
                    lot=line.lot,
                    source_location=source_loc,
                    planned_qty=line.planned_qty,
                    # Pre-filled with what the line expects, like a printed pick list: the
                    # picker overwrites it only where reality differed, then confirms. A
                    # blank column would make "0" mean both "nothing found" and
                    # "not looked at yet".
                    done_qty=line.planned_qty,
                    # Store coordinates for sorting
                    location_posx=posx,
                    location_posy=posy,
                    location_posz=posz,
                    location_pick_sequence=routed_seq,
                )

    # =========================================================================
    # CLUSTER PICKING — one tote per order on the cart
    # =========================================================================

    async def action_assign_totes(self):
        """Give every order in this batch its own tote.

        Reuses a tote already assigned to an order, so re-running after adding
        transfers only tops up the cart. The assignment is written through to each
        transfer line's destination package, which is what makes it outlive the batch:
        packing and shipping read the package, not the pick list.
        """
        if not self.use_totes:
            raise UserError(
                t("Turn on Cluster Picking on {batch} before assigning totes.", batch=self.name)
            )

        BatchPickLine = get_model("BatchPickLine")
        Package = get_model("Package")

        lines = await BatchPickLine.filter(batch=self.id).prefetch_related("transfer", "tote").all()
        if not lines:
            raise UserError(t("Confirm {batch} first — it has no pick lines yet.", batch=self.name))

        # One tote per transfer; an order already on the cart keeps the tote it has.
        tote_by_transfer = {
            line.transfer_id: line.tote for line in lines if line.tote_id and line.transfer_id
        }

        assigned = 0
        for line in lines:
            if line.tote_id or not line.transfer_id:
                continue
            tote = tote_by_transfer.get(line.transfer_id)
            if not tote:
                tote = await Package.create(
                    name=f"{self.name}/{len(tote_by_transfer) + 1:02d}",
                    location=line.source_location,
                    company=self.company,
                )
                tote_by_transfer[line.transfer_id] = tote
            await line.assign_tote(tote)
            assigned += 1

        return {
            "type": "notify",
            "message": t_plural(
                "{count} pick sorted into {totes} totes.",
                "{count} picks sorted into {totes} totes.",
                count=assigned,
                totes=len(tote_by_transfer),
            ),
        }

    async def action_scan_tote(self, barcode):
        """Make the scanned tote the one the picker is filling.

        Totes are ordinary packages identified by name, the same key the barcode app
        already resolves packages by — a scanned label that matches nothing creates the
        tote, so a fresh container off the stack can be pressed into service without
        pre-registering it.
        """
        Package = get_model("Package")
        code = (barcode or "").strip()
        if not code:
            raise UserError(t("Scan a tote label."))

        tote = await Package.filter(name=code).first()
        if not tote:
            tote = await Package.create(name=code, company=self.company)

        await self.update(current_tote=tote)
        return {"ok": True, "tote": tote.name, "tote_id": tote.id}

    def _is_location_in_zone(self, location, zone):
        """Is `location` the zone itself, or anywhere inside it?

        A single comparison of materialised id-paths: `parent_path` is "1/4/9/", so a
        prefix test is unambiguous — sibling ids can't collide the way names can, and the
        trailing slash stops "1/4/" matching "1/42/". Replaces a parent-by-parent walk that
        issued one query per level, per pick line, and needed its own cycle guard.
        """
        if not location or not zone:
            return False
        if not location.parent_path or not zone.parent_path:
            # Path not materialised (a record built in memory) — fall back to identity.
            return location.id == zone.id
        return location.parent_path.startswith(zone.parent_path)

    async def action_start(self):
        """Start picking — assigns the picker and optimizes the pick sequence."""
        if self.state != "Waiting":
            raise UserError("Only waiting batches can be started.")

        # Optimize pick sequence based on location coordinates
        await self._optimize_pick_sequence()

        # Whoever starts the batch owns it. This was documented but never implemented, so
        # `picker` stayed empty for every batch except the ones a wave schedule pre-assigned
        # — leaving the batch list (and the scanner's batch cards) showing no owner, and two
        # pickers free to walk the same list with nothing recording who took it. An existing
        # assignment wins: a planner (or a wave schedule) naming the picker is a decision,
        # not a placeholder.
        env = env_ctx.get()
        if not self.picker_id and env is not None and env.user_id is not None:
            self.picker = env.user_id

        self.state = "In Progress"
        self.start_date = utc_now()
        await self.save()

    async def _optimize_pick_sequence(self):
        """
        Order the pick lines so the picker walks the shortest sensible route.

        Bins with an explicit `pick_sequence` are laid out in exactly that order — a
        stated route beats an inferred one. The rest fall back to a serpentine/S-pattern:
        aisles in ascending order, alternating direction so the picker doesn't walk back
        to the head of every aisle.
        """
        await self.fetch_related("pick_lines")

        if not self.pick_lines:
            return

        # Lines whose bin carries an authored pick order lead, in that order.
        routed = sorted(
            [line for line in self.pick_lines if line.location_pick_sequence],
            key=lambda line: line.location_pick_sequence,
        )

        # Everything else is serpentined by coordinate.
        aisles = {}
        for line in self.pick_lines:
            if line.location_pick_sequence:
                continue
            aisles.setdefault(line.location_posx, []).append(line)

        ordered = list(routed)
        for index, aisle in enumerate(sorted(aisles.keys())):
            aisle_lines = aisles[aisle]
            # Alternate direction: even aisles go up, odd go down.
            aisle_lines.sort(
                key=lambda line: (line.location_posy, line.location_posz),
                reverse=index % 2 == 1,
            )
            ordered.extend(aisle_lines)

        # Only write rows whose position actually moved. Re-running the optimiser on an
        # already-sequenced batch (adding transfers to a live batch does exactly that)
        # would otherwise issue one UPDATE per line to rewrite identical values.
        for sequence, line in enumerate(ordered, start=1):
            if line.pick_sequence != sequence:
                await line.update(pick_sequence=sequence)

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
        self.done_date = utc_now()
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

        # Update each transfer line's done_qty. Only PICKED lines carry a quantity into
        # the transfer — a cancelled line's done_qty is not stock that moved.
        TransferLine = get_model("TransferLine")
        for tl_id, pick_lines in by_transfer_line.items():
            total_done = sum(pl.done_qty for pl in pick_lines if pl.state == "Done")
            transfer_line = await TransferLine.filter(id=tl_id).first()
            if transfer_line:
                await transfer_line.update(done_qty=total_done)

        # Validate each transfer (will create backorders for partials)
        await self.fetch_related("transfers")
        for transfer in self.transfers or []:
            if transfer.state not in ["Done", "Cancelled"]:
                # Batch validation is non-interactive: skip the mark-done / backorder wizards
                # and auto-create backorders for partials. NOT caught: a transfer that refuses
                # to validate (a lot to enter, stock no longer there) means its goods did not
                # move, and a batch closed over it would read Done while the stock sat still —
                # which is what swallowing this used to produce. The picker sees the reason
                # and the batch stays open until it is resolved.
                await transfer.with_ctx(skip_validate_wizard=True).action_validate()

    async def action_cancel(self):
        """Cancel the batch, releasing its transfers to be worked another way.

        Nothing is deleted. The transfers stay linked and the pick lines stay, marked
        Cancelled, so the batch remains a full record of what it was asked to collect —
        a cancelled batch you can still open and read is the point of cancelling rather
        than deleting. Release is handled by every "is this transfer available" test asking
        for a LIVE batch, not any batch, so the work is immediately re-batchable while the
        history stays put.

        Refuses to throw away collected goods: a picker who has already walked the aisles
        has stock in a tote that cancelling would neither un-pick nor account for. That
        batch wants completing (short-pick the rest and the transfers back-order what was
        missed), not cancelling.
        """
        if self.state == "Done":
            raise UserError("Cannot cancel a completed batch.")

        await self.fetch_related("pick_lines")

        picked = [
            line for line in self.pick_lines or []
            if line.state == "Done" and (line.done_qty) > 0
        ]
        if picked:
            raise UserError(
                t_plural(
                    "{count} line has already been picked — complete the batch instead, "
                    "reporting a shortage on whatever was not collected.",
                    "{count} lines have already been picked — complete the batch instead, "
                    "reporting a shortage on whatever was not collected.",
                    count=len(picked),
                )
            )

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
            "warehouse": self.warehouse_id,
            "transfer_type": self.transfer_type_id,
        }

        query = Transfer.filter(**filters).order_by("scheduled_date ASC")
        if max_transfers:
            ready_transfers = await query.limit(max_transfers).all()
        else:
            ready_transfers = await query.all()

        # Link transfers to batch
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        added = 0
        for transfer in ready_transfers:
            # Held by a LIVE batch, not by any batch: a cancelled batch keeps its links as
            # its record of what it held, and that must not make the work unfindable.
            existing = await FkPickingBatchTransfer.filter(
                transfer=transfer, picking_batch__state__in=_LIVE_BATCH_STATES
            ).first()
            if not existing:
                await FkPickingBatchTransfer.create(
                    picking_batch=self,
                    transfer=transfer,
                )
                added += 1

        if added and self.state in ["Waiting", "In Progress"]:
            # Explode the new transfers and re-sequence the whole batch. Without this the
            # added work sat at pick_sequence 0 in insertion order — ahead of a route that
            # had already been optimised, sending the picker back down aisles they'd passed.
            await self._generate_pick_lines()
            await self._optimize_pick_sequence()

        return added

    async def action_pick_all(self):
        """Confirm every unresolved line exactly as reserved.

        The all-went-to-plan path: a picker who collected the whole list closes it in one
        click. Correct the exceptions on their own rows first — this deliberately picks in
        full, so it overwrites a short quantity rather than confirming it. Lines already
        Done/Cancelled are left alone.
        """
        if self.state != "In Progress":
            raise UserError("Start picking before recording picks.")

        await self.fetch_related("pick_lines")

        picked = 0
        for pick_line in self.pick_lines or []:
            if pick_line.state in ["Done", "Cancelled"]:
                continue
            await pick_line.action_pick(pick_line.planned_qty, env_ctx.get().user)
            picked += 1

        if not picked:
            raise UserError("Every line in this batch is already resolved.")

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
        for line in sorted(self.pick_lines or [], key=lambda x: x.pick_sequence):
            if not include_done and line.state == "Done":
                continue

            await line.fetch_related("product_variant", "lot", "source_location", "transfer", "tote")

            pick_list.append(
                {
                    "id": line.id,
                    "sequence": line.pick_sequence,
                    "transfer": line.transfer.name if line.transfer else "",
                    "product": line.product_variant.name if line.product_variant else "",
                    "image": await line.product_variant.get_display_image() if line.product_variant else None,
                    "code": (
                        line.product_variant.default_code
                        or (line.product_variant.product.default_code if line.product_variant.product else None)
                    )
                    if line.product_variant
                    else None,
                    "lot": line.lot.name if line.lot else "",
                    "location": line.source_location.name if line.source_location else "",
                    "location_barcode": line.source_location.barcode if line.source_location else "",
                    # The aisle this stop is in, so the client can head the list with it
                    # rather than showing a flat run of bins the picker has to group by eye.
                    "aisle": line.location_posx,
                    "planned_qty": line.planned_qty,
                    "done_qty": line.done_qty,
                    "state": line.state,
                    "tote": line.tote.name if line.tote else "",
                }
            )

        return pick_list


class BatchPickLine(Model):
    """
    Individual pick line within a batch.
    Flattened from transfer lines for efficient picking operations.
    """

    _verbose_name = "Batch Pick Line"
    _name_field = "product_variant"
    _order_by = ["pick_sequence ASC"]
    # A resolved line records what came off the shelf; its quantities are what the batch
    # carries into the transfer. The batch still re-sequences every line when transfers
    # are added mid-walk (`pick_sequence`), cluster picking sorts already-picked lines into
    # totes (`tote`), and a shortage can still be explained after the fact. A batch's own
    # Done/Cancelled needs no rule here: it only gets there once every line is resolved.
    _controlled_edits = [{
        "id": "pick_line_resolved",
        "condition": "Q(state__in=['Done', 'Cancelled'])",
        "exclusions": ["state", "pick_sequence", "tote", "shortage_note"],
        "message": "This line is already resolved. Explain any difference in its Shortage Note.",
    }]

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
        filter="Q(track_inventory=True)",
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
        filter="Q(location_type='Storage')",
    )

    # Quantities
    planned_qty = Float(
        default=0,
        precision=3,
        description="Reserved",
        suffix_field="uom",
    )
    done_qty = Float(
        default=0,
        precision=3,
        description="Done",
        suffix_field="uom",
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
    # The bin's authored place in the walking route, when it has one. Denormalised
    # alongside the coordinates so sequencing never re-reads every location.
    location_pick_sequence = Integer(default=0, description="Pick Path Order")

    # Cluster picking: which tote on the cart this unit goes into. One tote per order
    # means the picker sorts as they walk, instead of a second pass at a sorting station.
    tote = ManyToOne(
        "Package",
        related_name="batch_pick_lines",
        description="Tote",
        on_delete="SET NULL",
    )

    async def assign_tote(self, tote):
        """Put this pick into `tote`, and record it on the underlying transfer line.

        Writing through to `result_package` is the point of the exercise: the batch is a
        working document that ends when the walk ends, whereas the destination package
        travels with the goods into packing and shipping.
        """
        await self.update(tote=tote)
        await self.fetch_related("transfer_line")
        if self.transfer_line:
            await self.transfer_line.update(result_package=tote)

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
        filter="Q(groups__identifier='core_internal')",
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
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="batch_pick_lines",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    async def action_pick_line(self):
        """Resolve this line — the one button a picker presses on the pick list.

        Done arrives pre-filled with the reserved quantity, so the picker changes it only
        where reality differed (down to 0 for "it wasn't there") and confirms. Anything
        short of the reservation needs a Shortage Reason: an unexplained gap between what
        stock says is reserved and what came off the shelf is exactly what a warehouse
        needs to see, not something to absorb silently.
        """
        if self.state == "Done":
            raise UserError("This line is already picked.")

        if self.state == "Cancelled":
            raise UserError("Cannot pick a cancelled line.")

        quantity = self.done_qty

        if quantity < self.planned_qty and self.shortage_reason in [None, "None"]:
            raise UserError(
                t(
                    "You picked {quantity} of the {planned_qty} reserved. Set a Shortage "
                    "Reason on this line to record why the rest was not there.",
                    quantity=quantity,
                    planned_qty=self.planned_qty,
                )
            )

        if quantity < self.planned_qty:
            return await self.action_partial_pick(
                quantity, reason=self.shortage_reason, user=env_ctx.get().user
            )

        return await self.action_pick(quantity, env_ctx.get().user)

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
            raise UserError(
                t(
                    "Pick quantity ({quantity}) exceeds planned quantity ({planned_qty}).",
                    quantity=quantity,
                    planned_qty=self.planned_qty,
                )
            )

        self.done_qty = quantity
        self.state = "Done"
        self.picked_at = utc_now()

        if user:
            self.picked_by = user

        await self.save()

    async def _request_count_after_shortage(self):
        """A picker who could not find the stock where the system said it was has found a
        stock error; ask for that row to be counted. Damaged goods are not one."""
        if self.shortage_reason in ("Not Found", "Wrong Location"):
            await self.fetch_related("source_location", "product_variant")
            await get_model("CountRequest").raise_for(self.source_location, self.product_variant, "Short Pick")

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
        self.picked_at = utc_now()

        await self.save()
        await self._request_count_after_shortage()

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
        self.picked_at = utc_now()

        if user:
            self.picked_by = user

        await self.save()
        await self._request_count_after_shortage()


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
    Wave schedule releases picking work on a repeating timetable.

    A wave is "at 14:00 every weekday, sweep every transfer that is ready to pick in
    this warehouse into one batch". Readiness is what decides inclusion — a transfer
    enters the next wave the moment it becomes Ready — so a schedule needs only two
    things: the time of day it releases, and the days it runs on.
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

    # Timing — one clock. Stored as "HH:MM" on a 24-hour clock so the value reads the
    # same in the form, in a filter and in the log line that reports what ran.
    release_time = Char(
        max_length=5,
        required=True,
        default="14:00",
        description="Release Time",
        hint="Time of day this wave releases its batch, on a 24-hour clock (e.g. 14:00).",
    )

    # Days the wave runs. One field per day rather than a list of weekday numbers: the
    # form shows seven labelled toggles instead of raw JSON, and a filter can ask
    # "which schedules run on Saturday" directly.
    runs_monday = Boolean(default=True, description="Monday")
    runs_tuesday = Boolean(default=True, description="Tuesday")
    runs_wednesday = Boolean(default=True, description="Wednesday")
    runs_thursday = Boolean(default=True, description="Thursday")
    runs_friday = Boolean(default=True, description="Friday")
    runs_saturday = Boolean(default=False, description="Saturday")
    runs_sunday = Boolean(default=False, description="Sunday")

    # Scope
    warehouse = ManyToOne(
        "Warehouse",
        related_name="wave_schedules",
        required=True,
        description="Warehouse",
        on_delete="CASCADE",
        # A shop that never turned on multi-warehouse has exactly one, and being made to pick
        # it is a question the system can answer.
        default=lambda self: self._default_warehouse(),
    )

    async def _default_warehouse(self):
        """The acting company's main warehouse."""
        company = await get_user_company(self)
        if not company:
            return None
        return await get_model("Warehouse").main_for_company(company.id)
    # Required for the same reason a batch's is: the wave releases ONE kind of work into
    # one batch, and a batch is one walk through the aisles for one kind of transfer.
    transfer_type = ManyToOne(
        "TransferType",
        related_name="wave_schedules",
        description="Transfer Type",
        required=True,
        on_delete="RESTRICT",
        default=lambda self: self.get_default_transfer_type(),
        hint="The kind of work this wave releases.",
    )

    # Zone (optional - for zone-based waves)
    zone = ManyToOne(
        "Location",
        related_name="wave_schedules",
        description="Zone",
        on_delete="SET NULL",
        hint="Limit to picks from this zone",
        filter="Q(location_type__in=['Storage','Group']) & Q(warehouse__isnull=False)",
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
        filter="Q(groups__identifier='core_internal')",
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

    async def get_default_transfer_type(self):
        """The kind of work a new wave releases — its warehouse's delivery type."""
        if not self.warehouse_id:
            return None
        await self.fetch_related("warehouse")
        TransferType = get_model("TransferType")
        return await (
            TransferType.filter(warehouse=self.warehouse, move_type="Delivery")
            .order_by("sequence ASC")
            .first()
        )

    # Weekday number (Python's Monday=0) -> the field that switches that day on. Ordered,
    # so iterating it is iterating the week.
    _WEEKDAY_FIELDS = (
        (0, "runs_monday"),
        (1, "runs_tuesday"),
        (2, "runs_wednesday"),
        (3, "runs_thursday"),
        (4, "runs_friday"),
        (5, "runs_saturday"),
        (6, "runs_sunday"),
    )

    def active_weekdays(self):
        """Weekday numbers (Monday=0) this schedule runs on."""
        enabled = {
            "runs_monday": self.runs_monday,
            "runs_tuesday": self.runs_tuesday,
            "runs_wednesday": self.runs_wednesday,
            "runs_thursday": self.runs_thursday,
            "runs_friday": self.runs_friday,
            "runs_saturday": self.runs_saturday,
            "runs_sunday": self.runs_sunday,
        }
        return [number for number, field_name in self._WEEKDAY_FIELDS if enabled[field_name]]

    def release_clock(self):
        """`release_time` as a `time`, falling back to the 14:00 default if unset/malformed."""
        match = _RELEASE_TIME_RE.match(self.release_time or "")
        if not match:
            return time(hour=14, minute=0)
        return time(hour=int(match.group(1)), minute=int(match.group(2)))

    @Model.validate("release_time")
    async def validate_release_time(self):
        if not _RELEASE_TIME_RE.match(self.release_time or ""):
            raise UserError(
                t(
                    "Release Time must be a time of day on a 24-hour clock, as HH:MM "
                    "(e.g. 09:30 or 14:00). Got '{value}'.",
                    value=self.release_time or "",
                )
            )

    @Model.validate(
        "runs_monday",
        "runs_tuesday",
        "runs_wednesday",
        "runs_thursday",
        "runs_friday",
        "runs_saturday",
        "runs_sunday",
    )
    async def validate_runs_on_a_day(self):
        if not self.active_weekdays():
            raise UserError("Pick at least one day for this wave to run on.")

    @Model.calculate(
        "release_time",
        "runs_monday",
        "runs_tuesday",
        "runs_wednesday",
        "runs_thursday",
        "runs_friday",
        "runs_saturday",
        "runs_sunday",
    )
    async def compute_next_run(self):
        """Next release: the earliest future release_time on an enabled weekday."""
        now = utc_now()
        for record in self:
            weekdays = record.active_weekdays()
            if not weekdays:
                record.next_run = None
                continue

            clock = record.release_clock()
            check_date = now.date()

            record.next_run = None
            for _ in range(8):  # today plus a full week ahead
                if check_date.weekday() in weekdays:
                    run_at = datetime.combine(check_date, clock)
                    if run_at > now:
                        record.next_run = run_at
                        break

                check_date = check_date + timedelta(days=1)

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

        # Find eligible transfers. Work already held by a live batch is NOT eligible: two
        # batches picking the same lines would each write their own done quantity over the
        # other's. The picker and Add Ready Transfers have always said so; a wave runs
        # unattended, so it is the path where a silent double-batch would go unnoticed
        # longest. "Live" and not "any" for the same reason as everywhere else — a cancelled
        # batch keeps its links as history and must not hold the work hostage.
        filters = {
            "state": "Ready",
            "warehouse": self.warehouse_id,
            "transfer_type": self.transfer_type_id,
        }

        query = (
            Transfer.filter(**filters)
            .filter(~Q(picking_batches__state__in=_LIVE_BATCH_STATES))
            .order_by("scheduled_date ASC")
        )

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
            scheduled_date=utc_now(),
            picker=self.default_picker if self.auto_assign_picker else None,
        )

        # Add transfers. `get_model`, not the class in this file: the composed per-DB
        # class is the one the engine knows as a through table, and the raw one skips the
        # M2M cache invalidation that keeps `batch.transfers` from reading back empty.
        FkPickingBatchTransfer = get_model("FkPickingBatchTransfer")
        for transfer in transfers:
            await FkPickingBatchTransfer.create(
                picking_batch=batch,
                transfer=transfer,
            )

        # Auto-confirm if configured
        if self.auto_confirm:
            await batch.action_confirm()

        # Update last run
        self.last_run = utc_now()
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
        now = utc_now()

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
