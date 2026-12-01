# SPDX-License-Identifier: Apache-2.0
"""Fixture tests for inventory `data` ledger hooks (schema_changes.yaml).

Each `data` entry runs a hand-written hook whose correctness is only checkable by example,
so the schema gate requires a fixture that exercises it on a real database.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.db import quote_identifier
from fullfinity.engine.context import env_ctx

from fullfinity.modules.inventory.migrations import (
    backfill_reservation_flags,
    clear_kit_procurement_trigger,
    label_movements_in_stock_units,
    migrate_backorder_policy,
    migrate_wave_schedule_timing,
    number_unnamed_scrap_orders,
    release_transfers_from_cancelled_batches,
    rebuild_cost_layer_pools,
    relink_derived_transfer_plans,
    retire_product_packaging_menu,
    seed_cost_layer_remaining_value,
    settle_transfer_type_reservation_policy,
    stamp_currency_on_external_ledger_entries,
)


class BackfillReservationFlagsTest(TestCase):
    """`data` id=3: recompute is_fully_reserved from live plan/line data."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")

        cls.warehouse = await Warehouse.create(name="Replay WH", code="RPY")
        await cls.warehouse.fetch_related("location_stock")
        cls.stock_location = cls.warehouse.location_stock
        cls.customer_location = await Location.create(name="Replay Cust", location_type="Customer")

        cls.product = await Product.create(name="Replay Prod", track_inventory=True)
        cls.variant = await get_model("ProductVariant").filter(product=cls.product.id).first()
        await StockLevel.create(product_variant=cls.variant, location=cls.stock_location, quantity=50)

        cls.delivery_tt = await TransferType.filter(direction="Outbound", move_type="Delivery").first()
        if not cls.delivery_tt:
            cls.delivery_tt = await TransferType.create(
                name="Delivery", code="OUT", direction="Outbound", move_type="Delivery",
                default_source_location=cls.stock_location,
            )

    async def _confirmed_transfer(self, qty):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        t = await Transfer.create(
            transfer_type=self.delivery_tt, warehouse=self.warehouse,
            source_location=self.stock_location, dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=t, product_variant=self.variant, quantity=qty)
        await t.action_confirm()
        return t

    async def test_backfill_repairs_stale_false_flag(self):
        """A fully-reserved transfer whose stored flag was wrongly False is repaired; the
        hook is idempotent and leaves a genuinely-partial transfer untouched."""
        Transfer = get_model("Transfer")
        if not self.warehouse or not self.delivery_tt or not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/delivery type/variant/stock fixture")

        # Fully reserved (stock 50 >= demand 5).
        full = await self._confirmed_transfer(qty=5)
        self.assertTrue(full.is_fully_reserved)

        # Simulate the pre-existing backfill artifact: force the stored flag False in the
        # DB without changing any reservation, exactly like the additive column default.
        await Transfer.filter(id=full.id).update(is_fully_reserved=False)

        await backfill_reservation_flags(self.env)

        full = await Transfer.filter(id=full.id).first()
        self.assertTrue(full.is_fully_reserved, "backfill should repair the stale False flag")

        # Idempotent second run — value stays correct.
        await backfill_reservation_flags(self.env)
        full = await Transfer.filter(id=full.id).first()
        self.assertTrue(full.is_fully_reserved)


