# SPDX-License-Identifier: Apache-2.0
from datetime import datetime

from fullfinity.engine.base import *


class WarehouseMrp(Model):
    """Extension of Warehouse to add manufacturing locations, transfer types and routes.

    A warehouse describes production as two configurable chains:

    * `manufacturing_steps` — how components travel from stock onto the floor
      (Direct / Two-Step via Pre-Production / Three-Step via Pick QC).
    * `finished_goods_steps` — how finished goods travel from the floor back into
      stock (Direct / Two-Step via Post-Production).

    Both are materialised as real Routes (`{CODE}-MFG-IN` / `{CODE}-MFG-OUT`) whose
    steps carry the locations and transfer types. Manufacturing orders build their
    transfers by walking those route steps, exactly the way receptions and deliveries
    walk theirs — so a user can inspect, reorder or re-point the chain from
    Inventory → Setup → Routes rather than it being hardcoded in Python.
    """

    __inherit__ = "Warehouse"

    manufacturing_steps = Selection(
        choices=["Direct", "Two-Step", "Three-Step"],
        default="Direct",
        max_length=20,
        description="Component Supply",
        hint=(
            "Direct: Pick components straight to production.\n"
            "Two-Step: Pick to staging, then to production.\n"
            "Three-Step: Pick, QC, then to production."
        ),
    )
    finished_goods_steps = Selection(
        choices=["Direct", "Two-Step"],
        default="Direct",
        max_length=20,
        description="Finished Goods",
        hint=(
            "Direct: Finished goods go straight from production into stock.\n"
            "Two-Step: Finished goods land in Post-Production first, then are stored into stock."
        ),
    )

    location_production = ManyToOne(
        "Location",
        related_name="warehouses_as_production",
        description="Production Location",
        on_delete="SET NULL",
        hint="Virtual location for work-in-progress during manufacturing.",
    )
    location_pre_production = ManyToOne(
        "Location",
        related_name="warehouses_as_pre_production",
        description="Pre-Production Location",
        on_delete="SET NULL",
        hint="Staging area for components before production (Two-Step/Three-Step).",
        filter="Q(location_type='Storage')",
    )
    location_pick_qc = ManyToOne(
        "Location",
        related_name="warehouses_as_pick_qc",
        description="Pick QC Location",
        on_delete="SET NULL",
        hint="Quality control for picked components (Three-Step).",
        filter="Q(location_type='Storage')",
    )
    location_post_production = ManyToOne(
        "Location",
        related_name="warehouses_as_post_production",
        description="Post-Production Location",
        on_delete="SET NULL",
        hint="Holding area for finished goods before they are stored into stock (Two-Step finished goods).",
        filter="Q(location_type='Storage')",
    )

    manufacturing_route = ManyToOne(
        "Route",
        related_name="manufacturing_warehouses",
        description="Component Supply Route",
        on_delete="SET NULL",
        filter="Q(route_type='Manufacturing')",
        hint="The route components travel from stock onto the production floor. Starts as the route "
        "built from Component Supply, which changing those steps keeps up to date; choose another "
        "route to use your own.",
    )
    finished_goods_route = ManyToOne(
        "Route",
        related_name="finished_goods_warehouses",
        description="Finished Goods Route",
        on_delete="SET NULL",
        filter="Q(route_type='Manufacturing')",
        hint="The route finished goods travel from the production floor into stock. Starts as the "
        "route built from Finished Goods, which changing those steps keeps up to date; choose "
        "another route to use your own.",
    )

    async def create(cls, records):
        """Extend to build the manufacturing locations, transfer types and routes."""
        result = await super().create(records)

        for warehouse in result:
            await warehouse._setup_manufacturing()

        return result

    async def update(cls, records, **vals):
        """Rebuild the manufacturing chain when either step preset changes."""
        preset_changed = []
        if "manufacturing_steps" in vals or "finished_goods_steps" in vals:
            for record in records:
                if vals.get("manufacturing_steps", record.manufacturing_steps) != record.manufacturing_steps:
                    preset_changed.append(record)
                elif vals.get("finished_goods_steps", record.finished_goods_steps) != record.finished_goods_steps:
                    preset_changed.append(record)

        result = await super().update(records, **vals)

        # Re-read before rebuilding: the chain is derived from the preset fields, so
        # working from the caller's pre-update instances would regenerate the OLD shape.
        Warehouse = get_model("Warehouse")
        for record in preset_changed:
            fresh = await Warehouse.filter(id=record.id).first()
            if fresh:
                await fresh._setup_manufacturing()

        return result

    # =========================================================================
    # SETUP
    # =========================================================================

    async def _setup_manufacturing(self):
        """Idempotently build locations, transfer types and routes for this warehouse.

        Safe to re-run: each piece is created only when missing, and the routes'
        steps are regenerated so a changed preset takes effect.
        """
        await self._create_manufacturing_locations()
        await self._create_manufacturing_transfer_types()
        await self._create_manufacturing_routes()

    async def _create_manufacturing_locations(self):
        """Create manufacturing locations based on the step presets."""
        Location = get_model("Location")
        await self.fetch_related("location_root")

        if not self.location_root:
            return

        updates = {}

        # Always create the virtual Production location — every preset needs somewhere
        # for work-in-progress to live while the order is being built.
        if not self.location_production:
            updates["location_production"] = await Location.create(
                name="Production",
                warehouse=self,
                parent=self.location_root,
                location_type="Production",
            )

        # Pre-Production staging (Two-Step or Three-Step components)
        if self.manufacturing_steps in ["Two-Step", "Three-Step"] and not self.location_pre_production:
            updates["location_pre_production"] = await Location.create(
                name="Pre-Production",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )

        # Pick QC (Three-Step components only)
        if self.manufacturing_steps == "Three-Step" and not self.location_pick_qc:
            updates["location_pick_qc"] = await Location.create(
                name="Pick QC",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )

        # Post-Production holding (Two-Step finished goods)
        if self.finished_goods_steps == "Two-Step" and not self.location_post_production:
            updates["location_post_production"] = await Location.create(
                name="Post-Production",
                warehouse=self,
                parent=self.location_root,
                location_type="Storage",
            )

        if updates:
            await self.update(**updates)

    async def _create_manufacturing_transfer_types(self):
        """Create the two manufacturing transfer types for this warehouse.

        Component picking and finished-goods storing were previously folded into the
        generic `{CODE}-INT` internal type, which made them indistinguishable on the
        Transfers overview and forced one backorder/reservation policy onto both.
        """
        TransferType = get_model("TransferType")
        await self.fetch_related("location_stock", "location_production")

        pick_code = f"{self.code}-PICK"
        if not await TransferType.filter(code=pick_code, warehouse__id__eq=self.id).first():
            await TransferType.create(
                name=f"{self.code}: Pick Components",
                code=pick_code,
                sequence=40,
                direction="Internal",
                move_type="Internal",
                warehouse=self,
                default_source_location=self.location_stock,
                default_dest_location=self.location_production,
                # A short component pick leaves real demand behind — the rest of the
                # kit still has to reach the floor — so the remainder is kept.
                backorder_policy="Ask",
                # Production legitimately consumes short (deferred material policy,
                # negative-stock components); Strict would block the run outright.
                reservation_policy="Partial",
                color="#F59E0B",
            )

        store_code = f"{self.code}-STORE"
        if not await TransferType.filter(code=store_code, warehouse__id__eq=self.id).first():
            await TransferType.create(
                name=f"{self.code}: Store Finished Product",
                code=store_code,
                sequence=50,
                direction="Internal",
                move_type="Internal",
                warehouse=self,
                default_source_location=self.location_production,
                default_dest_location=self.location_stock,
                backorder_policy="Ask",
                reservation_policy="Partial",
                color="#10B981",
            )

    async def _create_manufacturing_routes(self):
        """Create/refresh the component-supply and finished-goods routes."""
        Route = get_model("Route")
        RouteStep = get_model("RouteStep")
        TransferType = get_model("TransferType")

        await self.fetch_related(
            "location_stock",
            "location_production",
            "location_pre_production",
            "location_pick_qc",
            "location_post_production",
        )

        pick_type = await TransferType.filter(code=f"{self.code}-PICK", warehouse__id__eq=self.id).first()
        store_type = await TransferType.filter(code=f"{self.code}-STORE", warehouse__id__eq=self.id).first()

        await self._create_route_from_chain(
            Route,
            RouteStep,
            code=f"{self.code}-MFG-IN",
            name=f"{self.code}: Manufacturing Components",
            chain=self.get_manufacturing_input_chain(),
            step_names=self._input_step_names(),
            transfer_type=pick_type,
            link_field="manufacturing_route",
            linked_id=self.manufacturing_route_id,
        )
        await self._create_route_from_chain(
            Route,
            RouteStep,
            code=f"{self.code}-MFG-OUT",
            name=f"{self.code}: Manufacturing Finished Goods",
            chain=self.get_manufacturing_output_chain(),
            step_names=self._output_step_names(),
            transfer_type=store_type,
            link_field="finished_goods_route",
            linked_id=self.finished_goods_route_id,
        )

    async def _create_route_from_chain(
        self, Route, RouteStep, *, code, name, chain, step_names, transfer_type, link_field, linked_id
    ):
        """Create (or regenerate the steps of) one manufacturing route from a location chain.

        `chain` is a list of locations; each adjacent pair becomes one Pull step. Steps
        are regenerated wholesale on preset change, mirroring how reception/delivery
        routes are refreshed.
        """
        route = await Route.filter(code=code, warehouse=self.id).first()
        if not route:
            route = await Route.create(
                name=name,
                code=code,
                route_type="Manufacturing",
                is_system=True,
                warehouse=self,
            )
        else:
            # Preset may have changed — rebuild the steps from the current chain.
            await RouteStep.filter(route=route.id).delete()

        for index in range(len(chain) - 1):
            await RouteStep.create(
                route=route,
                sequence=(index + 1) * 10,
                name=step_names[index],
                action="Pull",
                # Manual: these legs are created by the manufacturing order walking the
                # route, never fired reactively by an unrelated transfer landing in stock.
                trigger="Manual",
                source_location=chain[index],
                dest_location=chain[index + 1],
                transfer_type=transfer_type,
            )

        # Link the generated route unless the warehouse points at a route the user chose.
        if linked_id in (None, route.id):
            await self.update(**{link_field: route})

    def _input_step_names(self):
        if self.manufacturing_steps == "Three-Step":
            return ["Pick Components to Pick QC", "Move Pick QC to Pre-Production", "Feed Pre-Production to Production"]
        if self.manufacturing_steps == "Two-Step":
            return ["Pick Components to Pre-Production", "Feed Pre-Production to Production"]
        return ["Pick Components to Production"]

    def _output_step_names(self):
        if self.finished_goods_steps == "Two-Step":
            return ["Move Finished Goods to Post-Production", "Store Finished Goods to Stock"]
        return ["Store Finished Goods to Stock"]

    # =========================================================================
    # CHAINS
    # =========================================================================

    def get_manufacturing_input_chain(self):
        """Locations components travel through on their way to the production floor.

        Direct:     Stock → Production
        Two-Step:   Stock → Pre-Production → Production
        Three-Step: Stock → Pick QC → Pre-Production → Production
        """
        if self.manufacturing_steps == "Three-Step":
            chain = [
                self.location_stock,
                self.location_pick_qc,
                self.location_pre_production,
                self.location_production,
            ]
        elif self.manufacturing_steps == "Two-Step":
            chain = [self.location_stock, self.location_pre_production, self.location_production]
        else:
            chain = [self.location_stock, self.location_production]

        return self._validated_chain(chain, self.manufacturing_steps, t("component supply"))

    def get_manufacturing_output_chain(self):
        """Locations finished goods travel through on their way into stock.

        Direct:   Production → Stock
        Two-Step: Production → Post-Production → Stock
        """
        if self.finished_goods_steps == "Two-Step":
            chain = [self.location_production, self.location_post_production, self.location_stock]
        else:
            chain = [self.location_production, self.location_stock]

        return self._validated_chain(chain, self.finished_goods_steps, t("finished goods"))

    def _validated_chain(self, chain, steps, flow):
        if any(loc is None for loc in chain):
            raise UserError(
                t(
                    "Warehouse '{name}' is configured for {steps} {flow} "
                    "but is missing required locations. Reconfigure the warehouse or create the missing locations.",
                    name=self.name,
                    steps=steps,
                    flow=flow,
                )
            )
        return chain

    async def get_manufacturing_route(self):
        """The component-supply route for this warehouse."""
        return await self._resolve_manufacturing_route("manufacturing_route", f"{self.code}-MFG-IN")

    async def get_finished_goods_route(self):
        """The finished-goods route for this warehouse."""
        return await self._resolve_manufacturing_route("finished_goods_route", f"{self.code}-MFG-OUT")

    async def _resolve_manufacturing_route(self, field_name, code):
        """Configured override → the warehouse's generated system route → build it now.

        The final fallback matters for warehouses that predate the manufacturing routes:
        rather than failing a confirm with "no route", the chain is generated on demand.
        """
        await self.fetch_related(field_name)
        configured = self.manufacturing_route if field_name == "manufacturing_route" else self.finished_goods_route
        if configured and configured.active:
            return configured

        Route = get_model("Route")
        route = await Route.filter(code=code, warehouse=self.id).first()
        if route:
            return route

        await self._setup_manufacturing()
        return await Route.filter(code=code, warehouse=self.id).first()

    async def _availability_supply_dates(cls, variant_ids, warehouse):
        """Open manufacturing orders are supply too: their output lands by a produce-time
        move, never a pending receipt, so the transfer-based answer cannot see them. The
        earliest `scheduled_end` of an open order making the variant into the warehouse
        counts — for a quote's line and for a sub-assembly on another order alike."""
        result = await super()._availability_supply_dates(variant_ids, warehouse)
        # Two stored columns, the variant as an FK id: loading the orders' computed fields
        # would derive each one's own component availability just to read a date.
        orders = await (
            get_model("ManufacturingOrder")
            .filter(
                product_variant__in=list(variant_ids),
                state__in=["Draft", "Confirmed", "In Progress"],
                warehouse=warehouse,
            )
            .skip_calculated_fields()
            .with_fields("product_variant", "scheduled_end")
            .all()
        )
        for mo in orders:
            when = mo.scheduled_end
            if not when or not mo.product_variant_id:
                continue
            when = when.date() if isinstance(when, datetime) else when
            vid = mo.product_variant_id
            if vid not in result or when < result[vid]:
                result[vid] = when
        return result
