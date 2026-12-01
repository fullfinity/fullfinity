# SPDX-License-Identifier: Apache-2.0
"""
Adjust Quantity Wizard Tests

On-hand is spread over one quant row per (location, lot), so the wizard opens as the
grid of those rows and counts each one. Confirming records an `Adjustment` TransferMove
per changed row (the audited path) — never a direct write to StockLevel.quantity.

The wizard is driven the way the browser drives it: serialize the opened instance, post
the rows back through `Model.new`. That round trip is where an in-memory grid row loses
its relations if anything in the chain drops them.

AdjustQuantityWizard and its lines are transient (no table) — built with `Model.new(...)`,
never `.create()`.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_adjqty
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.context import env_ctx
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.utils import serialize


async def _enable_lots():
    """Turn the lot/serial feature on, as any database holding tracked products has.

    The wizard's lot cells carry `visible_setting: Q(inventory_use_lots=True)`, so a
    tracked product in a database with the feature off would have no lot column — which is
    a contradictory setup, not a case to design for. Tests that assert on the lot column
    put the database in the state that product implies.
    """
    await set_param("inventory_use_lots", "true")
    params_cache.invalidate(env_ctx.get().db_name)


class AdjustQuantityHarness(TestCase):
    """Open / edit / confirm the grid exactly as the client does."""

    async def _new_row(self, payload, **vals):
        """A row the user just added, shaped the way the client posts it for a cell edit:
        the row's own values plus the parent form's values on the back-reference."""
        Line = get_model("AdjustQuantityWizardLine")
        parent = {key: value for key, value in payload.items() if key != "lines"}
        return await Line.new({"wizard": parent, "is_existing": False, **vals})

    async def _open(self, variant=None, ctx=None):
        """The wizard defaults as the client receives them (serialized)."""
        Wizard = get_model("AdjustQuantityWizard")
        instance = await Wizard.new({}, True, ctx=ctx or {"active_id": variant.id})
        return await serialize(instance)

    async def _confirm(self, payload, edits=None, extra_rows=None):
        """Post the grid back with `edits` ({row index: {field: value}}) applied."""
        Wizard = get_model("AdjustQuantityWizard")
        edits = edits or {}
        rows = []
        for index, row in enumerate(payload.get("lines") or []):
            row = dict(row)
            row.update(edits.get(index, {}))
            row["command"] = "E"
            rows.append(row)
        for row in extra_rows or []:
            rows.append({**row, "command": "C"})
        wizard = await Wizard.new({**payload, "lines": rows})
        return await wizard.action_confirm()


class TestAdjustQuantity(AdjustQuantityHarness):
    """An untracked product in one location — the case the grid must keep trivial."""

    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Wizard = get_model("AdjustQuantityWizard")

        # The location the wizard itself resolves — a single-location setup counts into
        # the one place there is, and the user never picks it.
        self.location = await Wizard._get_default_location()
        self.product = await Product.create(
            name="AQ Plain Product",
            default_code="AQ-PLN-001",
            tracking="None",
            track_inventory=True,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

    async def _set_quantity(self, target):
        """Drive the grid to set the variant's single row to `target`."""
        payload = await self._open(self.variant)
        self.assertEqual(len(payload["lines"]), 1, payload["lines"])
        return await self._confirm(payload, {0: {"counted_quantity": target}})

    async def test_adjqty_increase(self):
        """Counting a higher figure records a positive adjustment move."""
        StockLevel = get_model("StockLevel")

        result = await self._set_quantity(7)

        self.assertEqual(result["type"], "close")
        self.assertTrue(result.get("reload"))
        new_qty = await StockLevel.get_quantity(self.variant, self.location)
        self.assertAlmostEqual(new_qty, 7, places=2)

    async def test_adjqty_decrease(self):
        """Counting a lower figure records a negative adjustment move."""
        StockLevel = get_model("StockLevel")

        await self._set_quantity(20)
        await self._set_quantity(5)

        new_qty = await StockLevel.get_quantity(self.variant, self.location)
        self.assertAlmostEqual(new_qty, 5, places=2)

    async def test_adjqty_noop_when_unchanged(self):
        """A grid submitted untouched records no move and does not reload.

        The rows open pre-filled with what's on hand, so this is the ordinary "opened it,
        everything matched, applied anyway" case — it must be inert.
        """
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")

        await self._set_quantity(12)

        before = await TransferMove.filter(product_variant=self.variant).count()
        payload = await self._open(self.variant)
        result = await self._confirm(payload)

        self.assertNotIn("reload", result)
        after = await TransferMove.filter(product_variant=self.variant).count()
        self.assertEqual(before, after)
        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.location), 12, places=2
        )

    async def test_adjqty_untracked_opens_with_one_row(self):
        """The simple case stays simple: one product, one location, one row."""
        await self._set_quantity(3)
        payload = await self._open(self.variant)

        self.assertEqual(len(payload["lines"]), 1, payload["lines"])
        self.assertFalse(payload["is_serial"])
        self.assertFalse(payload["show_lot"])
        self.assertAlmostEqual(payload["lines"][0]["current_quantity"], 3.0, places=2)
        self.assertAlmostEqual(
            payload["lines"][0]["counted_quantity"],
            3.0,
            places=2,
            msg="a row must open counted-as-found so an untouched grid is a no-op",
        )