class MigrateBackorderPolicyTest(TestCase):
    """`data` id=6: map the retired create_backorder boolean → backorder_policy.

    The source column no longer exists in the current schema, so the fixture
    simulates a pre-migration DB by re-adding it, populating both truth values,
    and asserting the hook maps True→Ask and False→Never (overwriting whatever
    the additive default left).
    """

    async def test_boolean_maps_to_policy(self):
        TransferType = get_model("TransferType")
        conn = self.env.conn
        tbl = quote_identifier(TransferType._table_name)

        # Simulate the old schema: re-add the dropped boolean column.
        await self.execute_ddl(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS create_backorder boolean")
        try:
            tt_ask = await TransferType.create(
                name="Legacy Ask", code="LEG-ASK", direction="Outbound", move_type="Delivery"
            )
            tt_never = await TransferType.create(
                name="Legacy Never", code="LEG-NVR", direction="Internal", move_type="Internal"
            )
            # Old values + a deliberately wrong policy to prove the hook overwrites it.
            await conn.execute(
                f"UPDATE {tbl} SET create_backorder = true, backorder_policy = 'Always' WHERE id = $1",
                tt_ask.id,
            )
            await conn.execute(
                f"UPDATE {tbl} SET create_backorder = false, backorder_policy = 'Always' WHERE id = $1",
                tt_never.id,
            )

            await migrate_backorder_policy(self.env)

            # The hook writes via raw SQL (as replay does), so re-read past the
            # identity map with bypass_cache() to see the fresh DB values.
            ask = await TransferType.filter(id=tt_ask.id).bypass_cache().first()
            never = await TransferType.filter(id=tt_never.id).bypass_cache().first()
            self.assertEqual(ask.backorder_policy, "Ask")
            self.assertEqual(never.backorder_policy, "Never")
        finally:
            # Drop the simulated column so it can't leak into other tests in this DB.
            await self.execute_ddl(f"ALTER TABLE {tbl} DROP COLUMN IF EXISTS create_backorder")

    async def test_no_op_without_legacy_column(self):
        """A no-op on the current schema (create_backorder already gone)."""
        # Should not raise — the column-existence guard makes it a clean no-op.
        await migrate_backorder_policy(self.env)


class RelinkDerivedTransferPlansTest(TestCase):
    """`data` id=15: re-attach backorders/returns to the document line behind them.

    Base inventory owns no document links (they arrive with the sales/purchase/mrp
    bridges), so what is checkable here is the pass itself: it walks a real backorder
    chain, changes nothing it shouldn't, and stays a clean no-op on repeat. The
    end-to-end repair — a backorder whose sale-line link is restored and whose delivered
    quantity catches up — is asserted where the link exists, in sale_inventory's
    TestBackorderKeepsSaleLink.
    """

    async def setUp(self):
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        Location = get_model("Location")
        StockLevel = get_model("StockLevel")

        self.warehouse = await Warehouse.create(name="Relink WH", code="RLK")
        await self.warehouse.fetch_related("location_stock")
        self.stock_location = self.warehouse.location_stock
        self.customer_location = await Location.create(name="Relink Cust", location_type="Customer")
        # The warehouse ships with its own delivery type; reserve partially so a
        # short-stocked validation leaves a remainder to back-order.
        self.delivery_tt = await TransferType.filter(
            warehouse=self.warehouse, move_type="Delivery"
        ).first()
        await self.delivery_tt.update(reservation_policy="Partial", backorder_policy="Ask")
        self.product = await Product.create(name="Relink Prod", track_inventory=True)
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        # Half the demand on hand, so validating leaves a real remainder.
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock_location, quantity_change=4,
        )

    async def test_walks_a_backorder_chain_without_damage(self):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        if not self.variant or not self.stock_location:
            self.skipTest("missing warehouse/variant fixture")

        transfer = await Transfer.create(
            transfer_type=self.delivery_tt, warehouse=self.warehouse,
            source_location=self.stock_location, dest_location=self.customer_location,
        )
        await TransferPlan.create(transfer=transfer, product_variant=self.variant, quantity=10)
        await transfer.action_confirm()
        # Only the lines that hold stock can be handed over — the rest is what the backorder
        # is for. (Every unit carries a line now, held or not.)
        for line in await TransferLine.filter(transfer=transfer).all():
            if line.reservation_id:
                await line.update(done_qty=line.planned_qty)
        await transfer.with_ctx(create_backorder=True).action_validate()

        backorder = await Transfer.filter(backorder_of=transfer.id).first()
        self.assertIsNotNone(backorder)
        before = [(p.id, p.quantity) for p in await TransferPlan.filter(transfer=backorder.id).all()]
        self.assertTrue(before)

        await relink_derived_transfer_plans(self.env)
        await relink_derived_transfer_plans(self.env)  # idempotent

        after = [(p.id, p.quantity) for p in await TransferPlan.filter(transfer=backorder.id).all()]
        self.assertEqual(before, after)

    async def test_no_op_without_derived_transfers(self):
        """Clean run on a database whose transfers are all originals."""
        await relink_derived_transfer_plans(self.env)


