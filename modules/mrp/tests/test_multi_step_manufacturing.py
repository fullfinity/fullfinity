# SPDX-License-Identifier: Apache-2.0
"""
Tests for multi-step manufacturing flows.

A warehouse describes production as two configurable chains:

* `manufacturing_steps`  — components travelling onto the production floor
  (Direct / Two-Step via Pre-Production / Three-Step via Pick QC)
* `finished_goods_steps` — finished goods travelling back into stock
  (Direct / Two-Step via Post-Production)

Both are materialised as real Routes whose steps the manufacturing order walks to
build its transfers. These tests cover the shape of those chains, where consumption
is recorded, and where stock physically ends up.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k multi_step
"""

from fullfinity.engine.base import get_model

# Absolute import: the test loader executes each test file standalone, so a relative
# import has no parent package to resolve against.
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class MultiStepManufacturingBase(MRPTestBase):
    """Shared helpers for driving a multi-step chain by hand."""

    async def _set_steps(self, *, components=None, finished=None):
        """Re-point the warehouse's presets and reload it (regenerates locations,
        transfer types and routes)."""
        Warehouse = get_model("Warehouse")
        vals = {}
        if components is not None:
            vals["manufacturing_steps"] = components
        if finished is not None:
            vals["finished_goods_steps"] = finished
        await self.warehouse.update(**vals)
        self.warehouse = await Warehouse.filter(id=self.warehouse.id).first()
        await self.warehouse.fetch_related(
            "location_stock",
            "location_production",
            "location_pre_production",
            "location_pick_qc",
            "location_post_production",
        )
        return self.warehouse

    async def _chain(self, mo):
        """Every transfer in the MO's component chain, head first."""
        await mo.fetch_related("picking_transfer")
        return await mo.chain_transfers(mo.picking_transfer)

    async def _validate_leg(self, transfer):
        """Fully validate one leg, taking everything that was reserved."""
        Transfer = get_model("Transfer")
        transfer = await Transfer.filter(id=transfer.id).prefetch_related("lines").first()
        for line in transfer.lines or []:
            await line.update(done_qty=line.planned_qty)
        await transfer.with_ctx(skip_validate_wizard=True).action_validate()
        return await Transfer.filter(id=transfer.id).first()

    async def _reload(self, mo):
        MO = get_model("ManufacturingOrder")
        return await MO.filter(id=mo.id).first()

    async def _qty_at(self, variant, location):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(product_variant=variant.id, location=location.id).sum("quantity") or 0

    async def _produce_via_wizard(self, mo, qty, row_editor=None):
        """Open the wizard the UI way (ctx seeds the component grid), optionally edit
        each row via the async `row_editor` callback, then produce."""
        ProduceWizard = get_model("ProduceWizard")
        wizard = await ProduceWizard.new({}, ctx={"active_id": mo.id})
        # Typing the quantity, as the operator does: the components rescale to it.
        wizard.quantity = qty
        await wizard.on_quantity_change()
        await wizard.fetch_related("component_lines")
        for row in wizard.component_lines or []:
            await row.fetch_related("product_variant", "lot")
            if row_editor:
                await row_editor(row)
        await wizard.action_produce()