class TestAdjustQuantitySerialGrid(AdjustQuantityHarness):
    """A serial-tracked product is counted per serial, not as an aggregate.

    The old single-row wizard displayed the location TOTAL (2) while its confirm could
    only ever move one lot — so it rendered a difference it then refused to apply. The
    grid is one row per serial, each a present/absent decision.
    """

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        TransferMove = get_model("TransferMove")

        await _enable_lots()
        self.location = await Location.create(name="AQ Serial Stock", location_type="Storage")
        self.product = await Product.create(
            name="AQ Serial Product",
            default_code="AQ-SRL-001",
            tracking="Serial",
            track_inventory=True,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()

        self.serials = []
        for index in (1, 2):
            lot = await Lot.create(
                name=f"AQ-SN-{index}",
                product=self.product,
                lot_type="Serial",
            )
            self.serials.append(lot)
            await TransferMove.record(
                product_variant=self.variant,
                quantity=1,
                dest_location=self.location,
                move_type="Adjustment",
                lot=lot,
                origin="Test fixture",
                allow_negative=True,
            )

    def _row_for(self, payload, lot):
        for index, row in enumerate(payload["lines"]):
            row_lot = row.get("lot")
            lot_id = row_lot.get("id") if isinstance(row_lot, dict) else row_lot
            if lot_id == lot.id:
                return index, row
        self.fail(f"no grid row for {lot.name}: {payload['lines']}")

    async def test_adjqty_grid_lists_one_row_per_serial(self):
        """Two serials on hand open as two rows, each holding its own unit."""
        payload = await self._open(self.variant)

        self.assertEqual(len(payload["lines"]), 2, payload["lines"])
        self.assertTrue(payload["is_serial"], "the grid must switch to present/absent")
        self.assertTrue(all(row["is_serial"] for row in payload["lines"]))
        self.assertTrue(all(row["in_stock"] for row in payload["lines"]))
        for row in payload["lines"]:
            self.assertAlmostEqual(row["current_quantity"], 1.0, places=2)

    async def test_adjqty_only_rows_you_added_are_yours_to_remove(self):
        """`is_added` separates "the user put this here" from "a quant backs this".

        The grid's delete rule keys on it, so everything the wizard opened with stays put —
        including the scaffold row a product with no stock opens on, which is backed by no
        quant but is still not the user's row to drop.
        """
        Line = get_model("AdjustQuantityWizardLine")
        payload = await self._open(self.variant)
        parent = {key: value for key, value in payload.items() if key != "lines"}

        for row in payload["lines"]:
            self.assertFalse(
                row["is_added"], "a row the wizard seeded is not the user's to delete"
            )

        added = await Line.new({"wizard": parent}, True)
        self.assertTrue(added.is_added, "a row the client creates is the user's to delete")

    async def test_adjqty_new_row_inherits_how_it_is_counted(self):
        """A row the user adds arrives carrying only its parent, and must still know it
        counts a serial of THIS product.

        Without that it opens with no lot picker (nothing to name the found unit with),
        an unfiltered one if it had it, and a quantity box where a toggle belongs — which
        is what the mobile row form showed before it had these.
        """
        Line = get_model("AdjustQuantityWizardLine")
        payload = await self._open(self.variant)
        parent = {key: value for key, value in payload.items() if key != "lines"}

        row = await Line.new({"wizard": parent}, True)

        self.assertTrue(row.is_serial, "a serial product's new row is counted by toggle")
        self.assertTrue(row.show_lot, "a tracked product's new row must offer the lot")
        self.assertIsNotNone(row.product, "the lot picker filters on the row's product")
        self.assertEqual(row.product.id, self.product.id)

    async def test_adjqty_untick_one_serial_leaves_the_other(self):
        """Clearing one serial's toggle moves only that serial."""
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.serials[0])

        await self._confirm(payload, {index: {"in_stock": False}})

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location, self.serials[0])),
            0.0,
            places=2,
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location, self.serials[1])),
            1.0,
            places=2,
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location)), 1.0, places=2
        )

    async def test_adjqty_untick_serial_ignores_stale_quantity(self):
        """The toggle decides a serial row — a leftover quantity cell cannot override it.

        The client mirrors the toggle into the quantity via a UI effect, but that round
        trip is not guaranteed to have happened. If the server read the stale `1` it would
        silently apply the untick as "no change".
        """
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.serials[0])

        await self._confirm(payload, {index: {"in_stock": False, "counted_quantity": 1.0}})

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location, self.serials[0])),
            0.0,
            places=2,
        )

    async def test_adjqty_clearing_every_serial_zeroes_the_product(self):
        """The screenshot case: on hand 2, counted none — and now it applies."""
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)

        result = await self._confirm(
            payload, {index: {"in_stock": False} for index in range(len(payload["lines"]))}
        )

        self.assertTrue(result.get("reload"))
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location)), 0.0, places=2
        )

    async def test_adjqty_serial_quantity_other_than_one_is_refused(self):
        """A serial is one unit — a typed 3 is rejected, not silently clamped."""
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.serials[0])

        with self.assertRaises(UserError):
            await self._confirm(payload, {index: {"counted_quantity": 3.0, "is_serial": False}})

    async def test_adjqty_spent_serials_stay_out_of_the_grid(self):
        """A quant row outlives its stock; the grid shows what's on hand, not history."""
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.serials[0])
        await self._confirm(payload, {index: {"in_stock": False}})

        payload = await self._open(self.variant)

        self.assertEqual(len(payload["lines"]), 1, payload["lines"])
        self._row_for(payload, self.serials[1])

    async def test_adjqty_added_row_puts_an_unrecorded_serial_on_hand(self):
        """Stock that's physically there but not in the books is added as a row."""
        StockLevel = get_model("StockLevel")
        Lot = get_model("Lot")
        found = await Lot.create(
            name="AQ-SN-FOUND", product=self.product, lot_type="Serial",
        )
        payload = await self._open(self.variant)

        await self._confirm(
            payload,
            extra_rows=[
                {
                    "location": self.location.id,
                    "lot": found.id,
                    "is_serial": True,
                    "is_existing": False,
                    "current_quantity": 0.0,
                    "counted_quantity": 1.0,
                    "in_stock": True,
                    "difference": 1.0,
                }
            ],
        )

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location, found)),
            1.0,
            places=2,
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location)), 3.0, places=2
        )

    async def test_adjqty_same_lot_twice_is_refused(self):
        """Two rows for one quant would each measure against the same books and the
        second would undo the first — reject instead of applying an arbitrary one."""
        payload = await self._open(self.variant)

        with self.assertRaises(UserError):
            await self._confirm(
                payload,
                extra_rows=[
                    {
                        "location": self.location.id,
                        "lot": self.serials[0].id,
                        "is_serial": True,
                        "is_existing": False,
                        "current_quantity": 0.0,
                        "counted_quantity": 1.0,
                        "in_stock": True,
                        "difference": 0.0,
                    }
                ],
            )

    async def test_adjqty_tracked_row_without_a_lot_is_refused(self):
        """Tracked stock has to say which unit it is."""
        payload = await self._open(self.variant)

        with self.assertRaises(UserError):
            await self._confirm(
                payload,
                extra_rows=[
                    {
                        "location": self.location.id,
                        "lot": None,
                        "is_serial": False,
                        "is_existing": False,
                        "current_quantity": 0.0,
                        "counted_quantity": 4.0,
                        "in_stock": False,
                        "difference": 4.0,
                    }
                ],
            )

    async def test_adjqty_bad_row_records_nothing(self):
        """A grid that fails validation must leave the books completely untouched —
        including the rows that were fine."""
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.serials[0])

        with self.assertRaises(UserError):
            await self._confirm(
                payload,
                {index: {"in_stock": False}},
                extra_rows=[
                    {
                        "location": self.location.id,
                        "lot": None,
                        "is_serial": False,
                        "is_existing": False,
                        "current_quantity": 0.0,
                        "counted_quantity": 1.0,
                        "in_stock": False,
                        "difference": 1.0,
                    }
                ],
            )

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.location)),
            2.0,
            places=2,
            msg="the valid row must not have been applied before the invalid one failed",
        )