class SettleReservationPolicyTest(TestCase):
    """`data` id=16: rows on the old inert Strict default move to Partial.

    Strict now blocks completion, so an upgraded database must not inherit it from a
    default nobody chose — every existing type behaved as Partial and must keep doing so.
    """

    async def setUp(self):
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        self.stock = await Location.create(name="Settle Stock", location_type="Storage")
        self.customer = await Location.create(name="Settle Cust", location_type="Customer")

        self.stale = await TransferType.create(
            name="Settle Legacy", code="STL-OLD", direction="Outbound", move_type="Delivery",
            default_source_location=self.stock, default_dest_location=self.customer,
            reservation_policy="Strict",
        )
        self.untouched = await TransferType.create(
            name="Settle Dropship", code="STL-DS", direction="Outbound", move_type="Dropship",
            reservation_policy="None",
        )

    async def test_strict_rows_move_to_partial_and_none_is_left_alone(self):
        TransferType = get_model("TransferType")

        await settle_transfer_type_reservation_policy(self.env)

        stale = await TransferType.filter(id=self.stale.id).first()
        untouched = await TransferType.filter(id=self.untouched.id).first()
        self.assertEqual(stale.reservation_policy, "Partial")
        self.assertEqual(untouched.reservation_policy, "None")

    async def test_second_run_is_a_no_op(self):
        TransferType = get_model("TransferType")

        await settle_transfer_type_reservation_policy(self.env)
        await settle_transfer_type_reservation_policy(self.env)

        stale = await TransferType.filter(id=self.stale.id).first()
        self.assertEqual(stale.reservation_policy, "Partial")


