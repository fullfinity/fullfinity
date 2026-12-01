# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestTransferType(TestCase):
    """Test TransferType model."""

    async def test_create_transfer_type(self):
        """Test creating a transfer type."""
        TransferType = get_model("TransferType")
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company TT")

        warehouse = await Warehouse.create(
            name="Test Warehouse TT",
            code="TEST-WH-TT",
            company=company,
        )

        src = await Location.create(
            name="Supplier",
            location_type="Supplier",
        )

        dest = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        transfer_type = await TransferType.create(
            name="Receipts",
            code="IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dest,
        )

        self.assertIsNotNone(transfer_type.id)
        self.assertEqual(transfer_type.name, "Receipts")
        self.assertEqual(transfer_type.direction, "Inbound")


class TestTransfer(TestCase):
    """Test Transfer model and workflow."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company OP")

        self.src_location = await Location.create(
            name="Supplier Location",
            location_type="Supplier",
        )

        self.dest_location = await Location.create(
            name="Stock Location",
            location_type="Storage",
        )

        self.warehouse = await Warehouse.create(
            name="Test Warehouse",
            code="TEST-WH",
            company=self.company,
        )

        self.transfer_type = await TransferType.create(
            name="Test Receipts",
            code="TEST-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.src_location,
            default_dest_location=self.dest_location,
        )

        self.product = await Product.create(
            name="Test Transfer Product",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def test_create_transfer(self):
        """Test creating a transfer."""
        Transfer = get_model("Transfer")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        self.assertIsNotNone(transfer.id)
        self.assertEqual(transfer.state, "Draft")

    async def test_transfer_workflow_confirm(self):
        """Test confirming a transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        # Receipts go directly to Ready since they don't need stock reservation
        self.assertIn(transfer.state, ["Waiting", "Ready"])

    async def test_transfer_workflow_validate(self):
        """Test validating a transfer creates transfer moves."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        StockLevel = get_model("StockLevel")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()

        # Set done_qty on the created line
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=10)

        await transfer.action_validate()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Done")

        # Check transfer move was created
        moves = await TransferMove.filter(origin=transfer.name).all()
        self.assertNotEmpty(moves)

        # Check stock level was created/updated
        stock_level = await StockLevel.filter(
            product_variant=self.product_variant,
            location=self.dest_location,
        ).first()
        self.assertIsNotNone(stock_level)
        self.assertEqual(stock_level.quantity, 10)

    async def test_transfer_cancel(self):
        """Test cancelling a transfer."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()
        await transfer.action_cancel()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Cancelled")

    async def test_transfer_reset_to_draft(self):
        """Test resetting cancelled transfer to draft."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        transfer = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
        )

        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=10,
        )

        await transfer.action_confirm()
        await transfer.action_cancel()
        await transfer.action_draft()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "Draft")

    async def test_duplicate_copies_demand_and_nothing_else(self):
        """Duplicate gives a fresh draft of the same DEMAND — no execution, no provenance.

        The demand rows are the document: a copy without them is an empty draft, which is
        what Duplicate produced before `plans` opted into cloning. Everything the original
        earned by being executed or by being raised from somewhere — its state, its
        reservations, the chain and source it came from — must not come with it.
        """
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        original = await Transfer.create(
            transfer_type=self.transfer_type,
            warehouse=self.warehouse,
            source_location=self.src_location,
            dest_location=self.dest_location,
            origin="SO-00042",
            procurement_trace={"source": "route_chain"},
        )
        await TransferPlan.create([
            {
                "transfer": original,
                "product_variant": self.product_variant,
                "quantity": 10,
                "description": "ENGRAVED: Happy Birthday Bob",
                "origin_model": "SaleOrderLine",
                "origin_id": 4242,
            },
            {
                "transfer": original,
                "product_variant": self.product_variant,
                "quantity": 4,
            },
        ])

        # Confirm so the original carries real execution state: exploded lines, a
        # reservation flag and a state past Draft.
        await original.action_confirm()
        original = await Transfer.filter(id=original.id).first()
        self.assertNotEqual(original.state, "Draft")
        self.assertNotEmpty(await TransferLine.filter(transfer=original).all())

        copy = await original.clone()
        copy = await Transfer.filter(id=copy.id).prefetch_related("plans", "lines").first()

        # The demand came across, in full.
        self.assertEqual(len(copy.plans), 2)
        self.assertEqual(sorted(p.quantity for p in copy.plans), [4, 10])
        engraved = next(p for p in copy.plans if p.quantity == 10)
        self.assertEqual(engraved.description, "ENGRAVED: Happy Birthday Bob")
        self.assertEqual(engraved.product_variant_id, self.product_variant.id)
        # ...onto the COPY, not shared with the original.
        self.assertEqual({p.transfer_id for p in copy.plans}, {copy.id})

        # Nothing the original earned by being executed.
        self.assertEqual(copy.state, "Draft")
        self.assertEmpty(copy.lines)
        self.assertFalse(copy.is_fully_reserved)
        self.assertIsNone(copy.effective_date)
        self.assertNotEqual(copy.name, original.name)

        # Nor anything claiming it came from the original's source document.
        self.assertFalse(copy.origin)
        self.assertEqual(copy.procurement_trace, {})
        self.assertIsNone(copy.origin_transfer_id)
        self.assertIsNone(copy.backorder_of_id)
        for plan in copy.plans:
            # Blank, not the original's — an uncopied Char lands as "" rather than NULL.
            self.assertFalse(plan.origin_model)
            self.assertFalse(plan.origin_id)

        # The original is untouched — its demand was copied, not moved.
        original = await Transfer.filter(id=original.id).prefetch_related("plans").first()
        self.assertEqual(len(original.plans), 2)
        self.assertEqual(original.origin, "SO-00042")


class TestTransferLine(TestCase):
    """Test TransferLine model."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        company = await Company.create(name="Test Company OL")

        src = await Location.create(
            name="Source",
            location_type="Supplier",
        )

        dest = await Location.create(
            name="Dest",
            location_type="Storage",
        )

        warehouse = await Warehouse.create(
            name="Test Warehouse OL",
            code="TEST-WH-OL",
            company=company,
        )

        transfer_type = await TransferType.create(
            name="Test Template",
            code="TEST-OL",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dest,
        )

        self.transfer = await Transfer.create(
            transfer_type=transfer_type,
            warehouse=warehouse,
            source_location=src,
            dest_location=dest,
        )

        self.product = await Product.create(
            name="Test Product OL",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def test_create_transfer_line(self):
        """Test creating a transfer line."""
        TransferLine = get_model("TransferLine")

        line = await TransferLine.create(
            transfer=self.transfer,
            product_variant=self.product_variant,
            planned_qty=5,
        )

        self.assertIsNotNone(line.id)
        self.assertEqual(line.planned_qty, 5)

    async def test_transfer_line_quantity_validation(self):
        """Test that quantity must be positive."""
        TransferLine = get_model("TransferLine")

        with self.assertRaises(Exception):
            await TransferLine.create(
                transfer=self.transfer,
                product_variant=self.product_variant,
                planned_qty=-5,
            )


class TestTransferLocationGuard(TestCase):
    """A transfer must not confirm into a state whose moves have nowhere to go.

    Locations resolve by fallback (line -> header -> transfer type default), so a
    transfer type with no default destination used to confirm and reserve stock
    happily, then fail at Mark Done inside TransferMove's location validation --
    with the demand lines already readonly and nowhere left to type the location.
    """

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Test Company LG")

        self.bin_a = await Location.create(name="Bin A LG", location_type="Storage")
        self.bin_b = await Location.create(name="Bin B LG", location_type="Storage")
        self.supplier = await Location.create(name="Supplier LG", location_type="Supplier")

        self.warehouse = await Warehouse.create(
            name="Test Warehouse LG",
            code="TEST-WH-LG",
            company=self.company,
        )

        # Deliberately no default_dest_location: the case that produced an
        # unmovable Ready transfer.
        self.internal_type = await TransferType.create(
            name="Test Internal LG",
            code="TEST-INT-LG",
            direction="Internal",
            move_type="Internal",
            warehouse=self.warehouse,
            default_source_location=self.bin_a,
            reservation_policy="None",
        )

        self.product = await Product.create(
            name="Test Product LG",
            track_inventory=True,
            tracking="None",
        )
        self.product_variant = await ProductVariant.filter(product=self.product).first()

    async def _make_transfer(self, **vals):
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        plan_vals = vals.pop("plan_vals", {})
        transfer = await Transfer.create(
            transfer_type=self.internal_type,
            warehouse=self.warehouse,
            source_location=self.bin_a,
            **vals,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=5,
            **plan_vals,
        )
        return transfer

    async def test_new_line_defaults_to_saved_transfer_locations(self):
        """A line created from code starts on the transfer's own locations."""
        TransferPlan = get_model("TransferPlan")

        transfer = await self._make_transfer(dest_location=self.bin_b)
        plan = await TransferPlan.filter(transfer=transfer).first()

        await plan.fetch_related("source_location", "dest_location")
        self.assertEqual(plan.source_location.id, self.bin_a.id)
        self.assertEqual(plan.dest_location.id, self.bin_b.id)

    async def test_new_line_defaults_from_unsaved_form_values(self):
        """The grid posts the open form's values, so an unsaved header still seeds the line."""
        TransferPlan = get_model("TransferPlan")

        # Mirrors what the new-row grid sends: the parent form's values, no id yet.
        plan = await TransferPlan.new(
            {
                "transfer": {
                    "transfer_type": self.internal_type.id,
                    "warehouse": self.warehouse.id,
                    "source_location": self.bin_a.id,
                    "dest_location": self.bin_b.id,
                }
            },
            True,
        )

        self.assertEqual(plan.source_location.id, self.bin_a.id)
        self.assertEqual(plan.dest_location.id, self.bin_b.id)

    async def test_new_line_follows_the_forms_unsaved_change_to_a_saved_transfer(self):
        """A saved transfer whose destination was changed on the form, not saved yet: the
        line added in its grid takes what the form shows, not what is stored. Through the
        UI-effect endpoint, which is how the grid adds a line."""
        from fullfinity.engine.api.api import perform_ui_effect

        class _Request:
            def __init__(self, payload):
                self._payload = payload

            async def json(self):
                return self._payload

        transfer = await self._make_transfer(dest_location=self.bin_b)
        result = await perform_ui_effect(_Request({
            "id": -1,
            "field_name": None,
            "init_mode": True,
            "vals": {"transfer": {
                "id": transfer.id,
                "transfer_type": {"id": self.internal_type.id},
                "warehouse": {"id": self.warehouse.id},
                "source_location": {"id": self.bin_a.id},
                "dest_location": {"id": self.supplier.id},
            }},
            "fields": ["source_location", "dest_location"],
        }), "TransferPlan")

        self.assertEqual(result["source_location"]["id"], self.bin_a.id)
        self.assertEqual(result["dest_location"]["id"], self.supplier.id)

    async def test_explicit_line_location_survives_the_default(self):
        """An override the caller passes is never overwritten by the header value."""
        TransferPlan = get_model("TransferPlan")

        transfer = await self._make_transfer(dest_location=self.bin_b)
        plan = await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=2,
            dest_location=self.supplier,
        )

        await plan.fetch_related("dest_location")
        self.assertEqual(plan.dest_location.id, self.supplier.id)

    async def test_confirm_blocked_without_destination(self):
        """Internal transfer with no destination anywhere is refused at confirm."""
        TransferLine = get_model("TransferLine")

        transfer = await self._make_transfer()

        with self.assertRaises(Exception) as ctx:
            await transfer.action_confirm()

        self.assertIn("Destination Location", str(ctx.exception))
        self.assertEqual(transfer.state, "Draft")
        # Nothing was exploded before the refusal.
        self.assertEmpty(await TransferLine.filter(transfer=transfer).all())

    async def test_confirm_blocked_names_the_missing_side_only(self):
        """The source side is fine here, so only the destination is reported."""
        transfer = await self._make_transfer()

        with self.assertRaises(Exception) as ctx:
            await transfer.action_confirm()

        self.assertNotIn("Source Location", str(ctx.exception))

    async def test_confirm_succeeds_with_header_destination(self):
        """The header value is what the lines inherit."""
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        transfer = await self._make_transfer(dest_location=self.bin_b)
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Draft")

        line = await TransferLine.filter(transfer=transfer).first()
        await line.fetch_related("dest_location")
        self.assertEqual(line.dest_location.id, self.bin_b.id)

    async def test_per_line_destination_satisfies_blank_header(self):
        """A line override is a valid answer -- the header need not carry one."""
        Transfer = get_model("Transfer")

        transfer = await self._make_transfer(plan_vals={"dest_location": self.bin_b})
        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Draft")

    async def test_receipt_needs_no_source(self):
        """Requirements follow the move type: a receipt has no source to demand."""
        TransferType = get_model("TransferType")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")

        receipt_type = await TransferType.create(
            name="Test Receipt LG",
            code="TEST-IN-LG",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_dest_location=self.bin_a,
        )
        transfer = await Transfer.create(
            transfer_type=receipt_type,
            warehouse=self.warehouse,
            dest_location=self.bin_a,
        )
        await TransferPlan.create(
            transfer=transfer,
            product_variant=self.product_variant,
            quantity=5,
        )

        await transfer.action_confirm()

        transfer = await Transfer.filter(id=transfer.id).first()
        self.assertNotEqual(transfer.state, "Draft")

    async def test_validate_blocked_when_destination_cleared_after_confirm(self):
        """The guard runs again at Mark Done, for records confirmed before it existed."""
        TransferLine = get_model("TransferLine")

        transfer = await self._make_transfer(dest_location=self.bin_b)
        await transfer.action_confirm()

        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(done_qty=5, dest_location=None)
        await transfer.update(dest_location=None)

        with self.assertRaises(Exception) as ctx:
            await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        self.assertIn("Destination Location", str(ctx.exception))

    async def test_line_destination_is_editable_after_confirm(self):
        """Per-line put-away: the operator can redirect a line before Mark Done."""
        TransferLine = get_model("TransferLine")
        TransferMove = get_model("TransferMove")
        StockLevel = get_model("StockLevel")

        # Stock to move out of bin A.
        await StockLevel.create(
            product_variant=self.product_variant,
            location=self.bin_a,
            quantity=5,
        )

        transfer = await self._make_transfer(dest_location=self.bin_b)
        await transfer.action_confirm()

        other_bin = await get_model("Location").create(name="Bin C LG", location_type="Storage")
        line = await TransferLine.filter(transfer=transfer).first()
        await line.update(dest_location=other_bin, done_qty=5)

        await transfer.with_ctx(skip_validate_wizard=True).action_validate()

        move = await TransferMove.filter(origin=transfer.name).first()
        await move.fetch_related("location_to")
        self.assertEqual(move.location_to.id, other_bin.id)