class TestManufacturingChainSetup(MultiStepManufacturingBase):
    """The warehouse generates locations, transfer types and routes from its presets."""

    async def test_multi_step_creates_staging_locations(self):
        wh = await self._set_steps(components="Three-Step", finished="Two-Step")

        self.assertIsNotNone(wh.location_pre_production, "Two/Three-Step needs a Pre-Production location")
        self.assertIsNotNone(wh.location_pick_qc, "Three-Step needs a Pick QC location")
        self.assertIsNotNone(wh.location_post_production, "Two-Step finished goods needs Post-Production")

    async def test_multi_step_creates_dedicated_transfer_types(self):
        """Component picking and finished-goods storing get their own types rather than
        being folded into the generic internal type."""
        await self._set_steps(components="Two-Step", finished="Two-Step")
        TransferType = get_model("TransferType")

        pick = await TransferType.filter(code=f"{self.warehouse.code}-PICK", warehouse=self.warehouse).first()
        store = await TransferType.filter(code=f"{self.warehouse.code}-STORE", warehouse=self.warehouse).first()

        self.assertIsNotNone(pick, "A Pick Components transfer type should be generated")
        self.assertIsNotNone(store, "A Store Finished Product transfer type should be generated")
        self.assertEqual(pick.direction, "Internal")
        self.assertEqual(store.direction, "Internal")

    async def test_routes_track_the_preset(self):
        """Raising the preset regenerates the route's steps rather than leaving stale ones."""
        await self._set_steps(components="Direct")
        route = await self.warehouse.get_manufacturing_route()
        await route.fetch_related("steps")
        self.assertEqual(len(route.steps), 1, "Direct is a single Stock -> Production step")

        await self._set_steps(components="Three-Step")
        route = await self.warehouse.get_manufacturing_route()
        await route.fetch_related("steps")
        self.assertEqual(
            len(route.steps),
            3,
            f"Three-Step is Stock -> QC -> Pre-Production -> Production, got {len(route.steps)} "
            f"steps on route {route.code}: {[s.name for s in route.steps]}",
        )

        # And back down again — steps are regenerated, not accumulated.
        await self._set_steps(components="Two-Step")
        route = await self.warehouse.get_manufacturing_route()
        await route.fetch_related("steps")
        self.assertEqual(len(route.steps), 2, "Lowering the preset must drop the extra step")

    async def test_route_steps_are_manual_triggered(self):
        """Manufacturing legs are built by the order walking the route. If they were
        reactive they would also fire on unrelated transfers landing in stock."""
        await self._set_steps(components="Two-Step")
        route = await self.warehouse.get_manufacturing_route()
        await route.fetch_related("steps")
        for step in route.steps:
            self.assertEqual(step.trigger, "Manual")

    async def test_a_chosen_route_survives_a_change_of_steps(self):
        """Choosing another Component Supply Route on the warehouse replaces the generated
        one; changing the steps afterwards rebuilds the generated route but keeps the choice."""
        Route = get_model("Route")
        own = await Route.create(name="Our Own Components", route_type="Manufacturing")
        await self.warehouse.update(manufacturing_route=own)

        wh = await self._set_steps(components="Two-Step")

        self.assertEqual(wh.manufacturing_route_id, own.id, "changing steps replaced the chosen route")
        generated = await Route.filter(code=f"{wh.code}-MFG-IN").prefetch_related("steps").first()
        self.assertEqual(len(generated.steps), 2, "the generated route must still follow the new steps")