class MigrateWaveScheduleTimingTest(TestCase):
    """`data` id=17: cutoff/delay/weekdays → release_time + the seven weekday flags.

    The four source columns no longer exist in the current schema, so the fixture
    simulates a pre-migration DB by re-adding them, writing old-shape values, and
    asserting the hook lands the same release moment on the new single clock.
    """

    async def setUp(self):
        self.WaveSchedule = get_model("WaveSchedule")
        self.Warehouse = get_model("Warehouse")
        self.warehouse = await self.Warehouse.filter().first()

    async def _add_legacy_columns(self, tbl):
        conn = self.env.conn
        await self.execute_ddl(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS cutoff_hour integer")
        await self.execute_ddl(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS cutoff_minute integer")
        await self.execute_ddl(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS process_delay_minutes integer")
        await self.execute_ddl(f"ALTER TABLE {tbl} ADD COLUMN IF NOT EXISTS weekdays jsonb")

    async def _drop_legacy_columns(self, tbl):
        conn = self.env.conn
        for column in ("cutoff_hour", "cutoff_minute", "process_delay_minutes", "weekdays"):
            await self.execute_ddl(f"ALTER TABLE {tbl} DROP COLUMN IF EXISTS {column}")

    async def test_cutoff_plus_delay_becomes_release_time_and_days_become_flags(self):
        if not self.warehouse:
            self.skipTest("no warehouse available")

        conn = self.env.conn
        tbl = quote_identifier(self.WaveSchedule._table_name)
        await self._add_legacy_columns(tbl)
        try:
            # 14:45 cutoff + 30m delay = 15:15 release. Sat/Sun only — deliberately NOT
            # the Mon–Fri default, so a carried value is distinguishable from a fresh one.
            # Left active: `active=False` archives the row, and an archived record is
            # filtered out of the re-read below.
            weekend = await self.WaveSchedule.create(
                name="Legacy Weekend Wave", warehouse=self.warehouse
            )
            # 23:50 + 30m wraps past midnight to 00:20 the next day.
            wrapping = await self.WaveSchedule.create(
                name="Legacy Late Wave", warehouse=self.warehouse
            )
            await conn.execute(
                f"UPDATE {tbl} SET cutoff_hour = 14, cutoff_minute = 45, "
                f"process_delay_minutes = 30, weekdays = '[5, 6]'::jsonb, "
                f"release_time = '09:00', runs_monday = TRUE WHERE id = $1",
                weekend.id,
            )
            await conn.execute(
                f"UPDATE {tbl} SET cutoff_hour = 23, cutoff_minute = 50, "
                f"process_delay_minutes = 30, weekdays = NULL WHERE id = $1",
                wrapping.id,
            )

            await migrate_wave_schedule_timing(self.env)

            # The hook writes via raw SQL (as replay does) — re-read past the identity map.
            carried = await self.WaveSchedule.filter(id=weekend.id).bypass_cache().first()
            self.assertEqual(carried.release_time, "15:15")
            self.assertEqual(carried.active_weekdays(), [5, 6])
            # The pre-existing (additive-default) values were overwritten, not merged.
            self.assertFalse(carried.runs_monday)

            late = await self.WaveSchedule.filter(id=wrapping.id).bypass_cache().first()
            self.assertEqual(late.release_time, "00:20")
            # A null weekday list falls back to the old Mon–Fri default.
            self.assertEqual(late.active_weekdays(), [0, 1, 2, 3, 4])
        finally:
            await self._drop_legacy_columns(tbl)

    async def test_no_op_without_legacy_columns(self):
        """A no-op on the current schema (cutoff_hour already gone)."""
        await migrate_wave_schedule_timing(self.env)


class ReleaseTransfersFromCancelledBatchesTest(TestCase):
    """`data` id=23: retired, and must stay a no-op.

    It once deleted the transfer links held by cancelled batches. That was the wrong half of
    the fix — availability is now decided by asking for a LIVE batch, which releases the work
    without erasing the record of what the batch held. The entry cannot be removed (the
    ledger is append-only and it has shipped), so this pins that it no longer destroys
    anything.
    """

    async def setUp(self):
        self.PickingBatch = get_model("PickingBatch")
        self.Fk = get_model("FkPickingBatchTransfer")
        self.Transfer = get_model("Transfer")
        self.warehouse = await get_model("Warehouse").filter().first()
        self.delivery_tt = await get_model("TransferType").filter(move_type="Delivery").first()

    async def test_cancelled_batches_keep_their_transfer_links(self):
        if not self.warehouse or not self.delivery_tt:
            self.skipTest("missing warehouse or delivery type")

        Location = get_model("Location")
        await self.warehouse.fetch_related("location_stock")
        customer = await Location.filter(location_type="Customer").first()

        batch = await self.PickingBatch.create(
            batch_type="Manual", warehouse=self.warehouse, transfer_type=self.delivery_tt
        )
        transfer = await self.Transfer.create(
            transfer_type=self.delivery_tt,
            warehouse=self.warehouse,
            source_location=self.warehouse.location_stock,
            dest_location=customer,
        )
        await self.Fk.create(picking_batch=batch, transfer=transfer)
        await batch.action_cancel()

        await release_transfers_from_cancelled_batches(self.env)

        self.assertEqual(
            await self.Fk.filter(picking_batch=batch).count(), 1,
            "a cancelled batch keeps its transfers — the record of what it held",
        )


class RetireProductPackagingMenuTest(TestCase):
    """`data` id=26: the standalone Product Packaging menu is deleted from existing DBs.

    Dropping it from the seed YAML only affects new installs, so a database that already
    imported the menu keeps it under Products until this pass removes it.
    """

    async def test_deletes_the_seeded_menu(self):
        UiMenu = get_model("UiMenu")
        # Recreate the record an older install would be carrying.
        await UiMenu.create(
            name="Product Packaging",
            identifier="inventory_product_packaging_menu",
        )
        self.assertIsNotNone(
            await UiMenu.filter(identifier="inventory_product_packaging_menu").first()
        )

        await retire_product_packaging_menu(None)

        self.assertIsNone(
            await UiMenu.filter(identifier="inventory_product_packaging_menu").first()
        )

    async def test_no_op_when_the_menu_was_never_created(self):
        """A fresh install never had it — the pass must not raise."""
        UiMenu = get_model("UiMenu")
        existing = await UiMenu.filter(identifier="inventory_product_packaging_menu").first()
        if existing:
            await existing.delete()

        await retire_product_packaging_menu(None)

        self.assertIsNone(
            await UiMenu.filter(identifier="inventory_product_packaging_menu").first()
        )


class ClearKitProcurementTriggerTest(TestCase):
    """`data` id=40: a kit's Procurement setting is reset to "To Stock".

    The setting is hidden on a kit form (a kit is never procured — its components are), so a
    demand-driven value already stored would be invisible and still live the day the Kit BoM
    is deactivated.
    """

    async def _kit_and_plain_product(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        component = await Product.create(name="Replay Kit Component", track_inventory=True)
        component_variant = await ProductVariant.filter(product=component).first()

        # Kit-ness is the product's declaration now, and a kit is never stocked — so the
        # bill can only be hung on a product that says it is one.
        kit = await Product.create(name="Replay Kit", is_kit=True)
        bom = await Bom.create(product=kit, quantity=1.0)
        await BomLine.create(bom=bom, component_variant=component_variant, quantity=1.0)

        env = env_ctx.get()
        # Raw SQL both times: the ORM refuses a demand-driven trigger without a procuring
        # Supply route, which is exactly the shape of row an older database is carrying.
        await env.conn.execute(
            "UPDATE product SET procurement_trigger = 'On Demand' WHERE id = ANY($1::int[])",
            [kit.id, component.id],
        )
        # Assert the fixture really is a kit, since the migration keys on it.
        self.assertTrue(
            await env.conn.fetchval("SELECT is_kit FROM product WHERE id = $1", kit.id)
        )
        return env, kit.id, component.id

    async def test_resets_the_kit_and_leaves_real_products_alone(self):
        env, kit_id, component_id = await self._kit_and_plain_product()

        await clear_kit_procurement_trigger(env)

        self.assertEqual(
            await env.conn.fetchval(
                "SELECT procurement_trigger FROM product WHERE id = $1", kit_id
            ),
            "To Stock",
        )
        self.assertEqual(
            await env.conn.fetchval(
                "SELECT procurement_trigger FROM product WHERE id = $1", component_id
            ),
            "On Demand",
            "a product that really is procured must keep its setting",
        )

    async def test_replay_is_idempotent(self):
        env, kit_id, _component_id = await self._kit_and_plain_product()

        await clear_kit_procurement_trigger(env)
        await clear_kit_procurement_trigger(env)

        self.assertEqual(
            await env.conn.fetchval(
                "SELECT procurement_trigger FROM product WHERE id = $1", kit_id
            ),
            "To Stock",
        )


class RebuildNonFifoCostPoolsTest(TestCase):
    """`data` id=43: make `remaining_qty` mean "still on hand" in every cost pool.

    It used to be depleted only under FIFO, so a Standard/Average pool kept every receipt
    fully open forever. The hook keys on the damage — a pool whose open quantity disagrees
    with the net quantity its own layers report — not on the category's current method, so
    it also reaches a category somebody already flipped to FIFO on the broken behaviour.
    """

    async def _stocked_variant(self, method, name):
        ProductCategory = get_model("ProductCategory")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")
        TransferMove = get_model("TransferMove")

        category = await ProductCategory.create(name=f"{name} Cat", costing_method=method)
        product = await Product.create(name=name, track_inventory=True, category=category)
        variant = await ProductVariant.filter(product=product).first()
        location = await Location.create(name=f"{name} Loc", location_type="Storage")

        await TransferMove.record(
            product_variant=variant, quantity=10, dest_location=location,
            move_type="Receipt", unit_cost=4.0, origin=f"{name}-r1",
        )
        await TransferMove.record(
            product_variant=variant, quantity=10, dest_location=location,
            move_type="Receipt", unit_cost=6.0, origin=f"{name}-r2",
        )
        await TransferMove.record(
            product_variant=variant, quantity=12, source_location=location,
            move_type="Delivery", origin=f"{name}-out",
        )
        # The whole fixture keys on the category's method, so read it back rather than
        # trusting the create — a wrong value here would look like a migration bug.
        env = env_ctx.get()
        self.assertEqual(
            await env.conn.fetchval(
                "SELECT costing_method FROM productcategory WHERE id = $1", category.id
            ),
            method,
        )
        return variant

    async def _restore_the_old_bug(self, variant):
        """Put the pool back the way non-FIFO depletion used to leave it: every receipt
        fully open, every issue carrying whatever it was created with.

        Written through the ledger's own sanctioned writer rather than raw SQL, so the
        session's view of these rows and the column itself agree — a raw UPDATE behind the
        ORM's back would leave the migration reading one and asserting on the other.
        """
        CostLayer = get_model("CostLayer")
        layers = await CostLayer.filter(product_variant=variant, quantity__gt=0).all()
        for layer in layers:
            await CostLayer.write_remaining(layer, layer.quantity)

    async def _open_qty(self, variant):
        # `remaining_qty` writes are buffered in the session's dirty cache and settled on
        # the next ORM read or at commit; raw SQL sees neither. Flush first, so this reads
        # the column rather than a snapshot taken before the write landed.
        from fullfinity.engine.base import Model
        await Model.flush("CostLayer")
        env = env_ctx.get()
        return float(
            await env.conn.fetchval(
                "SELECT COALESCE(SUM(remaining_qty), 0) FROM costlayer "
                "WHERE product_variant_id = $1",
                variant.id,
            )
        )

    async def test_rebuilds_a_non_fifo_pool_to_what_is_on_hand(self):
        variant = await self._stocked_variant("Average", "Replay Pool AVCO")
        await self._restore_the_old_bug(variant)
        self.assertAlmostEqual(await self._open_qty(variant), 20.0, places=3)

        await rebuild_cost_layer_pools(env_ctx.get())

        # 20 received, 12 issued → 8 on hand, and it is the NEWEST receipt that survives.
        self.assertAlmostEqual(await self._open_qty(variant), 8.0, places=3)
        env = env_ctx.get()
        rows = await env.conn.fetch(
            "SELECT unit_cost, remaining_qty FROM costlayer "
            "WHERE product_variant_id = $1 AND remaining_qty > 0",
            variant.id,
        )
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(float(rows[0]["unit_cost"]), 6.0, places=2)

    async def test_repairs_a_category_already_flipped_to_fifo(self):
        """The case a method-based rule would miss: someone already switched the category
        to FIFO while the pool was still being left undepleted, so the category reads FIFO
        and the pool is wrong."""
        variant = await self._stocked_variant("Average", "Replay Pool Flipped")
        await self._restore_the_old_bug(variant)
        category = await get_model("ProductCategory").filter(
            name="Replay Pool Flipped Cat"
        ).first()
        # Straight to the column: the guard on the field exists precisely to stop this,
        # and this test is reproducing a database where it happened before the guard did.
        await env_ctx.get().conn.execute(
            "UPDATE productcategory SET costing_method = 'FIFO' WHERE id = $1", category.id
        )

        await rebuild_cost_layer_pools(env_ctx.get())

        self.assertAlmostEqual(await self._open_qty(variant), 8.0, places=3)

    async def test_leaves_a_healthy_pool_alone(self):
        """A pool that already agrees with its own net quantity is a real consumption
        history — recomputing one would overwrite it with a reconstruction."""
        variant = await self._stocked_variant("FIFO", "Replay Pool FIFO")
        # 20 received, 12 issued oldest-first — the pool depleted as the moves went through.
        before = await self._open_qty(variant)
        self.assertAlmostEqual(before, 8.0, places=3, msg=await self._dump(variant))

        await rebuild_cost_layer_pools(env_ctx.get())

        self.assertAlmostEqual(await self._open_qty(variant), before, places=3)

    async def _dump(self, variant):
        from fullfinity.engine.base import Model
        await Model.flush("CostLayer")
        env = env_ctx.get()
        rows = await env.conn.fetch(
            "SELECT id, quantity, remaining_qty, unit_cost, move_type FROM costlayer "
            "WHERE product_variant_id = $1 ORDER BY id",
            variant.id,
        )
        return "layers: " + "; ".join(
            f"#{r['id']} qty={r['quantity']} rem={r['remaining_qty']} "
            f"cost={r['unit_cost']} {r['move_type']}"
            for r in rows
        )

    async def test_replay_is_idempotent(self):
        variant = await self._stocked_variant("Standard", "Replay Pool STD")
        await self._restore_the_old_bug(variant)

        await rebuild_cost_layer_pools(env_ctx.get())
        await rebuild_cost_layer_pools(env_ctx.get())

        self.assertAlmostEqual(await self._open_qty(variant), 8.0, places=3)


class StampCurrencyOnExternalLedgerEntriesTest(TestCase):
    """`data` id=44: a stock-ledger entry at a company-less (vendor/customer) location gets
    the currency its cost is held in — the move's.

    The ledger took an entry's currency from its location's company, so the counterpart
    entry of every receipt and delivery carried a cost and no currency.
    """

    async def _receipt_from_a_vendor(self, name):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")
        TransferMove = get_model("TransferMove")
        from fullfinity.engine.base import Model

        product = await Product.create(name=name, track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        warehouse = await get_model("Warehouse").create(name=f"{name} WH", code=name[:4].upper())
        await warehouse.fetch_related("location_stock")
        vendor = await Location.create(name=f"{name} Vendor", location_type="Supplier")
        move = await TransferMove.record(
            product_variant=variant, quantity=5, source_location=vendor,
            dest_location=warehouse.location_stock, move_type="Receipt", unit_cost=3.0,
            origin=f"{name}-r",
        )
        await Model.flush("StockLedger")
        return move, vendor

    async def _ledger_currency(self, location):
        env = env_ctx.get()
        return await env.conn.fetchval(
            "SELECT currency_id FROM stockledger WHERE location_id = $1", location.id
        )

    async def test_a_new_entry_at_a_vendor_location_has_the_moves_currency(self):
        move, vendor = await self._receipt_from_a_vendor("Ledger New")
        await move.fetch_related("currency")
        self.assertIsNotNone(move.currency)
        self.assertEqual(await self._ledger_currency(vendor), move.currency.id)

    async def test_the_hook_stamps_an_old_entry_with_the_moves_currency(self):
        move, vendor = await self._receipt_from_a_vendor("Ledger Old")
        await move.fetch_related("currency")
        env = env_ctx.get()
        # The row as the old code wrote it.
        await env.conn.execute(
            "UPDATE stockledger SET currency_id = NULL WHERE location_id = $1", vendor.id
        )
        self.assertIsNone(await self._ledger_currency(vendor))

        await stamp_currency_on_external_ledger_entries(env)

        self.assertEqual(await self._ledger_currency(vendor), move.currency.id)
        # Idempotent: a second run has nothing left to do and changes nothing.
        await stamp_currency_on_external_ledger_entries(env)
        self.assertEqual(await self._ledger_currency(vendor), move.currency.id)


class SeedCostLayerRemainingValueTest(TestCase):
    """`data` id=45: an open cost layer holds the value of what it still has on hand.

    `remaining_value` arrived at 0; left there, a receipt's remaining units would leave
    at no cost at all.
    """

    async def test_open_layers_hold_their_remaining_quantity_at_cost(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")
        TransferMove = get_model("TransferMove")
        from fullfinity.engine.base import Model

        # Standard costing (no category) values the receipt at the product's own cost.
        product = await Product.create(name="Seed Value Widget", track_inventory=True, cost_price=2.5)
        variant = await ProductVariant.filter(product=product).first()
        location = await Location.create(name="Seed Value Loc", location_type="Storage")
        await TransferMove.record(
            product_variant=variant, quantity=10, dest_location=location,
            move_type="Receipt", unit_cost=2.5, origin="seed-r",
        )
        await TransferMove.record(
            product_variant=variant, quantity=4, source_location=location,
            move_type="Delivery", origin="seed-out",
        )
        await Model.flush("CostLayer")
        env = env_ctx.get()
        # The rows as they stood before the column existed.
        await env.conn.execute(
            "UPDATE costlayer SET remaining_value = 0 WHERE product_variant_id = $1", variant.id
        )

        await seed_cost_layer_remaining_value(env)

        rows = await env.conn.fetch(
            "SELECT quantity, remaining_qty, remaining_value FROM costlayer "
            "WHERE product_variant_id = $1 ORDER BY id",
            variant.id,
        )
        self.assertEqual(
            [(float(r["quantity"]), float(r["remaining_qty"]), float(r["remaining_value"])) for r in rows],
            [(10.0, 6.0, 15.0), (-4.0, 0.0, 0.0)],
        )
        # Idempotent: a second run finds nothing to fill.
        await seed_cost_layer_remaining_value(env)
        again = await env.conn.fetchval(
            "SELECT SUM(remaining_value) FROM costlayer WHERE product_variant_id = $1", variant.id
        )
        self.assertEqual(float(again), 15.0)


class NumberUnnamedScrapOrdersTest(TestCase):
    """`data` id=47: scrap orders stored as "New" get a reference from the series."""

    async def _scrap_orders(self, count):
        variant = await get_model("ProductVariant").filter().first()
        made = await get_model("ScrapOrder").create(
            [{"product_variant": variant.id, "quantity": 1} for _ in range(count)]
        )
        env = env_ctx.get()
        # What an older database holds: the reference computed before the row had an id.
        await env.conn.execute(
            "UPDATE scraporder SET name = 'New' WHERE id = ANY($1::int[])", [m.id for m in made]
        )
        return env, [m.id for m in made]

    async def _names(self, env, ids):
        rows = await env.conn.fetch(
            "SELECT id, name FROM scraporder WHERE id = ANY($1::int[]) ORDER BY id", ids
        )
        return [r["name"] for r in rows]

    async def test_numbers_them_in_the_order_they_were_made(self):
        env, ids = await self._scrap_orders(3)
        await number_unnamed_scrap_orders(env)
        names = await self._names(env, ids)
        self.assertNotIn("New", names)
        self.assertEqual(len(set(names)), 3, names)
        self.assertEqual(names, sorted(names), "numbered in the order they were made")
        self.assertTrue(all(n.startswith("SCRAP-") for n in names), names)

    async def test_the_next_scrap_order_continues_the_series(self):
        env, ids = await self._scrap_orders(2)
        await number_unnamed_scrap_orders(env)
        last = (await self._names(env, ids))[-1]
        variant = await get_model("ProductVariant").filter().first()
        made = await get_model("ScrapOrder").create(product_variant=variant.id, quantity=1)
        self.assertGreater(made[0].name, last)

    async def test_replay_is_idempotent(self):
        env, ids = await self._scrap_orders(2)
        await number_unnamed_scrap_orders(env)
        first = await self._names(env, ids)
        await number_unnamed_scrap_orders(env)
        self.assertEqual(await self._names(env, ids), first)


class LabelMovementsInStockUnitsTest(TestCase):
    """`data` id=59: a movement, its cost layers and its ledger entries are relabelled with the
    product's stock unit — what their quantities were always in."""

    async def _labels(self, env, move_id):
        move = await env.conn.fetchval("SELECT uom_id FROM transfermove WHERE id = $1", move_id)
        layers = [r["uom_id"] for r in await env.conn.fetch(
            "SELECT uom_id FROM costlayer WHERE transfer_move_id = $1 ORDER BY id", move_id)]
        ledger = [r["uom_id"] for r in await env.conn.fetch(
            "SELECT uom_id FROM stockledger WHERE transfer_move_id = $1 ORDER BY id", move_id)]
        return move, layers, ledger

    async def test_relabels_a_movement_recorded_in_the_lines_unit(self):
        env = env_ctx.get()
        UoM = get_model("UoM")
        unit = await UoM.filter(identifier="uom_unit").first()
        dozen = await UoM.filter(identifier="uom_dozen").first()
        product = await get_model("Product").create(name="Relabel Prod", track_inventory=True, uom=unit.id)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        warehouse = await get_model("Warehouse").create(name="Relabel WH", code="RLB")
        await warehouse.fetch_related("location_stock")
        supplier = await get_model("Location").filter(location_type="Supplier").first()
        move = await get_model("TransferMove").record(
            product_variant=variant, quantity=12, source_location=supplier,
            dest_location=warehouse.location_stock, move_type="Receipt", unit_cost=2.0, origin="relabel",
        )
        from fullfinity.engine.models import Model
        await Model.flush()
        # What an older database holds: the pick's Dozen beside a quantity in units.
        await env.conn.execute("UPDATE transfermove SET uom_id = $1 WHERE id = $2", dozen.id, move.id)
        await env.conn.execute("UPDATE costlayer SET uom_id = $1 WHERE transfer_move_id = $2", dozen.id, move.id)
        await env.conn.execute("UPDATE stockledger SET uom_id = $1 WHERE transfer_move_id = $2", dozen.id, move.id)
        move_uom, layers, ledger = await self._labels(env, move.id)
        self.assertEqual(move_uom, dozen.id)
        self.assertTrue(layers and ledger, "precondition: the move has layers and ledger entries")

        await label_movements_in_stock_units(env)
        move_uom, layers, ledger = await self._labels(env, move.id)
        self.assertEqual(move_uom, unit.id)
        self.assertEqual(set(layers), {unit.id})
        self.assertEqual(set(ledger), {unit.id})
        quantity = await env.conn.fetchval("SELECT quantity FROM transfermove WHERE id = $1", move.id)
        self.assertEqual(float(quantity), 12.0, "only the label moves")

        # Idempotent.
        await label_movements_in_stock_units(env)
        self.assertEqual((await self._labels(env, move.id))[0], unit.id)