class TestAdjustQuantityMultiLocation(AdjustQuantityHarness):
    """A product in two bins is two rows — counting one leaves the other alone."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferMove = get_model("TransferMove")

        self.bin_a = await Location.create(name="AQ Bin A", location_type="Storage")
        self.bin_b = await Location.create(name="AQ Bin B", location_type="Storage")
        self.product = await Product.create(
            name="AQ Multi Location Product",
            default_code="AQ-ML-001",
            tracking="None",
            track_inventory=True,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        for location, quantity in ((self.bin_a, 4), (self.bin_b, 6)):
            await TransferMove.record(
                product_variant=self.variant,
                quantity=quantity,
                dest_location=location,
                move_type="Adjustment",
                origin="Test fixture",
                allow_negative=True,
            )

    def _row_for(self, payload, location):
        for index, row in enumerate(payload["lines"]):
            row_location = row.get("location")
            location_id = (
                row_location.get("id") if isinstance(row_location, dict) else row_location
            )
            if location_id == location.id:
                return index, row
        self.fail(f"no grid row for {location.name}: {payload['lines']}")

    async def test_adjqty_grid_lists_every_location(self):
        payload = await self._open(self.variant)

        self.assertEqual(len(payload["lines"]), 2, payload["lines"])
        _index, row_a = self._row_for(payload, self.bin_a)
        _index, row_b = self._row_for(payload, self.bin_b)
        self.assertAlmostEqual(row_a["current_quantity"], 4.0, places=2)
        self.assertAlmostEqual(row_b["current_quantity"], 6.0, places=2)

    async def test_adjqty_counting_one_bin_leaves_the_other(self):
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)
        index, _row = self._row_for(payload, self.bin_a)

        await self._confirm(payload, {index: {"counted_quantity": 1.0}})

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_a)), 1.0, places=2
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_b)), 6.0, places=2
        )

    async def test_adjqty_added_row_reads_the_books_at_its_key(self):
        """A row added for a location that already holds stock shows THAT stock.

        Assuming zero would print a difference the confirm — which always re-reads the
        books — would not apply. The grid must never show a number Apply disagrees with.
        """
        payload = await self._open(self.variant)
        row = await self._new_row(payload, location=self.bin_b.id)

        await row.apply_location()

        self.assertAlmostEqual(
            float(row.current_quantity or 0.0),
            6.0,
            places=2,
            msg="the added row must read bin B's real on-hand, not 0",
        )
        self.assertAlmostEqual(float(row.difference or 0.0), -6.0, places=2)

    async def test_adjqty_added_row_for_a_selected_subset_adjusts_correctly(self):
        """Opened on ONE selected quant, a row added for the other bin still lands right.

        The grid holds only what was selected, so the second bin is not there to collide
        with — the confirm measures it against the books like any other row.
        """
        StockLevel = get_model("StockLevel")
        selected = await StockLevel.filter(
            product_variant=self.variant, location=self.bin_a
        ).all()
        action = await StockLevel.action_adjust_quantity(selected)
        payload = await self._open(ctx=action["ctx"])
        self.assertEqual(len(payload["lines"]), 1, payload["lines"])

        await self._confirm(
            payload,
            extra_rows=[
                {
                    "location": self.bin_b.id,
                    "lot": None,
                    "is_serial": False,
                    "is_existing": False,
                    "current_quantity": 6.0,
                    "counted_quantity": 1.0,
                    "in_stock": False,
                    "difference": -5.0,
                }
            ],
        )

        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_a)), 4.0, places=2
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_b)), 1.0, places=2
        )

    async def test_adjqty_added_row_duplicating_a_grid_row_is_refused(self):
        """The books row for bin B is already in the grid — a second one for it would
        measure against the same stock and the two would fight."""
        payload = await self._open(self.variant)

        with self.assertRaises(UserError):
            await self._confirm(
                payload,
                extra_rows=[
                    {
                        "location": self.bin_b.id,
                        "lot": None,
                        "is_serial": False,
                        "is_existing": False,
                        "current_quantity": 0.0,
                        "counted_quantity": 3.0,
                        "in_stock": False,
                        "difference": 3.0,
                    }
                ],
            )

    async def test_adjqty_each_row_carries_its_own_reason(self):
        """Two bins, two findings: each move is stamped with its own row's reason, and a
        row naming none records a plain manual adjustment."""
        Reason = get_model("StockAdjustmentReason")
        TransferMove = get_model("TransferMove")
        damaged = await Reason.create(name="AQ Damaged", code="aq_damaged")

        payload = await self._open(self.variant)
        index_a, _row = self._row_for(payload, self.bin_a)
        index_b, _row = self._row_for(payload, self.bin_b)

        await self._confirm(
            payload,
            {
                index_a: {"counted_quantity": 1.0, "reason": damaged.id},
                index_b: {"counted_quantity": 2.0},
            },
        )

        # Oldest first, so the fixture's own seeding moves are overwritten by the ones
        # this confirm just recorded.
        moves = (
            await TransferMove.filter(product_variant=self.variant, move_type="Adjustment")
            .prefetch_related("location_from", "location_to")
            .order_by("id ASC")
            .all()
        )
        origins = {}
        for move in moves:
            location = move.location_from or move.location_to
            if location:
                origins[location.id] = move.origin
        self.assertEqual(origins.get(self.bin_a.id), "AQ Damaged")
        self.assertEqual(
            origins.get(self.bin_b.id),
            "Manual Adjustment",
            "a row with no reason of its own records a plain manual adjustment",
        )

    async def test_adjqty_reason_can_be_renamed_archived_and_deleted(self):
        """Reasons are user-maintained (Inventory Setup), so retiring one must never touch
        stock history: the move keeps the name it was recorded with."""
        Reason = get_model("StockAdjustmentReason")
        TransferMove = get_model("TransferMove")
        reason = await Reason.create(name="AQ Water Damage", code="aq_water")

        payload = await self._open(self.variant)
        index_a, _row = self._row_for(payload, self.bin_a)
        await self._confirm(payload, {index_a: {"counted_quantity": 1.0, "reason": reason.id}})

        move = await TransferMove.filter(
            product_variant=self.variant, move_type="Adjustment", origin="AQ Water Damage"
        ).first()
        self.assertIsNotNone(move, "the adjustment move records the reason's name")

        await reason.update(name="AQ Flooded")
        await reason.update(active=False)
        self.assertIsNone(await Reason.filter(id=reason.id).first())
        await Reason.filter(id=reason.id).include_archived().delete()

        move = await TransferMove.filter(id=move.id).first()
        self.assertIsNotNone(move)
        self.assertEqual(move.origin, "AQ Water Damage")

    async def test_adjqty_both_bins_adjust_in_one_apply(self):
        """The point of the grid: several rows, one Apply."""
        StockLevel = get_model("StockLevel")
        payload = await self._open(self.variant)
        index_a, _row = self._row_for(payload, self.bin_a)
        index_b, _row = self._row_for(payload, self.bin_b)

        result = await self._confirm(
            payload,
            {index_a: {"counted_quantity": 9.0}, index_b: {"counted_quantity": 2.0}},
        )

        self.assertTrue(result.get("reload"))
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_a)), 9.0, places=2
        )
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variant, self.bin_b)), 2.0, places=2
        )


class TestAdjustFromStockLevels(AdjustQuantityHarness):
    """The Stock Levels list is the browse surface; it hands its selection to the grid."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        TransferMove = get_model("TransferMove")

        self.location = await Location.create(name="AQ Select Stock", location_type="Storage")
        self.variants = []
        for index in (1, 2):
            product = await Product.create(
                name=f"AQ Select Product {index}",
                default_code=f"AQ-SEL-{index}",
                tracking="None",
                track_inventory=True,
            )
            variant = await ProductVariant.filter(product=product).first()
            self.variants.append(variant)
            await TransferMove.record(
                product_variant=variant,
                quantity=5,
                dest_location=self.location,
                move_type="Adjustment",
                origin="Test fixture",
                allow_negative=True,
            )

    async def _quants(self, variant):
        StockLevel = get_model("StockLevel")
        return await StockLevel.filter(product_variant=variant, location=self.location).all()

    async def test_adjqty_selection_opens_the_wizard_on_those_quants(self):
        StockLevel = get_model("StockLevel")
        quants = await self._quants(self.variants[0])
        self.assertTrue(quants)

        action = await StockLevel.action_adjust_quantity(quants)

        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "AdjustQuantityWizard")
        self.assertEqual(action["ctx"]["quant_ids"], [q.id for q in quants])
        self.assertEqual(action["ctx"]["default_product_variant"], self.variants[0].id)

    async def test_adjqty_selection_grid_holds_the_selected_rows(self):
        StockLevel = get_model("StockLevel")
        quants = await self._quants(self.variants[0])
        action = await StockLevel.action_adjust_quantity(quants)

        payload = await self._open(ctx=action["ctx"])

        self.assertEqual(len(payload["lines"]), len(quants))
        self.assertAlmostEqual(payload["lines"][0]["current_quantity"], 5.0, places=2)

        await self._confirm(payload, {0: {"counted_quantity": 2.0}})
        self.assertAlmostEqual(
            float(await StockLevel.get_quantity(self.variants[0], self.location)), 2.0, places=2
        )

    async def test_adjqty_selection_across_products_is_refused(self):
        """One wizard is one product — a mixed selection has no shared on-hand to count."""
        StockLevel = get_model("StockLevel")
        quants = (await self._quants(self.variants[0])) + (await self._quants(self.variants[1]))

        with self.assertRaises(UserError):
            await StockLevel.action_adjust_quantity(quants)

    async def test_adjqty_row_action_gate_reads_fetched_fields(self):
        """The row action is offered per row, and its rule must have the data to decide.

        `Adjust Quantity` is an `inlineButton` gated on `location_type`/`owner`/`package`.
        A per-row rule reads the row the list FETCHED, and a list fetches what its columns
        declare — none of those three is a column, so the view carries them as hidden
        fields. Drop them and every condition reads null: the rule then passes vacuously
        and the action reappears on the rows it refuses (a customer/supplier counterpart,
        consignment, a package). This pins the view and the fetch together.
        """
        from fullfinity.engine.api.api import fetch_model_data, get_registry

        UiView = get_model("UiView")
        view = await UiView.filter(identifier="stock_level_list_view").first()
        content = (view.arch or [{}])[0].get("content") or []
        declared = {node.get("name") for node in content if node.get("type") == "field"}
        for name in ("location_type", "owner", "package"):
            self.assertIn(name, declared, f"the row action's rule reads {name} — it must be fetched")

        # The row the action refuses: a booking counterpart, not a place goods rest. Moved
        # there as an Internal move because a Delivery deliberately books stock OUT without
        # raising the counterpart's level — this test needs the quant row itself, which is
        # what the list shows and what the rule has to recognise.
        Location = get_model("Location")
        TransferMove = get_model("TransferMove")
        customers = await Location.create(name="AQ Select Customers", location_type="Customer")
        await TransferMove.record(
            product_variant=self.variants[0],
            quantity=1,
            source_location=self.location,
            dest_location=customers,
            move_type="Internal",
            origin="Test fixture",
        )

        rows, _count = await fetch_model_data(
            "StockLevel",
            filter_str=f"Q(product_variant={self.variants[0].id})",
            fields=sorted(declared) + ["id"],
            model_registry=get_registry("StockLevel"),
        )
        by_type = {row.get("location_type") for row in rows}
        self.assertIn("Storage", by_type)
        self.assertIn("Customer", by_type, "a related Selection must serialize onto the row")
        for row in rows:
            self.assertIn("owner", row)
            self.assertIn("package", row)