class TestComponentChain(MultiStepManufacturingBase):
    """Components travel Stock -> ... -> Production as a chain of transfers."""

    async def test_two_step_confirm_builds_two_legs(self):
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)

        chain = await self._chain(mo)
        self.assertEqual(len(chain), 2)

        await chain[0].fetch_related("source_location", "dest_location")
        await chain[1].fetch_related("source_location", "dest_location")
        self.assertEqual(chain[0].source_location.id, self.warehouse.location_stock.id)
        self.assertEqual(chain[0].dest_location.id, self.warehouse.location_pre_production.id)
        self.assertEqual(chain[1].source_location.id, self.warehouse.location_pre_production.id)
        self.assertEqual(chain[1].dest_location.id, self.warehouse.location_production.id)

    async def test_three_step_confirm_builds_three_legs(self):
        await self._set_steps(components="Three-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)

        chain = await self._chain(mo)
        self.assertEqual(len(chain), 3)

        await chain[0].fetch_related("dest_location")
        self.assertEqual(chain[0].dest_location.id, self.warehouse.location_pick_qc.id)

    async def test_component_transfer_points_at_the_consuming_leg(self):
        """`picking_transfer` is the head (the pick out of stock); `component_transfer`
        is the tail, the leg that lands in Production and records consumption."""
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        chain = await self._chain(mo)
        await mo.fetch_related("component_transfer")
        self.assertEqual(mo.picking_transfer_id, chain[0].id)
        self.assertEqual(mo.component_transfer_id, chain[-1].id)

    async def test_direct_head_and_tail_are_the_same_transfer(self):
        await self._set_steps(components="Direct")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        self.assertEqual(mo.picking_transfer_id, mo.component_transfer_id)

    async def test_component_demand_is_not_duplicated_across_legs(self):
        """Every leg carries the same demand, but only the consuming leg's plans are
        surfaced on the MO — otherwise each component appears once per leg."""
        await self._set_steps(components="Three-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        await mo.fetch_related("component_plans")
        # The BoM has exactly two component lines.
        self.assertEqual(len(mo.component_plans), 2)

    async def test_picking_count_covers_the_whole_chain(self):
        """The smart button used to read 1 on a three-leg chain, hiding the staging legs."""
        await self._set_steps(components="Three-Step", finished="Direct")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        self.assertEqual(mo.picking_count, 3)


class TestComponentsReadyGating(MultiStepManufacturingBase):
    """`components_ready` gates the Produce button."""

    async def test_not_ready_until_staging_legs_are_done(self):
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        self.assertFalse(mo.components_ready, "Components have not reached the floor yet")

        chain = await self._chain(mo)
        await self._validate_leg(chain[0])
        mo = await self._reload(mo)

        self.assertTrue(mo.components_ready, "Staged components are ready to consume")

    async def test_ready_leaves_the_consuming_leg_open(self):
        """The final leg must still be OPEN when the order is ready — it is what the
        Produce wizard writes the operator's consumption onto. Requiring the whole
        chain to be Done left nothing to write to and silently discarded the grid.
        """
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        chain = await self._chain(mo)
        await self._validate_leg(chain[0])
        mo = await self._reload(mo)

        self.assertTrue(mo.components_ready)

        Transfer = get_model("Transfer")
        consuming = await Transfer.filter(id=mo.component_transfer_id).first()
        self.assertNotIn(consuming.state, ["Done", "Cancelled"])


class TestMultiStepConsumption(MultiStepManufacturingBase):
    """Producing consumes components off the leg that lands in Production."""

    async def _produce_two_step(self, qty=2.0):
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=qty)
        chain = await self._chain(mo)
        await self._validate_leg(chain[0])
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)
        await self._produce(mo, qty)
        return await self._reload(mo)

    async def test_producing_consumes_from_the_staging_area(self):
        """Components are drawn from Pre-Production, where staging left them —
        not from stock, which they have already left."""
        start_stock = await self._qty_at(self.comp_a_variant, self.warehouse.location_stock)

        mo = await self._produce_two_step(qty=2.0)

        self.assertEqual(mo.state, "Done")
        # BoM line A is 2 per unit; 2 units produced consumes 4.
        end_stock = await self._qty_at(self.comp_a_variant, self.warehouse.location_stock)
        self.assertEqual(end_stock, start_stock - 4)

        staged = await self._qty_at(self.comp_a_variant, self.warehouse.location_pre_production)
        self.assertEqual(staged, 0, "Staged components should be fully consumed into production")

    async def test_consumption_is_recorded_on_the_consuming_leg(self):
        mo = await self._produce_two_step(qty=2.0)

        Transfer = get_model("Transfer")
        consuming = await Transfer.filter(id=mo.component_transfer_id).prefetch_related("lines").first()
        self.assertEqual(consuming.state, "Done")
        self.assertTrue(
            any((line.done_qty or 0) > 0 for line in consuming.lines or []),
            "The consuming leg should carry the recorded consumption",
        )

    async def test_shortfall_line_uses_the_consuming_legs_locations(self):
        """An unreserved shortfall line must sit on its own transfer's locations. It
        used to be written with the MO's stock->production pair, contradicting the
        Pre-Production->Production leg carrying it."""
        await self._set_steps(components="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        chain = await self._chain(mo)
        await self._validate_leg(chain[0])
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        # Leave extra, unreserved stock sitting in the staging area (a leftover from an
        # earlier run). Consuming more than THIS order staged is then physically
        # possible, and the excess becomes an unreserved shortfall line.
        StockLevel = get_model("StockLevel")
        for variant in (self.comp_a_variant, self.comp_b_variant):
            await StockLevel.update_quantity(
                variant, self.warehouse.location_pre_production, 10.0, _internal=True
            )

        await self._produce_via_wizard(
            mo,
            2.0,
            row_editor=lambda row: row.update(to_consume=(row.to_consume or 0) + 1),
        )

        TransferLine = get_model("TransferLine")
        Transfer = get_model("Transfer")
        mo = await self._reload(mo)
        consuming = await Transfer.filter(id=mo.component_transfer_id).first()
        await consuming.fetch_related("source_location", "dest_location")

        for line in await TransferLine.filter(transfer=consuming.id).all():
            await line.fetch_related("source_location", "dest_location")
            if line.source_location:
                self.assertEqual(
                    line.source_location.id,
                    consuming.source_location.id,
                    "A line's source must match the transfer carrying it",
                )
            if line.dest_location:
                self.assertEqual(line.dest_location.id, consuming.dest_location.id)


class TestFinishedGoodsChain(MultiStepManufacturingBase):
    """Finished goods travel Production -> ... -> Stock."""

    async def test_direct_lands_straight_in_stock(self):
        await self._set_steps(components="Direct", finished="Direct")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        await mo.action_start()
        mo = await self._reload(mo)
        await self._produce(mo, 2.0)

        in_stock = await self._qty_at(self.finished_variant, self.warehouse.location_stock)
        self.assertEqual(in_stock, 2.0)

    async def test_two_step_holds_goods_before_storing(self):
        """Two-Step finished goods used to be a no-op: production wrote straight to
        stock and no storing transfer was ever created."""
        await self._set_steps(components="Direct", finished="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        await mo.action_start()
        mo = await self._reload(mo)
        await self._produce(mo, 2.0)
        mo = await self._reload(mo)

        # Goods are held in Post-Production, not yet in stock.
        held = await self._qty_at(self.finished_variant, self.warehouse.location_post_production)
        self.assertEqual(held, 2.0, "Finished goods should be held before being stored")
        in_stock = await self._qty_at(self.finished_variant, self.warehouse.location_stock)
        self.assertEqual(in_stock, 0, "Goods reach stock only once the storing leg is validated")

        # A storing transfer exists and moves them the rest of the way.
        await mo.fetch_related("finished_transfer")
        self.assertIsNotNone(mo.finished_transfer, "A storing transfer should have been created")
        await self._validate_leg(mo.finished_transfer)

        in_stock = await self._qty_at(self.finished_variant, self.warehouse.location_stock)
        self.assertEqual(in_stock, 2.0)

    async def test_storing_leg_runs_between_the_right_locations(self):
        await self._set_steps(components="Direct", finished="Two-Step")
        mo = await self._create_and_confirm_mo(quantity=1.0)
        await mo.action_start()
        mo = await self._reload(mo)
        await self._produce(mo, 1.0)
        mo = await self._reload(mo)

        await mo.fetch_related("finished_transfer")
        await mo.finished_transfer.fetch_related("source_location", "dest_location")
        self.assertEqual(mo.finished_transfer.source_location.id, self.warehouse.location_post_production.id)
        self.assertEqual(mo.finished_transfer.dest_location.id, self.warehouse.location_stock.id)


class TestWorkOrderComponentPicking(MultiStepManufacturingBase):
    """A component assigned to a BoM operation belongs to that operation's work order,
    and is consumed when that station finishes rather than in one lump at the end."""

    async def _assign_component_a_to_assembly(self):
        """Route Component A through the Assembly operation; leave B order-wide."""
        await self.bom_line_a.update(operation=self.op_assembly)

    async def _wo_for(self, mo, operation):
        await mo.fetch_related("work_orders")
        for wo in mo.work_orders or []:
            if wo.bom_operation_id == operation.id:
                return wo
        return None

    async def test_component_demand_is_attributed_to_its_work_order(self):
        await self._assign_component_a_to_assembly()
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        wo = await self._wo_for(mo, self.op_assembly)
        self.assertIsNotNone(wo)
        await wo.fetch_related("component_plans")

        variants = set()
        for plan in wo.component_plans or []:
            await plan.fetch_related("product_variant")
            variants.add(plan.product_variant.id)
        self.assertEqual(
            variants,
            {self.comp_a_variant.id},
            "Only the component assigned to this operation belongs to its work order",
        )

    async def test_unassigned_components_stay_order_wide(self):
        await self._assign_component_a_to_assembly()
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)

        TransferPlan = get_model("TransferPlan")
        plans = await TransferPlan.filter(transfer=mo.component_transfer_id).all()
        unassigned = []
        for plan in plans:
            if not plan.work_order_id:
                await plan.fetch_related("product_variant")
                unassigned.append(plan.product_variant.id)

        self.assertEqual(unassigned, [self.comp_b_variant.id], "Component B has no operation")

    async def test_completing_a_station_records_its_own_consumption(self):
        await self._assign_component_a_to_assembly()
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        wo = await self._wo_for(mo, self.op_assembly)
        await wo.action_done()

        # The station's own demand is settled...
        await wo.fetch_related("component_plans")
        for plan in wo.component_plans or []:
            reloaded = await get_model("TransferPlan").filter(id=plan.id).first()
            self.assertTrue(reloaded.components_consumed)

        # ...and it is recorded on the consuming leg, not left for the end of the order.
        TransferLine = get_model("TransferLine")
        for plan in wo.component_plans or []:
            lines = await TransferLine.filter(transfer_plan=plan.id).all()
            self.assertTrue(any((line.done_qty or 0) > 0 for line in lines))

    async def test_a_station_records_what_it_used_with_nothing_held_for_it(self):
        """A component row exists only for stock held. A station that finishes while its
        component is held for none of its demand still used it: the whole quantity is
        recorded (on a row of its own), not dropped while the demand reads consumed."""
        await self._assign_component_a_to_assembly()
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)
        Transfer = get_model("Transfer")
        consuming = await Transfer.filter(id=mo.component_transfer_id).first()
        await consuming.action_unreserve_stock()
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        wo = await self._wo_for(mo, self.op_assembly)
        await wo.action_done()

        TransferLine = get_model("TransferLine")
        await wo.fetch_related("component_plans")
        for plan in wo.component_plans or []:
            done = sum(line.done_qty for line in await TransferLine.filter(transfer_plan=plan.id).all())
            self.assertAlmostEqual(done, plan.quantity, places=6)

    async def test_produce_wizard_skips_components_already_consumed_at_a_station(self):
        """The wizard's grid is what is still outstanding — offering a station's
        already-recorded material again would book it twice."""
        await self._assign_component_a_to_assembly()
        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        wo = await self._wo_for(mo, self.op_assembly)
        await wo.action_done()
        mo = await self._reload(mo)

        ProduceWizard = get_model("ProduceWizard")
        rows = await ProduceWizard._build_component_rows(mo)
        row_variants = set()
        for row in rows:
            await row.fetch_related("product_variant")
            row_variants.add(row.product_variant.id)

        self.assertNotIn(self.comp_a_variant.id, row_variants, "Already consumed at the station")
        self.assertIn(self.comp_b_variant.id, row_variants, "Order-wide component is still outstanding")

    async def test_station_consumption_is_not_double_counted_on_produce(self):
        await self._assign_component_a_to_assembly()
        start = await self._qty_at(self.comp_a_variant, self.warehouse.location_stock)

        mo = await self._create_and_confirm_mo(quantity=2.0)
        mo = await self._reload(mo)
        await mo.action_start()
        mo = await self._reload(mo)

        wo = await self._wo_for(mo, self.op_assembly)
        await wo.action_done()
        mo = await self._reload(mo)
        await self._produce(mo, 2.0)

        # BoM line A is 2 per unit x 2 units = 4, consumed exactly once.
        end = await self._qty_at(self.comp_a_variant, self.warehouse.location_stock)
        self.assertEqual(end, start - 4)


class TestMultiStepCancellation(MultiStepManufacturingBase):
    """Cancelling an order must release every leg, not just the head."""

    async def test_cancel_cancels_the_whole_chain(self):
        await self._set_steps(components="Three-Step")
        mo = await self._create_and_confirm_mo(quantity=2.0)
        chain = await self._chain(mo)
        self.assertEqual(len(chain), 3)

        await mo.action_cancel()

        Transfer = get_model("Transfer")
        for leg in chain:
            reloaded = await Transfer.filter(id=leg.id).first()
            self.assertEqual(
                reloaded.state,
                "Cancelled",
                "Every leg must be cancelled — a stale leg holds reservations for an order that will never run",
            )
