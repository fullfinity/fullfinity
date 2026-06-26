from fullfinity.engine.base import *
from datetime import datetime


class Transfer(Model):
    _verbose_name = "Transfer"
    _collaborate = True
    _track = True
    _order_by = ["scheduled_date DESC", "name DESC"]
    _controlled_edits = {
        "exclusions": ["state"],  # State can still be changed via actions
        "condition": "Q(state__in=['Done', 'Cancelled'])",
    }

    async def _default_get(cls, context=None):
        """Set default transfer_type based on direction from context."""
        from fullfinity.engine.context import env_ctx

        defaults = await super()._default_get(context)
        if context and context.get("direction"):
            direction = context["direction"]
            env = env_ctx.get()
            company_id = env.default_company_id

            # Find transfer type for this direction in user's company's warehouse
            TransferType = get_model("TransferType")
            transfer_type = await TransferType.filter(
                direction=direction, warehouse__company__id__eq=company_id
            ).first()

            if transfer_type:
                defaults["transfer_type"] = transfer_type.id
        return defaults

    @Model.ui_effect("transfer_type")
    async def on_transfer_type_change(self):
        """Auto-populate warehouse and locations from transfer type."""
        if self.transfer_type:
            await self.fetch_related("transfer_type")
            tt = self.transfer_type

            # Set warehouse from transfer type
            if not self.warehouse and tt.warehouse:
                await tt.fetch_related("warehouse")
                self.warehouse = tt.warehouse

            # Set source location
            if not self.source_location and tt.default_source_location:
                await tt.fetch_related("default_source_location")
                self.source_location = tt.default_source_location

            # Set dest location
            if not self.dest_location and tt.default_dest_location:
                await tt.fetch_related("default_dest_location")
                self.dest_location = tt.default_dest_location

    name = Char(
        max_length=100,
        description="Reference",
        readonly=True,
        calculate="compute_name",
        store=True,
    )
    transfer_type = ManyToOne(
        "TransferType",
        related_name="transfers",
        required=True,
        description="Transfer Type",
        on_delete="RESTRICT",
    )
    route = ManyToOne(
        "Route",
        related_name="transfers",
        description="Route",
        on_delete="SET NULL",
        hint="Route used to create chained transfers.",
    )
    route_step = ManyToOne(
        "RouteStep",
        related_name="transfers",
        description="Route Step",
        on_delete="SET NULL",
        hint="Route step that generated this transfer.",
    )
    transfer_group = ManyToOne(
        "TransferGroup",
        related_name="transfers",
        description="Transfer Group",
        on_delete="SET NULL",
        hint="Grouping for demand merging and scheduling.",
    )
    state = Selection(
        choices=["Draft", "Waiting", "Ready", "In Progress", "Done", "Cancelled"],
        default="Draft",
        max_length=20,
        description="Status",
    )
    priority = Integer(
        default=0,
        description="Priority",
        hint="Higher numbers indicate higher priority during reservations.",
    )
    warehouse = ManyToOne(
        "Warehouse",
        related_name="transfers",
        required=True,
        description="Warehouse",
        on_delete="RESTRICT",
    )
    # Company scoping - derived from warehouse
    company = ManyToOne(
        "Company",
        related_name="transfers",
        description="Company",
        related_field="warehouse__company",
        on_delete="CASCADE",
    )
    source_location = ManyToOne(
        "Location",
        related_name="transfers_from",
        description="Source Location",
        on_delete="RESTRICT",
    )
    dest_location = ManyToOne(
        "Location",
        related_name="transfers_to",
        description="Destination Location",
        on_delete="RESTRICT",
    )
    contact = ManyToOne(
        "Contact",
        related_name="transfers",
        description="Contact",
        on_delete="SET NULL",
        hint="Supplier for receipts, Customer for deliveries",
    )
    scheduled_date = Datetime(description="Scheduled Date")
    effective_date = Datetime(
        description="Effective Date",
        hint="Date when the transfer was actually completed",
    )

    # Chain fields for multi-step transfers
    origin_transfer = ManyToOne(
        "Transfer",
        related_name="next_transfers",
        description="Previous Transfer",
        on_delete="SET NULL",
        hint="The transfer that precedes this one in a multi-step flow",
    )
    chain_state = Selection(
        choices=["Pending", "Ready", "Done"],
        max_length=20,
        description="Chain State",
        hint="Pending: waiting for previous transfer. Ready: can be processed.",
    )

    # Return fields
    is_return = Boolean(default=False, description="Is Return")
    return_transfer = ManyToOne(
        "Transfer",
        related_name="return_transfers",
        description="Return Of",
        on_delete="SET NULL",
        hint="The original transfer this return is for",
    )

    # Backorder fields
    backorder_of = ManyToOne(
        "Transfer",
        related_name="backorders",
        description="Back Order Of",
        on_delete="SET NULL",
    )

    # Origin document reference
    origin = Char(max_length=255, description="Source Document")

    note = Text(description="Notes")

    # Procurement trace - records why this transfer was auto-created
    # Keys: source ("route_chain" | "push_trigger" | "pull_trigger" | "supply_procurement"),
    # route_id, route_step_id, trigger_id, source_transfer_id, reason
    procurement_trace = JSON(
        default={},
        description="Procurement Trace",
        hint="Records the route, step, and source that created this transfer.",
    )

    # Plans (demand-level, user-editable in Draft)
    plans = OneToMany(
        related_model="TransferPlan",
        related_name="transfer",
        description="Transfer Plans",
    )

    # Lines (operation-level, created on confirm via explosion)
    lines = OneToMany(
        related_model="TransferLine",
        related_name="transfer",
        description="Transfer Lines",
    )

    # Computed fields
    move_count = Integer(
        default=0,
        calculate="compute_move_count",
        store=False,
        description="Move Count",
    )

    @Model.calculate("transfer_type")
    async def compute_name(self):
        """Generate sequence-based name."""
        if not self.id:
            self.name = "New"
            return
        if self.transfer_type:
            await self.fetch_related("transfer_type")
            self.name = f"{self.transfer_type.code}/{str(self.id).zfill(5)}"
        else:
            self.name = f"TR/{str(self.id).zfill(5)}"

    async def compute_move_count(self):
        """Count related transfer moves."""
        TransferMove = get_model("TransferMove")
        self.move_count = await TransferMove.filter(transfer=self).count()

    async def get_merge_target(
        cls,
        transfer_type,
        warehouse,
        source_location,
        dest_location,
        scheduled_date=None,
        contact=None,
        origin_transfer=None,
        transfer_group=None,
        route_step=None,
    ):
        """Find a draft transfer suitable for merging lines."""
        filters = {
            "transfer_type": transfer_type,
            "warehouse": warehouse,
            "source_location": source_location,
            "dest_location": dest_location,
            "state": "Draft",
        }
        if scheduled_date:
            filters["scheduled_date"] = scheduled_date
        if contact:
            filters["contact"] = contact
        if origin_transfer:
            filters["origin_transfer"] = origin_transfer
        if transfer_group:
            filters["transfer_group"] = transfer_group
        if route_step:
            filters["route_step"] = route_step

        return await cls.filter(**filters).first()

    async def create(cls, records):
        """Create transfer with defaults from transfer type."""
        result = await super().create(records)

        for transfer in result:
            # Set defaults from transfer type
            if transfer.transfer_type:
                await transfer.fetch_related("transfer_type")
                tt = transfer.transfer_type

                updates = {}
                if not transfer.source_location and tt.default_source_location:
                    updates["source_location"] = tt.default_source_location

                if not transfer.dest_location and tt.default_dest_location:
                    updates["dest_location"] = tt.default_dest_location

                if updates:
                    await transfer.update(**updates)

            # Recompute name after ID is assigned
            await transfer.compute_name()
            await transfer.update(name=transfer.name)

        return result

    async def action_confirm(self):
        """Confirm the transfer and attempt to reserve stock.

        On confirm:
        1. Validates we have plans with quantity
        2. Explodes plans into TransferLines (always allows partial for outbound)
        3. Creates chain transfers if multi-step
        4. Sets state based on reservation:
           - Ready: stock is reserved (fully or partially)
           - Waiting: no stock available to reserve
        """
        if self.state != "Draft":
            raise UserError("Only draft transfers can be confirmed.")

        await self.fetch_related("plans")

        has_plans = self.plans and any((plan.quantity or 0) > 0 for plan in self.plans)

        if not has_plans:
            raise UserError("Transfer must have at least one product with quantity greater than 0 before confirming.")

        await self._ensure_locations_unfrozen()

        # Explode plans into lines with reservations (always allow partial)
        await self._explode_plans()

        # Check if we need to create multi-step chain transfers
        await self._create_chain_transfers()

        # Check for Pull-trigger route steps (demand-driven upstream transfers)
        await self._check_route_triggers("Pull")

        # Execute supply procurement for "On Order" products
        await self._execute_supply_procurement()

        # Set state based on reservation status (Ready or Waiting)
        await self._check_availability()

        await self.save()

    async def _create_chain_transfers(self):
        """Create downstream transfers for multi-step warehouse flows."""
        await self.fetch_related("transfer_type", "warehouse", "lines")
        tt = self.transfer_type
        warehouse = self.warehouse

        if not tt or not warehouse:
            return

        route_type_map = {
            "Inbound": "Reception",
            "Outbound": "Delivery",
            "Internal": "Internal",
        }
        route_type = route_type_map.get(tt.direction)

        if route_type:
            created = await self._create_route_chain(route_type)
            if created:
                return

        await warehouse.fetch_related(
            "location_stock", "location_input", "location_output", "location_quality", "location_packing"
        )

        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        # Get internal transfer type
        internal_tt = await TransferType.get_internal_transfer_type(warehouse=warehouse)
        if not internal_tt:
            raise UserError(
                f"No internal transfer type found for warehouse '{warehouse.name}'. "
                f"Create one in Inventory → Configuration → Transfer Types."
            )

        # Determine chain based on direction
        if tt.direction == "Inbound":
            chain = self._get_reception_chain(warehouse)
        elif tt.direction == "Outbound":
            chain = self._get_delivery_chain(warehouse)
        else:
            return  # Internal transfers don't create chains

        if len(chain) <= 1:
            return  # No chain needed for direct transfers

        # Create downstream transfers from plans (demand level)
        previous_transfer = self
        await self.fetch_related("plans")

        for src_loc, dest_loc in zip(chain[:-1], chain[1:]):
            # Create next transfer in chain
            next_transfer = await Transfer.create(
                transfer_type=internal_tt,
                warehouse=warehouse,
                source_location=src_loc,
                dest_location=dest_loc,
                origin_transfer=previous_transfer,
                chain_state="Pending",
                scheduled_date=self.scheduled_date,
                contact=self.contact,
                origin=self.origin,
                procurement_trace={
                    "source": "warehouse_chain",
                    "source_transfer_id": previous_transfer.id,
                    "reason": f"Multi-step {tt.direction.lower()} chain from {warehouse.name}",
                },
            )

            # Copy plans to next transfer (uses full demand, not just reserved qty)
            TransferPlan = get_model("TransferPlan")
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "uom", "lot", "owner")
                await TransferPlan.create(
                    transfer=next_transfer,
                    product_variant=plan.product_variant,
                    quantity=plan.quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                )

            previous_transfer = next_transfer

    async def _create_route_chain(self, route_type):
        """Create chained transfers based on route steps.

        Tracks created transfers and cleans up orphaned transfers
        if an error occurs mid-chain creation.
        """
        Route = get_model("Route")
        TransferGroup = get_model("TransferGroup")

        await self.fetch_related("plans", "warehouse", "contact", "transfer_type")

        if not self.plans:
            return False

        await self.warehouse.fetch_related("company")
        created = False
        created_transfers = []  # Track for cleanup on failure

        try:
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "lot", "uom", "owner")
                if not plan.product_variant:
                    continue

                await plan.product_variant.fetch_related("product")
                product = plan.product_variant.product

                await plan.fetch_related("route")
                route = await Route.resolve_route(
                    route_type=route_type,
                    warehouse=self.warehouse,
                    product=product,
                    contact=self.contact,
                    line_route=plan.route,
                )
                if not route:
                    continue

                steps = await route.get_applicable_steps(
                    product=product,
                    contact=self.contact,
                    quantity=plan.quantity,
                )
                if not steps:
                    continue

                matched_index = await self._find_matching_route_step(steps)
                if matched_index is None:
                    continue

                previous_transfer = self
                for step in steps[matched_index + 1 :]:
                    await step.fetch_related("source_location", "dest_location")
                    if not step.source_location or not step.dest_location:
                        raise UserError(
                            f"Route step '{step.name}' is missing source or destination location. "
                            f"Check route configuration in Inventory → Configuration → Routes."
                        )
                    group = await TransferGroup.get_or_create_group(
                        route=route,
                        route_step=step,
                        warehouse=self.warehouse,
                        source_location=step.source_location,
                        dest_location=step.dest_location,
                        scheduled_date=self.scheduled_date,
                        contact=self.contact,
                        origin_reference=self.name,
                        company=self.warehouse.company,
                    )

                    transfer = await step.create_transfer(
                        origin_transfer=previous_transfer,
                        lines_data=[
                            {
                                "product_variant": plan.product_variant,
                                "planned_qty": plan.quantity,
                                "uom": plan.uom,
                                "lot": plan.lot,
                                "owner": plan.owner,
                            }
                        ],
                        transfer_group=group,
                        scheduled_date=self.scheduled_date,
                        merge=True,
                    )

                    created_transfers.append(transfer)
                    previous_transfer = transfer
                    created = True

        except Exception:
            # Clean up any orphaned chain transfers on failure
            for orphan in created_transfers:
                try:
                    await orphan.delete()
                except Exception:
                    pass  # Best effort cleanup
            raise

        return created

    async def _find_matching_route_step(self, steps):
        """Find the route step that matches the current transfer."""
        await self.fetch_related("transfer_type", "source_location", "dest_location")

        for idx, step in enumerate(steps):
            await step.fetch_related("source_location", "dest_location", "transfer_type")
            if step.transfer_type and self.transfer_type and step.transfer_type.id != self.transfer_type.id:
                continue
            if step.source_location and self.source_location and step.source_location.id != self.source_location.id:
                continue
            if step.dest_location and self.dest_location and step.dest_location.id != self.dest_location.id:
                continue
            return idx

        return None

    def _get_reception_chain(self, warehouse):
        """Get location chain for reception based on warehouse steps."""
        if warehouse.reception_steps == "Direct":
            chain = [warehouse.location_stock]
        elif warehouse.reception_steps == "Two-Step":
            chain = [warehouse.location_input, warehouse.location_stock]
        else:  # Three-Step
            chain = [warehouse.location_input, warehouse.location_quality, warehouse.location_stock]

        if any(loc is None for loc in chain):
            raise UserError(
                f"Warehouse '{warehouse.name}' is configured for {warehouse.reception_steps} reception "
                f"but is missing required locations. Reconfigure the warehouse or create the missing locations."
            )
        return chain

    def _get_delivery_chain(self, warehouse):
        """Get location chain for delivery based on warehouse steps."""
        if warehouse.delivery_steps == "Direct":
            chain = [warehouse.location_stock]
        elif warehouse.delivery_steps == "Two-Step":
            chain = [warehouse.location_stock, warehouse.location_output]
        else:  # Three-Step
            chain = [warehouse.location_stock, warehouse.location_packing, warehouse.location_output]

        if any(loc is None for loc in chain):
            raise UserError(
                f"Warehouse '{warehouse.name}' is configured for {warehouse.delivery_steps} delivery "
                f"but is missing required locations. Reconfigure the warehouse or create the missing locations."
            )
        return chain

    async def _explode_plans(self):
        """
        Explode transfer plans into transfer lines with reservations.

        Called during confirmation. For outbound transfers, this creates
        TransferLines linked to StockReservations. For receipts, creates
        simple lines without reservations.

        Always allows partial reservation - if no stock is available,
        the transfer goes to Waiting state instead of failing.
        """
        await self.fetch_related("transfer_type", "plans")

        # Return transfers skip reservation — source (e.g. customer location) has no stock records
        reservation_policy = "None" if self.is_return else (self.transfer_type.reservation_policy or "Strict")
        shortfalls = []
        all_lines = []

        for plan in self.plans or []:
            if plan.quantity <= 0:
                continue

            if reservation_policy == "None":
                # No reservation - just create simple line(s)
                await plan.fetch_related("product_variant", "uom", "lot", "owner", "source_location", "dest_location")
                await plan.product_variant.fetch_related("product")
                TransferLine = get_model("TransferLine")
                product = plan.product_variant.product

                # Apply putaway rules for receipts: route to correct storage bin
                raw_dest = plan.dest_location or self.dest_location
                if self.transfer_type.move_type == "Receipt":
                    StorageRule = get_model("StorageRule")
                    putaway_dest = await StorageRule.find_storage_location(
                        trigger_location=raw_dest,
                        product=product,
                        product_variant=plan.product_variant,
                        quantity=plan.quantity,
                    )
                    effective_dest = putaway_dest or raw_dest
                else:
                    effective_dest = raw_dest

                # Serial-tracked: one line per unit (each serial = qty 1)
                if product and product.tracking == "Serial":
                    qty = int(plan.quantity)
                    for _ in range(qty):
                        # Propagate lot only when qty=1 (single known serial pre-assigned)
                        line_lot = plan.lot if qty == 1 else None
                        line = await TransferLine.create(
                            transfer=self,
                            transfer_plan=plan,
                            product_variant=plan.product_variant,
                            planned_qty=1,
                            uom=plan.uom,
                            lot=line_lot,
                            owner=plan.owner,
                            source_location=plan.source_location or self.source_location,
                            dest_location=effective_dest,
                        )
                        all_lines.append(line)
                else:
                    line = await TransferLine.create(
                        transfer=self,
                        transfer_plan=plan,
                        product_variant=plan.product_variant,
                        planned_qty=plan.quantity,
                        uom=plan.uom,
                        lot=plan.lot,
                        owner=plan.owner,
                        source_location=plan.source_location or self.source_location,
                        dest_location=effective_dest,
                    )
                    all_lines.append(line)
            elif self._ctx.get("skip_reservation"):
                # skip_reservation context: create lines without reservations → lands in Waiting
                await plan.fetch_related("product_variant", "uom", "lot", "owner", "source_location", "dest_location")
                TransferLine = get_model("TransferLine")
                line = await TransferLine.create(
                    transfer=self,
                    transfer_plan=plan,
                    product_variant=plan.product_variant,
                    planned_qty=plan.quantity,
                    uom=plan.uom,
                    lot=plan.lot,
                    owner=plan.owner,
                    source_location=plan.source_location or self.source_location,
                    dest_location=plan.dest_location or self.dest_location,
                )
                all_lines.append(line)
            else:
                # Explode with reservations - always allow partial
                lines = await plan.explode(allow_partial=True)
                all_lines.extend(lines)

                # Track shortfall for informational purposes
                await plan.compute_shortfall()
                if plan.shortfall > 0:
                    await plan.fetch_related("product_variant")
                    shortfalls.append(
                        {
                            "product": plan.product_variant.name,
                            "requested": plan.quantity,
                            "available": plan.quantity - plan.shortfall,
                            "shortfall": plan.shortfall,
                        }
                    )

        # Store shortfalls info for UI display
        if shortfalls:
            self._shortfalls = shortfalls

    async def _check_availability(self):
        """Check if transfer is ready to be processed.

        Sets state to:
        - Ready: receipts, no-reservation policy, or has reservations
        - Waiting: outbound with no reservations yet

        When "Allow Partial Reservation" setting is disabled, requires
        all demand to be fully reserved before setting Ready state.
        """
        await self.fetch_related("transfer_type", "lines", "plans")

        # Return transfers are always Ready — no source stock needed
        if self.is_return:
            self.state = "Ready"
            return

        # Receipts are always ready (no source stock needed)
        if self.transfer_type.move_type == "Receipt":
            self.state = "Ready"
            return

        # Chain transfers in "Pending" state are waiting
        if self.chain_state == "Pending":
            self.state = "Waiting"
            return

        reservation_policy = self.transfer_type.reservation_policy or "Strict"
        if reservation_policy == "None":
            self.state = "Ready"
            return

        # Check the allow partial reservation setting
        allow_partial_setting = await get_param("inventory_allow_partial_reservation")
        allow_partial = allow_partial_setting if allow_partial_setting is not None else True

        # Check reservation status
        any_reserved = False
        total_demand = 0
        total_reserved = 0

        for plan in self.plans or []:
            if (plan.quantity or 0) <= 0:
                continue
            total_demand += plan.quantity or 0

        for line in self.lines or []:
            if line.planned_qty <= 0:
                continue

            await line.fetch_related("reservation")
            if line.reservation and line.reservation.state in ["Reserved", "Partially Consumed"]:
                reserved_qty = (line.reservation.quantity or 0) - (line.reservation.quantity_consumed or 0)
                if reserved_qty > 0:
                    any_reserved = True
                    total_reserved += reserved_qty

        # If partial not allowed, check if all demand is reserved
        if not allow_partial:
            if total_reserved >= total_demand and total_demand > 0:
                self.state = "Ready"
            else:
                self.state = "Waiting"
        else:
            # Ready if we have any reservations, Waiting otherwise
            if any_reserved:
                self.state = "Ready"
            else:
                self.state = "Waiting"

    async def action_start(self):
        """Start processing the transfer."""
        if self.state not in ["Waiting", "Ready"]:
            raise UserError("Only waiting or ready transfers can be started.")

        self.state = "In Progress"
        await self.save()

    async def action_reserve_stock(self):
        """Attempt to reserve stock for unreserved lines.

        Called manually via button when stock becomes available.
        Creates new reservations for any lines that don't have them.
        """
        if self.state not in ["Waiting", "Ready"]:
            raise UserError("Can only reserve stock for waiting or ready transfers.")

        await self.fetch_related("transfer_type", "plans", "lines")

        # Skip receipts and no-reservation policies
        if self.transfer_type.move_type == "Receipt":
            return
        if self.transfer_type.reservation_policy == "None":
            return

        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Find plans that have shortfall (unreserved quantity)
        reserved_any = False
        searched_locations = []
        for plan in self.plans or []:
            await plan.compute_shortfall()
            if plan.shortfall <= 0:
                continue

            # Try to reserve the shortfall
            await plan.fetch_related(
                "product_variant", "uom", "lot", "owner", "source_location", "dest_location", "transfer"
            )
            await plan.transfer.fetch_related("source_location", "dest_location", "transfer_type")

            source_location = plan.source_location or plan.transfer.source_location
            if not source_location:
                continue

            searched_locations.append(
                (plan.product_variant.name, source_location.complete_name or source_location.name)
            )

            # Try to reserve additional stock
            reservations = await StockReservation.reserve_stock(
                product_variant=plan.product_variant,
                location=source_location,
                quantity=plan.shortfall,
                lot=plan.lot,
                owner=plan.owner,
                origin_model="Transfer",
                origin_id=self.id,
                origin_line_model="TransferPlan",
                origin_line_id=plan.id,
                origin_reference=self.name,
                allow_partial=True,
                priority=self.priority,
            )

            # Create lines for new reservations
            for reservation in reservations:
                await reservation.fetch_related("stock_level", "lot", "location")
                line_lot = reservation.lot or plan.lot
                line_source_location = reservation.location or source_location

                await TransferLine.create(
                    transfer=self,
                    transfer_plan=plan,
                    product_variant=plan.product_variant,
                    planned_qty=reservation.quantity,
                    uom=plan.uom,
                    lot=line_lot,
                    owner=plan.owner,
                    source_location=line_source_location,
                    dest_location=plan.dest_location or plan.transfer.dest_location,
                    reservation=reservation,
                )
                reserved_any = True

        # Update state based on reservations
        await self._check_availability()
        await self.save()

        if not reserved_any:
            if searched_locations:
                details = ", ".join(f"{product} at {loc}" for product, loc in searched_locations)
                raise UserError(
                    f"No available stock to reserve. "
                    f"Searched: {details}. "
                    f"Check that stock exists at the source location and is not already reserved."
                )
            raise UserError("No additional stock available to reserve.")

    async def run_auto_reserve_waiting(cls):
        """Cron: attempt stock reservation for all Waiting and partially-reserved transfers.

        Runs daily. Targets Waiting (zero reservations) and Ready (partial reservations)
        outbound/internal transfers. action_reserve_stock() checks plan shortfall internally
        so fully-reserved Ready transfers are effectively a no-op.
        """
        enabled = await get_param("inventory_auto_reserve_cron")
        if enabled is False:
            return

        Transfer = get_model("Transfer")
        transfers = (
            await Transfer.filter(
                state__in=["Waiting", "Ready"],
                transfer_type__move_type__in=["Outbound", "Internal"],
            )
            .prefetch_related("transfer_type")
            .all()
        )

        for transfer in transfers:
            try:
                await transfer.fetch_related("transfer_type", "plans", "lines")
                if transfer.transfer_type.reservation_policy == "None":
                    continue
                await transfer.action_reserve_stock()
            except Exception:
                # Don't let one transfer block the rest, but surface the failure
                # so a misconfigured/under-stocked reservation isn't hidden.
                logger.exception(
                    "Auto stock reservation failed for transfer %s",
                    transfer.name,
                )

    async def action_unreserve_stock(self):
        """Release all reservations and delete transfer lines.

        Keeps the transfer in a state where it can re-reserve later.
        """
        if self.state not in ["Waiting", "Ready"]:
            raise UserError("Can only unreserve stock for waiting or ready transfers.")

        await self.fetch_related("transfer_type", "lines")

        # Skip receipts
        if self.transfer_type.move_type == "Receipt":
            raise UserError("Receipts do not have reservations.")

        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Release all reservations for this transfer
        await StockReservation.release_for_document("Transfer", self.id)

        # Delete all transfer lines (plans remain)
        lines = await TransferLine.filter(transfer=self).all()
        if lines:
            await TransferLine.delete(lines)

        # Set state to Waiting (no reservations)
        self.state = "Waiting"
        await self.save()

    async def action_validate(self):
        """Validate the transfer and create transfer moves."""
        if self.state not in ["Ready", "In Progress"]:
            raise UserError("Only ready or in-progress transfers can be validated.")

        # Prevent validating chain transfers that are still pending
        if self.chain_state == "Pending":
            await self.fetch_related("origin_transfer")
            origin_name = self.origin_transfer.name if self.origin_transfer else "previous transfer"
            raise UserError(
                f"This transfer is waiting for {origin_name} to be completed. "
                "Chain transfers must be processed in order."
            )

        await self.fetch_related("lines", "transfer_type", "warehouse")

        await self._ensure_locations_unfrozen()

        await self._validate_expired_lots()

        # Resolve lot_name text fields to Lot records (receipts use text entry)
        await self._resolve_lot_names()

        # Check if all lines have done quantities
        has_done = False
        has_remaining = False

        for line in self.lines or []:
            if line.done_qty > 0:
                has_done = True
            if line.done_qty < line.planned_qty:
                has_remaining = True

        if not has_done:
            # Check if we should skip the wizard (called from wizard itself)
            if self._ctx.get("skip_validate_wizard"):
                raise UserError("At least one line must have a done quantity.")
            # Return wizard action to let user choose
            return {
                "type": "wizard",
                "model": "TransferValidateWizard",
                "title": "Mark Transfer Done",
                "ctx": {
                    "default_transfer": self.id,
                    "active_id": self.id,
                },
            }

        # Consume reservations for validated quantities
        await self._consume_reservations()

        # Record moves (creates TransferMove, updates StockLevels, CostLayers, StockLedger)
        await self._record_moves()

        # Handle backorder if partial
        allow_backorders = await get_param("inventory_allow_backorders")
        if allow_backorders is None:
            allow_backorders = True
        if has_remaining and self.transfer_type.create_backorder and allow_backorders:
            await self._create_backorder()

        # Update chain transfers
        await self._update_chain_transfers()

        # Check for Push-trigger route steps (automatic downstream transfers)
        await self._check_route_triggers("Push")

        self.state = "Done"
        self.effective_date = datetime.now()
        await self.save()

    async def _validate_expired_lots(self):
        """Block moves involving expired lots.

        Receipts: block receiving already-expired lots (prevents putting expired
        stock into inventory). Outbound/internal: block consuming expired lots.
        """
        today = datetime.now().date()
        is_receipt = self.transfer_type.move_type == "Receipt"

        for line in self.lines or []:
            if not line.lot:
                continue
            await line.fetch_related("lot")
            if not line.lot or not line.lot.expiration_date:
                continue
            if line.lot.expiration_date < today:
                if is_receipt:
                    raise UserError(
                        f"Lot '{line.lot.name}' is already expired "
                        f"(expiry: {line.lot.expiration_date}). "
                        "Cannot receive expired stock."
                    )
                else:
                    raise UserError(f"Lot '{line.lot.name}' is expired and cannot be moved.")

    async def action_generate_lot_names(self):
        """Open the lot/serial name generation wizard."""
        if self.state not in ["Ready", "In Progress"]:
            raise UserError("Can only generate lot/serial names for ready or in-progress transfers.")

        return {
            "type": "wizard",
            "model": "LotGenerateWizard",
            "context": {"default_transfer": self.id, "active_id": self.id},
        }

    async def _resolve_lot_names(self):
        """Resolve lot_name text fields to actual Lot records via get_or_create.

        Called during validation. For each line with lot_name but no lot:
        - Finds or creates a Lot record matching (name, product)
        - Sets line.lot to the resolved Lot record
        """
        Lot = get_model("Lot")

        for line in self.lines or []:
            if not line.lot_name or line.lot:
                continue
            if (line.done_qty or 0) <= 0:
                continue

            await line.fetch_related("product_variant")
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product

            if not product or product.tracking == "None":
                continue

            lot, created = await Lot.get_or_create(
                name=line.lot_name,
                product=product,
                defaults={
                    "lot_type": product.tracking,
                },
            )
            await line.update(lot=lot)

    async def _consume_reservations(self):
        """
        Consume reservations for validated quantities.

        Called during validation to mark reserved stock as consumed.
        Each TransferLine has a 1:1 link to its StockReservation.

        Quantities are converted from line's UoM to product's base UoM
        since reservations track quantities in base UoM.
        """
        await self.fetch_related("transfer_type")

        # Only consume for outbound (Delivery) and internal transfers
        if self.transfer_type.move_type == "Receipt":
            return
        if self.transfer_type.reservation_policy == "None":
            return

        for line in self.lines or []:
            if line.done_qty <= 0:
                continue

            await line.fetch_related("reservation")
            if not line.reservation:
                continue

            if line.reservation.state not in ["Reserved", "Partially Consumed"]:
                continue

            # Convert quantity from line's UoM to product's base UoM
            qty_in_base_uom = await line.get_qty_in_product_uom(line.done_qty)

            to_consume = min(
                qty_in_base_uom, (line.reservation.quantity or 0) - (line.reservation.quantity_consumed or 0)
            )
            if to_consume > 0:
                await line.reservation.consume(to_consume)

    async def _record_moves(self):
        """Record moves for validated lines using TransferMove.record().

        This is the single entry point for creating transfer moves and updating
        stock levels. For each line with done_qty > 0:
        1. Converts quantity from line's UoM to product's base UoM
        2. Applies storage rules for putaway (receipts only)
        3. Calls TransferMove.record() which creates the move, updates stock levels,
           and creates CostLayer/StockLedger entries
        """
        TransferMove = get_model("TransferMove")
        StorageRule = get_model("StorageRule")
        await self.fetch_related("lines", "transfer_type", "source_location", "dest_location")

        for line in self.lines or []:
            if line.done_qty <= 0:
                continue

            await line.fetch_related(
                "product_variant",
                "lot",
                "source_location",
                "dest_location",
                "uom",
                "owner",
                "source_package",
                "result_package",
            )
            await line.product_variant.fetch_related("product")
            product = line.product_variant.product

            source_location = line.source_location or self.source_location
            dest_location = line.dest_location or self.dest_location

            # For receipts, check storage rules for putaway
            if self.transfer_type.move_type == "Receipt" and dest_location:
                storage_loc = await StorageRule.find_storage_location(
                    trigger_location=dest_location,
                    product=product,
                )
                if storage_loc:
                    dest_location = storage_loc

            # Convert quantity from line's UoM to product's base UoM
            qty_in_base_uom = await line.get_qty_in_product_uom(line.done_qty)

            # Return transfers use Internal move type so that location constraints
            # are satisfied regardless of direction (Customer→Stock or Stock→Supplier).
            base_move_type = self.transfer_type.move_type
            effective_move_type = "Internal" if self.is_return else base_move_type

            # Record the move (creates TransferMove, updates StockLevels, CostLayer, StockLedger)
            await TransferMove.record(
                product_variant=line.product_variant,
                quantity=qty_in_base_uom,
                source_location=source_location,
                dest_location=dest_location,
                move_type=effective_move_type,
                lot=line.lot,
                owner=line.owner,
                origin=self.name,
                transfer=self,
                uom=line.uom,
                source_package=line.source_package,
                result_package=line.result_package,
            )

    async def _create_backorder(self):
        """Create backorder for remaining quantities.

        Creates a new transfer with TransferPlans for the remaining quantities.
        The backorder is auto-confirmed, which explodes plans into lines
        and creates new reservations.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockReservation = get_model("StockReservation")

        # Release remaining reservations from this transfer
        # (consumed quantities were already removed in _consume_reservations)
        reservations = await StockReservation.filter(
            origin_model="Transfer",
            origin_id=self.id,
            state__in=["Reserved", "Partially Consumed"],
        ).all()

        for reservation in reservations:
            await reservation.release()

        # Create backorder with cleanup on failure
        backorder = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.source_location,
            dest_location=self.dest_location,
            contact=self.contact,
            scheduled_date=self.scheduled_date,
            origin=self.origin,
            backorder_of=self,
        )

        try:
            has_plans = False

            # Calculate remaining quantities from plans (demand level)
            # Plans track the full demand; done_qty is computed from lines
            await self.fetch_related("plans")
            for plan in self.plans or []:
                await plan.fetch_related("product_variant", "source_location", "dest_location", "lot", "owner", "uom")
                await plan.compute_done_qty()
                remaining = (plan.quantity or 0) - (plan.done_qty or 0)
                if remaining > 0:
                    await TransferPlan.create(
                        transfer=backorder,
                        product_variant=plan.product_variant,
                        quantity=remaining,
                        uom=plan.uom,
                        source_location=plan.source_location,
                        dest_location=plan.dest_location,
                        lot=plan.lot,
                        owner=plan.owner,
                    )
                    has_plans = True

            # Auto-confirm the backorder so it explodes plans and reserves stock
            if has_plans:
                await backorder.action_confirm()
            else:
                # No remaining quantities - delete the empty backorder
                await backorder.delete()
        except Exception:
            # Cleanup orphaned backorder on failure
            try:
                await backorder.delete()
            except Exception:
                pass  # Best effort cleanup
            raise

    async def _check_route_triggers(self, event):
        """Fire RouteSteps marked as `trigger=event` whose locations match
        this transfer. Replaces the former separate PushTrigger / PullTrigger
        models — push and pull rules are now configured directly on the
        owning Route as steps with `trigger="Push"` or `trigger="Pull"`.
        """
        RouteStep = get_model("RouteStep")
        await RouteStep.check_triggers(self, event)

    async def _execute_supply_procurement(self):
        """For 'On Order' products, resolve supply routes and dispatch procurement.

        Called during action_confirm() after pull triggers. Only fires for
        outbound/internal transfers (deliveries, MO component picks), never receipts.

        Uses transfer plans (not lines) to determine demand, because lines may
        not exist when there's no stock to reserve.
        """
        await self.fetch_related("transfer_type")
        if not self.transfer_type or self.transfer_type.direction == "Inbound":
            return

        await self.fetch_related("plans", "warehouse")
        if not self.plans:
            return

        # Group plans by (product, line route override). Plans with a route
        # override become their own group so they can be procured via the
        # explicit route, independent of other plans for the same product.
        product_plans = {}
        for plan in self.plans:
            if (plan.quantity or 0) <= 0:
                continue
            await plan.fetch_related("product_variant", "route")
            if not plan.product_variant:
                continue
            await plan.product_variant.fetch_related("product")
            product = plan.product_variant.product
            if not product or product.procurement_trigger != "On Order":
                continue
            override_id = plan.route.id if plan.route else None
            key = (product.id, override_id)
            product_plans.setdefault(
                key,
                {"product": product, "line_route": plan.route, "plans": []},
            )["plans"].append(plan)

        for key, data in product_plans.items():
            product = data["product"]
            plans = data["plans"]
            line_route = data["line_route"]

            # Per-line override wins; otherwise use the product's Supply routes
            if line_route and line_route.active and line_route.route_type == "Supply":
                supply_routes = [line_route]
            else:
                await product.fetch_related("routes")
                supply_routes = [r for r in (product.routes or []) if r.route_type == "Supply" and r.active]
            if not supply_routes:
                raise UserError(
                    f"Product '{product.name}' is set to 'On Order' but has no supply method assigned. "
                    f"Go to the product's Inventory tab and select a supply method (Buy, Manufacture, etc.)."
                )

            # A given demand is supplied ONE way — by the highest-priority supply route,
            # not all of them. Dispatching every route would, for a product carrying both
            # Buy and Manufacture (e.g. the auto-added default Buy + an explicit Manufacture),
            # create an MO *and* a PO for the same need (and the PO leg fails with "no
            # vendor"). Pick the single best route: lowest sequence wins, id breaks ties for
            # determinism. Mirrors Route.resolve_route's Supply semantics and the product
            # form's "Buy; else Manufacture" priority readout.
            chosen = sorted(supply_routes, key=lambda r: (r.sequence or 0, r.id))[0]
            steps = await chosen.get_applicable_steps(product=product)
            for step in steps:
                await self._dispatch_supply_action(step, product, plans)

    async def _dispatch_supply_action(self, step, product, plans):
        """Dispatch a Supply route step to its handler.

        Extension point: modules add new action types by overriding this
        method via `__inherit__`, handling their own actions, and calling
        `super()._dispatch_supply_action(...)` for everything else.

        purchase_inventory handles "Buy". mrp handles "Manufacture". A new
        module adding "Subcontract" would inherit Transfer and override
        this method. No registries, no string lookups.
        """
        if step.action in ("Pull", "Push"):
            # Pull/Push are creation triggers handled elsewhere in the chain
            # (route chain creation, push/pull triggers); they don't dispatch
            # procurement here.
            return
        raise UserError(
            f"Product '{product.name}' requires action '{step.action}' but no module is installed that handles it."
        )

    async def _update_chain_transfers(self, _visited=None):
        """Update next transfers in the chain after validation.

        Recursively propagates done quantities through the entire chain,
        not just the immediate next transfer. This ensures multi-step
        transfers (T1 -> T2 -> T3) correctly propagate quantities.

        Uses SELECT FOR UPDATE to prevent race conditions when concurrent
        validations attempt to update the same downstream transfers.

        Args:
            _visited: Internal set for cycle detection. Do not pass externally.
        """
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        # Initialize visited set for cycle detection
        if _visited is None:
            _visited = set()

        # Check for circular references
        if self.id in _visited:
            raise UserError(
                f"Circular transfer chain detected at transfer {self.name}. This indicates a data integrity issue."
            )
        _visited.add(self.id)

        await self.fetch_related("next_transfers", "plans")

        for next_transfer in self.next_transfers or []:
            transfer_record = await Transfer.filter(id=next_transfer.id).first()

            if not transfer_record:
                continue

            # Update chain state
            await transfer_record.update(chain_state="Ready")

            # Build done quantity map from plans (demand level, accumulates by variant)
            done_qty_map = {}
            for plan in self.plans or []:
                await plan.fetch_related("product_variant")
                await plan.compute_done_qty()
                if plan.product_variant:
                    vid = plan.product_variant.id
                    done_qty_map[vid] = done_qty_map.get(vid, 0) + (plan.done_qty or 0)

            # Update next transfer's plans to match actual done quantities
            TransferPlan = get_model("TransferPlan")
            next_plans = await TransferPlan.filter(transfer=transfer_record).all()

            for next_plan in next_plans:
                await next_plan.fetch_related("product_variant")
                if next_plan.product_variant and next_plan.product_variant.id in done_qty_map:
                    await next_plan.update(quantity=done_qty_map[next_plan.product_variant.id])

            # Re-explode plans for the chain transfer (release old lines, create new ones)
            StockReservation = get_model("StockReservation")
            await transfer_record.fetch_related("lines")
            if transfer_record.lines:
                await StockReservation.release_for_document("Transfer", transfer_record.id)
                lines = await TransferLine.filter(transfer=transfer_record).all()
                if lines:
                    await TransferLine.delete(lines)

            await transfer_record._explode_plans()
            await transfer_record._check_availability()
            await transfer_record.save()

            # Recursively update further downstream transfers
            # Pass visited set to detect cycles
            await transfer_record._update_chain_transfers(_visited=_visited)

    async def action_cancel(self):
        """Cancel the transfer.

        Transfers in 'In Progress' state cannot be cancelled because they may have
        partially processed stock moves that cannot be cleanly rolled back.
        """
        if self.state == "Done":
            raise UserError("Cannot cancel a completed transfer.")
        if self.state == "In Progress":
            raise UserError(
                "Cannot cancel a transfer that is in progress. "
                "Complete the transfer first, then create a return if needed."
            )

        # Release any reservations
        StockReservation = get_model("StockReservation")
        await StockReservation.release_for_document("Transfer", self.id)

        # Cancel downstream chain transfers, respecting propagate_cancel on the
        # route step that generated each next transfer. Transfers created without
        # a linked route step (legacy / direct chains) keep prior cascade behavior.
        await self.fetch_related("next_transfers")
        for next_transfer in self.next_transfers or []:
            if next_transfer.state == "Done":
                continue
            await next_transfer.fetch_related("route_step")
            should_cascade = True
            if next_transfer.route_step:
                should_cascade = bool(next_transfer.route_step.propagate_cancel)
            if should_cascade:
                await next_transfer.action_cancel()

        self.state = "Cancelled"
        await self.save()

    async def _ensure_locations_unfrozen(self):
        """Block transfers when source/destination locations are frozen by counts."""
        InventoryCount = get_model("InventoryCount")

        await self.fetch_related("source_location", "dest_location")
        locations = []
        if self.source_location:
            locations.append(self.source_location)
        if self.dest_location:
            locations.append(self.dest_location)

        await self.fetch_related("lines")
        for line in self.lines or []:
            await line.fetch_related("source_location", "dest_location")
            if line.source_location:
                locations.append(line.source_location)
            if line.dest_location:
                locations.append(line.dest_location)

        for location in locations:
            if await InventoryCount.is_location_frozen(location):
                await location.fetch_related("parent")
                raise UserError(f"Location '{location.complete_name or location.name}' is frozen by an active count.")

    async def action_draft(self):
        """Reset to draft."""
        if self.state not in ["Cancelled"]:
            raise UserError("Only cancelled transfers can be reset to draft.")

        self.state = "Draft"
        await self.save()

    async def action_create_return(self):
        """Create a return transfer."""
        if self.state != "Done":
            raise UserError("Can only create returns for done transfers.")

        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        await self.fetch_related("transfer_type", "lines")

        # Create return transfer with swapped locations
        return_transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.dest_location,  # Swap
            dest_location=self.source_location,  # Swap
            contact=self.contact,
            is_return=True,
            return_transfer=self,
            origin=self.name,
        )

        # Create plans for return quantities
        for line in self.lines or []:
            if (line.done_qty or 0) <= 0:
                continue
            await line.fetch_related("product_variant", "uom", "lot", "owner")
            await TransferPlan.create(
                transfer=return_transfer,
                product_variant=line.product_variant,
                quantity=line.done_qty,  # Return what was done
                uom=line.uom,
                lot=line.lot,
                owner=line.owner,
            )

        return return_transfer