class TestSerialSinglePlaceInvariant(AdjustQuantityHarness):
    """A serial number is one physical unit, so it is on hand in at most one place.

    The per-quant guard only ever saw the row it was changing, which caught "quantity 2
    in one bin" but not "quantity 1 in two bins" — so an adjustment could put a serial
    into a second location while it was still recorded in the first, and the product then
    showed two units that did not exist. Re-introducing a serial that has genuinely left
    stock stays allowed: that is a real correction (goods came back outside the return
    flow, the wrong unit was scanned out), and blocking it would only push operators into
    inventing new serial numbers.
    """

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")

        self.bin_a = await Location.create(name="SP Bin A", location_type="Storage")
        self.bin_b = await Location.create(name="SP Bin B", location_type="Storage")
        self.product = await Product.create(
            name="SP Serial Product", default_code="SP-SRL-001",
            tracking="Serial", track_inventory=True,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.serial = await Lot.create(
            name="SP-SN-1", product=self.product, lot_type="Serial",
        )

    async def _set_on_hand(self, location, in_stock):
        """Count the serial in/out at `location`, adding the row if it isn't on hand."""
        payload = await self._open(self.variant)
        for index, row in enumerate(payload["lines"]):
            row_location = row.get("location")
            location_id = (
                row_location.get("id") if isinstance(row_location, dict) else row_location
            )
            row_lot = row.get("lot")
            lot_id = row_lot.get("id") if isinstance(row_lot, dict) else row_lot
            if location_id == location.id and lot_id == self.serial.id:
                return await self._confirm(payload, {index: {"in_stock": in_stock}})
        return await self._confirm(
            payload,
            extra_rows=[
                {
                    "location": location.id,
                    "lot": self.serial.id,
                    "is_serial": True,
                    "is_existing": False,
                    "current_quantity": 0.0,
                    "counted_quantity": 1.0 if in_stock else 0.0,
                    "in_stock": in_stock,
                    "difference": 0.0,
                }
            ],
        )

    async def test_serial_cannot_be_on_hand_in_two_locations(self):
        StockLevel = get_model("StockLevel")
        if not self.variant:
            self.skipTest("no variant fixture")

        await self._set_on_hand(self.bin_a, True)
        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_a, self.serial), 1.0, places=2
        )

        with self.assertRaises(UserError):
            await self._set_on_hand(self.bin_b, True)

        # The refusal leaves the books untouched — one unit, still in bin A.
        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_b, self.serial), 0.0, places=2
        )
        total = await StockLevel.filter(lot=self.serial).sum("quantity") or 0
        self.assertAlmostEqual(float(total), 1.0, places=2)

    async def test_serial_moves_between_locations_normally(self):
        """Zeroing the old location first is all it takes — the unit relocates."""
        StockLevel = get_model("StockLevel")
        if not self.variant:
            self.skipTest("no variant fixture")

        await self._set_on_hand(self.bin_a, True)
        await self._set_on_hand(self.bin_a, False)
        await self._set_on_hand(self.bin_b, True)

        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_b, self.serial), 1.0, places=2
        )
        total = await StockLevel.filter(lot=self.serial).sum("quantity") or 0
        self.assertAlmostEqual(float(total), 1.0, places=2)

    async def test_consumed_serial_can_be_put_back_on_hand(self):
        """A serial that has left stock may be re-introduced — a real correction."""
        StockLevel = get_model("StockLevel")
        if not self.variant:
            self.skipTest("no variant fixture")

        await self._set_on_hand(self.bin_a, True)
        await self._set_on_hand(self.bin_a, False)
        await self._set_on_hand(self.bin_a, True)

        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_a, self.serial), 1.0, places=2
        )

    async def test_internal_transfer_of_a_serial_is_not_blocked(self):
        """A real move decrements its source before crediting its destination, so the
        guard must never fire on an ordinary picking."""
        StockLevel = get_model("StockLevel")
        TransferMove = get_model("TransferMove")
        if not self.variant:
            self.skipTest("no variant fixture")

        await self._set_on_hand(self.bin_a, True)
        await TransferMove.record(
            product_variant=self.variant,
            quantity=1,
            source_location=self.bin_a,
            dest_location=self.bin_b,
            move_type="Internal",
            lot=self.serial,
            origin="Test internal move",
        )

        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_a, self.serial), 0.0, places=2
        )
        self.assertAlmostEqual(
            await StockLevel.get_quantity(self.variant, self.bin_b, self.serial), 1.0, places=2
        )
