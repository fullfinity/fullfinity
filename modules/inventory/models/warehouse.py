# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class Warehouse(Model):
    _verbose_name = "Warehouse"
    _track = True
    _order_by = ["sequence ASC", "name ASC"]
    _unique_together = [("code", "company")]

    name = Char(max_length=255, description="Warehouse Name", required=True)
    code = Char(
        max_length=10, description="Short Code", required=True, default=lambda self: self._generate_code_from_name()
    )
    sequence = Integer(default=10, description="Sequence")
    # Soft-delete: archive a decommissioned warehouse instead of deleting it.
    active = Boolean(default=True, description="Active")

    def _generate_code_from_name(self):
        """Generate short code from name using first letter of each word.

        Examples:
            My Company Warehouse -> MCW
            My -> M
            My Warehouse -> MW
        """
        if not self.name:
            return ""
        words = self.name.split()
        return "".join(word[0].upper() for word in words if word)[:10]

    company = ManyToOne(
        "Company",
        related_name="warehouses",
        description="Company",
        on_delete="CASCADE",
        required=True,
        default=lambda self: get_user_company(self),
    )
    contact = ManyToOne(
        "Contact",
        related_name="warehouses",
        description="Address",
        on_delete="SET NULL",
    )

    # Reception and Delivery Steps
    reception_steps = Selection(
        choices=["Direct", "Two-Step", "Three-Step"],
        default="Direct",
        max_length=20,
        description="Reception Steps",
        hint=(
            "Direct: Receive to stock.\n"
            "Two-Step: Receive to input, then move to stock.\n"
            "Three-Step: Receive to input, QC, then stock."
        ),
    )
    delivery_steps = Selection(
        choices=["Direct", "Two-Step", "Three-Step"],
        default="Direct",
        max_length=20,
        description="Delivery Steps",
        hint="Direct: Ship from stock.\nTwo-Step: Pick to output, then ship.\nThree-Step: Pick, pack, then ship.",
    )

    # Default Locations (auto-created and linked)
    location_root = ManyToOne(
        "Location",
        related_name="warehouses_as_root",
        description="Root Location",
        on_delete="SET NULL",
        hint="Parent location for all warehouse locations",
    )
    location_stock = ManyToOne(
        "Location",
        related_name="warehouses_as_stock",
        description="Stock Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
    )
    location_input = ManyToOne(
        "Location",
        related_name="warehouses_as_input",
        description="Input Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
    )
    location_output = ManyToOne(
        "Location",
        related_name="warehouses_as_output",
        description="Output Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
    )
    location_quality = ManyToOne(
        "Location",
        related_name="warehouses_as_quality",
        description="Quality Control Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
    )
    # Which of our other warehouses can supply this one. Warehouse configuration that
    # GENERATES routes, exactly like reception_steps and delivery_steps do — ticking a
    # warehouse here creates a system Supply route whose Transfer step draws from that
    # warehouse's stock, which a product or a sale line can then select.
    resupply_from = ManyToMany(
        "Warehouse",
        through="FkWarehouseResupply",
        through_fields=("warehouse", "source_warehouse"),
        related_name="resupplies_to",
        description="Resupply From",
        hint="Other warehouses that can supply this one. Each gets a route moving stock from its "
        "stock location to this warehouse's, which products and order lines can then use.",
    )

    location_packing = ManyToOne(
        "Location",
        related_name="warehouses_as_packing",
        description="Packing Location",
        on_delete="SET NULL",
        filter="Q(location_type='Storage')",
    )

    # Route overrides (advanced users can set custom routes)
    reception_route = ManyToOne(
        "Route",
        related_name="reception_warehouses",
        description="Reception Route",
        on_delete="SET NULL",
        filter="Q(route_type='Reception')",
        hint="The route goods are received along. Starts as the route built from Incoming "
        "Shipments, which changing those steps keeps up to date; choose another route to use your own.",
    )
    delivery_route = ManyToOne(
        "Route",
        related_name="delivery_warehouses",
        description="Delivery Route",
        on_delete="SET NULL",
        filter="Q(route_type='Delivery')",
        hint="The route goods are shipped along. Starts as the route built from Outgoing "
        "Shipments, which changing those steps keeps up to date; choose another route to use your own.",
    )
    internal_route = ManyToOne(
        "Route",
        related_name="internal_warehouses",
        description="Internal Route",
        on_delete="SET NULL",
        filter="Q(route_type='Internal')",
        hint="The route internal transfers follow. Starts as the warehouse's own internal "
        "route; choose another route to use your own.",
    )

    async def main_for_company(cls, company_id):
        """The company's main warehouse — the one answer to "which warehouse, by default?".

        Lowest `sequence` first, and on a tie the OLDEST (the warehouse the company was set
        up with). `sequence` alone left a tie to the database, and the model's own
        name-ordered tiebreak is no better: a second warehouse called "East" sorts ahead of
        the original "Main", which is how a new internal transfer opened in the wrong one.
        Read under `as_company` so a company outside the user's current selection still
        resolves its own warehouse — and elevated: which warehouse is the company's main one
        is configuration, asked by people who need not hold Inventory (a repair, a field
        visit, a rental, a maintenance request all default one, and a New form opened by such
        a user was refused reading it).
        """
        if not company_id:
            return None
        with as_company(company_id), elevate():
            return await cls.filter(company=company_id).order_by("sequence ASC", "id ASC").first()

    async def default_for(cls, company_id, setting=None):
        """The warehouse an app's new record defaults to: the app's configured warehouse
        (`setting`, a Configuration key) when one is set and still exists, else the
        company's main warehouse. One answer for every app that defaults a warehouse — the
        copies each app kept broke ties differently and read as the user."""
        if not company_id:
            return None
        if setting:
            configured = await get_model("Configuration").get_config(setting, company_id)
            if configured:
                with as_company(company_id), elevate():
                    found = await cls.filter(id=configured).first()
                if found:
                    return found
        return await cls.main_for_company(company_id)

    async def create(cls, records):
        """Create warehouse and auto-generate default locations and transfer types."""
        result = await super().create(records)

        instances = [result] if not isinstance(result, list) else result
        for warehouse in instances:
            await warehouse._create_default_locations()
            await warehouse._create_default_transfer_types()
            await warehouse._create_default_routes()

        return result

    async def _create_default_locations(self):
        """Create default locations for this warehouse based on steps configuration."""
        Location = get_model("Location")

        # Resolve the location relations first. On the create path they are already real
        # records, but this also runs from update() when the step presets change — there
        # `self.location_root` is still an unfetched relation, and handing that to
        # `Location.create(parent=...)` hands the new location a parent it cannot read.
        await self.fetch_related(
            "location_root", "location_stock", "location_input", "location_quality",
            "location_output", "location_packing",
        )

        # Create root location for warehouse (named after warehouse code)
        if not self.location_root:
            root_loc = await Location.create(
                name=self.code,
                warehouse=self,
                location_type="Group",
            )
            self.location_root = root_loc

        # Always create Stock location under root
        if not self.location_stock:
            stock_loc = await Location.create(
                name="Stock",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            self.location_stock = stock_loc

        # Create Input location if multi-step reception
        if self.reception_steps in ["Two-Step", "Three-Step"] and not self.location_input:
            input_loc = await Location.create(
                name="Input",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            self.location_input = input_loc

        # Create QC location if 3-step reception
        if self.reception_steps == "Three-Step" and not self.location_quality:
            qc_loc = await Location.create(
                name="Quality Control",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            self.location_quality = qc_loc

        # Create Output location if multi-step delivery
        if self.delivery_steps in ["Two-Step", "Three-Step"] and not self.location_output:
            output_loc = await Location.create(
                name="Output",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            self.location_output = output_loc

        # Create Packing location if 3-step delivery
        if self.delivery_steps == "Three-Step" and not self.location_packing:
            pack_loc = await Location.create(
                name="Packing Zone",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )
            self.location_packing = pack_loc

        await self.save()

    async def update(cls, records, **vals):
        """Update warehouse and create additional locations if steps change."""
        # Track which records had steps changes
        steps_changed_records = []
        if "reception_steps" in vals or "delivery_steps" in vals:
            for record in records:
                old_reception = record.reception_steps
                old_delivery = record.delivery_steps
                if (vals.get("reception_steps") and vals.get("reception_steps") != old_reception) or (
                    vals.get("delivery_steps") and vals.get("delivery_steps") != old_delivery
                ):
                    steps_changed_records.append(record)

        result = await super().update(records, **vals)

        # Create new locations for records with steps changes
        for record in steps_changed_records:
            await record._create_default_locations()
            await record._create_default_routes()

        # Resupply routes are generated from `resupply_from`, so a change to that list
        # adds the routes for newly named warehouses and removes the ones dropped.
        if "resupply_from" in vals:
            Route = get_model("Route")
            RouteStep = get_model("RouteStep")
            TransferType = get_model("TransferType")
            rebuilt = {record.id for record in steps_changed_records}
            for record in records:
                if record.id in rebuilt:
                    continue  # _create_default_routes already rebuilt them
                internal_type = await TransferType.filter(
                    code=f"{record.code}-INT", warehouse__id__eq=record.id
                ).first()
                await record._create_resupply_routes(Route, RouteStep, internal_type)

        return result

    def get_reception_locations(self):
        """Get the sequence of locations for reception based on steps configuration.

        Returns only non-None locations in the sequence.
        """
        if self.reception_steps == "Direct":
            locations = [self.location_stock]
        elif self.reception_steps == "Two-Step":
            locations = [self.location_input, self.location_stock]
        else:  # Three-Step
            locations = [self.location_input, self.location_quality, self.location_stock]
        return [loc for loc in locations if loc is not None]

    def get_delivery_locations(self):
        """Get the sequence of locations for delivery based on steps configuration.

        Returns only non-None locations in the sequence.
        """
        if self.delivery_steps == "Direct":
            locations = [self.location_stock]
        elif self.delivery_steps == "Two-Step":
            locations = [self.location_stock, self.location_output]
        else:  # Three-Step
            locations = [self.location_stock, self.location_packing, self.location_output]
        return [loc for loc in locations if loc is not None]

    async def _create_default_transfer_types(self):
        """Create default transfer types for this warehouse."""
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        # Ensure location relations are fetched (may be lazy proxies after create)
        await self.fetch_related(
            "location_stock", "location_input", "location_output", "location_quality", "location_packing"
        )

        # Get external locations
        supplier_loc = await Location.filter(location_type="Supplier").first()
        customer_loc = await Location.filter(location_type="Customer").first()

        if not supplier_loc or not customer_loc:
            raise UserError(
                "Cannot create default transfer types: Supplier and Customer locations are missing. "
                "Ensure inventory seed data is loaded or create locations with type 'Supplier' and 'Customer'."
            )

        # Create Receipts transfer type if it doesn't exist
        receipts_code = f"{self.code}-IN"
        existing_receipts = await TransferType.filter(code=receipts_code, warehouse__id__eq=self.id).first()
        if not existing_receipts:
            await TransferType.create(
                name=f"{self.code}: Receipts",
                code=receipts_code,
                sequence=10,
                direction="Inbound",
                move_type="Receipt",
                warehouse=self,
                default_source_location=supplier_loc,
                default_dest_location=self.location_stock,
                backorder_policy="Ask",
                # A receipt takes nothing from stock, so there is nothing to reserve —
                # stated outright rather than left to a default that reads as a rule.
                reservation_policy="None",
                color="#22C55E",
            )

        # Create Delivery Orders transfer type if it doesn't exist
        delivery_code = f"{self.code}-OUT"
        existing_delivery = await TransferType.filter(code=delivery_code, warehouse__id__eq=self.id).first()
        if not existing_delivery:
            await TransferType.create(
                name=f"{self.code}: Delivery Orders",
                code=delivery_code,
                sequence=20,
                direction="Outbound",
                move_type="Delivery",
                warehouse=self,
                default_source_location=self.location_stock,
                default_dest_location=customer_loc,
                backorder_policy="Ask",
                # Ship what is on hand and backorder the balance — the pairing the
                # backorder policy above assumes. A warehouse that must never ship an
                # incomplete order switches this to Strict deliberately.
                reservation_policy="Partial",
                color="#3B82F6",
            )

        # Create Internal Transfers transfer type if it doesn't exist
        internal_code = f"{self.code}-INT"
        existing_internal = await TransferType.filter(code=internal_code, warehouse__id__eq=self.id).first()
        if not existing_internal:
            await TransferType.create(
                name=f"{self.code}: Internal Transfers",
                code=internal_code,
                sequence=30,
                direction="Internal",
                move_type="Internal",
                warehouse=self,
                default_source_location=self.location_stock,
                default_dest_location=self.location_stock,
                # Same as receipts/deliveries: a half-moved internal transfer leaves real
                # demand behind (a pick that fed a delivery, a replenishment between bins),
                # and dropping it silently loses the remainder. "Never" is only right where
                # the shortfall is tracked on another document — dropship, whose remainder
                # stays on the purchase order.
                backorder_policy="Ask",
                # This is also the type manufacturing uses for component pickings, which
                # legitimately consume short (deferred material policy, negative-stock
                # products) — Strict here would block production outright.
                reservation_policy="Partial",
                color="#8B5CF6",
            )

    async def _create_default_routes(self):
        """Create default routes based on warehouse step presets."""
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        TransferType = get_model("TransferType")
        Location = get_model("Location")

        # Ensure location relations are fetched (may be lazy proxies after create/update)
        await self.fetch_related(
            "location_stock", "location_input", "location_output", "location_quality", "location_packing"
        )

        # Get external locations
        supplier_loc = await Location.filter(location_type="Supplier").first()
        customer_loc = await Location.filter(location_type="Customer").first()

        if not supplier_loc or not customer_loc:
            raise UserError(
                "Cannot create default routes: Supplier and Customer locations are missing. "
                "Ensure inventory seed data is loaded or create locations with type 'Supplier' and 'Customer'."
            )

        # Get transfer types for this warehouse
        receipt_type = await TransferType.filter(code=f"{self.code}-IN", warehouse__id__eq=self.id).first()
        delivery_type = await TransferType.filter(code=f"{self.code}-OUT", warehouse__id__eq=self.id).first()
        internal_type = await TransferType.filter(code=f"{self.code}-INT", warehouse__id__eq=self.id).first()

        # Create Reception Route
        await self._create_reception_route(Route, RouteStep, supplier_loc, receipt_type, internal_type)

        # Create Delivery Route
        await self._create_delivery_route(Route, RouteStep, customer_loc, delivery_type, internal_type)

        # Create Internal Route
        await self._create_internal_route(Route, RouteStep, internal_type)

        await self._create_resupply_routes(Route, RouteStep, internal_type)

    async def _create_resupply_routes(self, Route, RouteStep, internal_type):
        """One Supply route per warehouse that resupplies this one.

        Regenerated wholesale, mirroring how the reception/delivery routes are refreshed
        when their preset changes, so unticking a warehouse removes its route rather than
        leaving a stale one that still resolves.
        """
        await self.fetch_related("resupply_from", "location_stock")
        sources = list(self.resupply_from or [])

        # Drop routes for warehouses no longer named — including all of them when the
        # list is emptied.
        keep_codes = {f"{self.code}-RESUPPLY-{w.code}" for w in sources}
        for stale in await Route.filter(
            warehouse=self.id, route_type="Supply", is_system=True
        ).all():
            if stale.code and stale.code.startswith(f"{self.code}-RESUPPLY-") and stale.code not in keep_codes:
                await RouteStep.filter(route=stale.id).delete()
                await stale.with_ctx(allow_system_delete=True).delete()

        for source in sources:
            if source.id == self.id:
                continue  # a warehouse cannot resupply itself
            await source.fetch_related("location_stock")
            if not source.location_stock or not self.location_stock:
                continue

            code = f"{self.code}-RESUPPLY-{source.code}"
            route = await Route.filter(code=code, warehouse=self.id).first()
            if not route:
                route = await Route.create(
                    name=f"{self.code}: Resupply from {source.code}",
                    code=code,
                    route_type="Supply",
                    applies_to_product=True,
                    is_system=True,
                    warehouse=self,
                )
            else:
                await RouteStep.filter(route=route.id).delete()

            await RouteStep.create(
                route=route,
                sequence=10,
                name=f"Resupply from {source.name}",
                action="Transfer",
                source_location=source.location_stock,
                dest_location=self.location_stock,
                transfer_type=internal_type,
            )

    async def _create_reception_route(self, Route, RouteStep, supplier_loc, receipt_type, internal_type):
        """Create reception route based on reception_steps preset."""
        route_code = f"{self.code}-RECV"

        # Check if route already exists
        existing = await Route.filter(code=route_code, warehouse=self.id).first()
        if existing:
            # Update existing route steps if preset changed
            await self._update_reception_steps(existing, RouteStep, supplier_loc, receipt_type, internal_type)
            # Keep a route the user chose instead of the generated one.
            if self.reception_route_id in (None, existing.id):
                self.reception_route = existing
                await self.save()
            return

        # Create new reception route
        route = await Route.create(
            name=f"{self.code}: Reception",
            code=route_code,
            route_type="Reception",
            is_system=True,
            warehouse=self,
        )

        # Create steps based on preset
        await self._create_reception_steps(route, RouteStep, supplier_loc, receipt_type, internal_type)

        if not self.reception_route_id:
            self.reception_route = route
            await self.save()

    async def _create_reception_steps(self, route, RouteStep, supplier_loc, receipt_type, internal_type):
        """Create route steps for reception based on preset."""
        if self.reception_steps == "Direct":
            # Single step: Supplier → Stock
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Receive to Stock",
                action="Pull",
                source_location=supplier_loc,
                dest_location=self.location_stock,
                transfer_type=receipt_type,
            )
        elif self.reception_steps == "Two-Step":
            # Step 1: Supplier → Input
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Receive to Input",
                action="Pull",
                source_location=supplier_loc,
                dest_location=self.location_input,
                transfer_type=receipt_type,
            )
            # Step 2: Input → Stock
            await RouteStep.create(
                route=route,
                sequence=20,
                name="Input to Stock",
                action="Pull",
                source_location=self.location_input,
                dest_location=self.location_stock,
                transfer_type=internal_type,
            )
        else:  # Three-Step
            # Step 1: Supplier → Input
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Receive to Input",
                action="Pull",
                source_location=supplier_loc,
                dest_location=self.location_input,
                transfer_type=receipt_type,
            )
            # Step 2: Input → QC
            await RouteStep.create(
                route=route,
                sequence=20,
                name="Input to Quality Control",
                action="Pull",
                source_location=self.location_input,
                dest_location=self.location_quality,
                transfer_type=internal_type,
            )
            # Step 3: QC → Stock
            await RouteStep.create(
                route=route,
                sequence=30,
                name="Quality Control to Stock",
                action="Pull",
                source_location=self.location_quality,
                dest_location=self.location_stock,
                transfer_type=internal_type,
            )

    async def _update_reception_steps(self, route, RouteStep, supplier_loc, receipt_type, internal_type):
        """Update existing reception route when preset changes."""
        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await RouteStep.filter(route=route).bulk_delete()

        # Create new steps
        await self._create_reception_steps(route, RouteStep, supplier_loc, receipt_type, internal_type)

    async def _create_delivery_route(self, Route, RouteStep, customer_loc, delivery_type, internal_type):
        """Create delivery route based on delivery_steps preset."""
        route_code = f"{self.code}-DELV"

        # Check if route already exists
        existing = await Route.filter(code=route_code, warehouse=self.id).first()
        if existing:
            await self._update_delivery_steps(existing, RouteStep, customer_loc, delivery_type, internal_type)
            # Keep a route the user chose instead of the generated one.
            if self.delivery_route_id in (None, existing.id):
                self.delivery_route = existing
                await self.save()
            return

        # Create new delivery route
        route = await Route.create(
            name=f"{self.code}: Delivery",
            code=route_code,
            route_type="Delivery",
            is_system=True,
            warehouse=self,
        )

        # Create steps based on preset
        await self._create_delivery_steps(route, RouteStep, customer_loc, delivery_type, internal_type)

        if not self.delivery_route_id:
            self.delivery_route = route
            await self.save()

    async def _create_delivery_steps(self, route, RouteStep, customer_loc, delivery_type, internal_type):
        """Create route steps for delivery based on preset."""
        if self.delivery_steps == "Direct":
            # Single step: Stock → Customer
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Ship from Stock",
                action="Pull",
                source_location=self.location_stock,
                dest_location=customer_loc,
                transfer_type=delivery_type,
            )
        elif self.delivery_steps == "Two-Step":
            # Step 1: Stock → Output
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Pick to Output",
                action="Pull",
                source_location=self.location_stock,
                dest_location=self.location_output,
                transfer_type=internal_type,
            )
            # Step 2: Output → Customer
            await RouteStep.create(
                route=route,
                sequence=20,
                name="Ship from Output",
                action="Pull",
                source_location=self.location_output,
                dest_location=customer_loc,
                transfer_type=delivery_type,
            )
        else:  # Three-Step
            # Step 1: Stock → Packing
            await RouteStep.create(
                route=route,
                sequence=10,
                name="Pick to Packing",
                action="Pull",
                source_location=self.location_stock,
                dest_location=self.location_packing,
                transfer_type=internal_type,
            )
            # Step 2: Packing → Output
            await RouteStep.create(
                route=route,
                sequence=20,
                name="Pack to Output",
                action="Pull",
                source_location=self.location_packing,
                dest_location=self.location_output,
                transfer_type=internal_type,
            )
            # Step 3: Output → Customer
            await RouteStep.create(
                route=route,
                sequence=30,
                name="Ship from Output",
                action="Pull",
                source_location=self.location_output,
                dest_location=customer_loc,
                transfer_type=delivery_type,
            )

    async def _update_delivery_steps(self, route, RouteStep, customer_loc, delivery_type, internal_type):
        """Update existing delivery route when preset changes."""
        # Use bulk_delete for efficient batch deletion instead of one-by-one
        await RouteStep.filter(route=route).bulk_delete()

        # Create new steps
        await self._create_delivery_steps(route, RouteStep, customer_loc, delivery_type, internal_type)

    async def _create_internal_route(self, Route, RouteStep, internal_type):
        """Create internal route for warehouse."""
        route_code = f"{self.code}-INT"

        # Check if route already exists
        existing = await Route.filter(code=route_code, warehouse=self.id).first()
        if existing:
            # Keep a route the user chose instead of the generated one.
            if self.internal_route_id in (None, existing.id):
                self.internal_route = existing
                await self.save()
            return

        # Create new internal route
        route = await Route.create(
            name=f"{self.code}: Internal",
            code=route_code,
            route_type="Internal",
            is_system=True,
            warehouse=self,
        )

        # Single step: Stock → Stock (locations set per-transfer)
        await RouteStep.create(
            route=route,
            sequence=10,
            name="Internal Transfer",
            action="Pull",
            source_location=self.location_stock,
            dest_location=self.location_stock,
            transfer_type=internal_type,
        )

        if not self.internal_route_id:
            self.internal_route = route
            await self.save()

    async def get_reception_route(self):
        """Get the active reception route for this warehouse."""
        await self.fetch_related("reception_route")
        if self.reception_route:
            return self.reception_route
        # Fall back to system route for this warehouse
        Route = get_model("Route")
        return await Route.filter(
            warehouse=self,
            route_type="Reception",
            is_system=True,
        ).first()

    async def get_delivery_route(self):
        """Get the active delivery route for this warehouse."""
        await self.fetch_related("delivery_route")
        if self.delivery_route:
            return self.delivery_route
        # Fall back to system route for this warehouse
        Route = get_model("Route")
        return await Route.filter(
            warehouse=self,
            route_type="Delivery",
            is_system=True,
        ).first()

    async def get_internal_route(self):
        """Get the active internal route for this warehouse."""
        await self.fetch_related("internal_route")
        if self.internal_route:
            return self.internal_route
        # Fall back to system route for this warehouse
        Route = get_model("Route")
        return await Route.filter(
            warehouse=self,
            route_type="Internal",
            is_system=True,
        ).first()



class FkWarehouseResupply(Model):
    """Junction for Warehouse.resupply_from — which warehouses supply which."""

    _verbose_name = "Warehouse Resupply Link"

    warehouse = ManyToOne(
        "Warehouse", related_name="resupply_source_links", on_delete="CASCADE", required=True
    )
    source_warehouse = ManyToOne(
        "Warehouse", related_name="resupply_target_links", on_delete="CASCADE", required=True
    )
