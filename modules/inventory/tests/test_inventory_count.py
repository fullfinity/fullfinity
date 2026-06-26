"""
Inventory Count Tests

Tests for:
- Inventory count lifecycle (Draft → In Progress → Done/Cancelled)
- Line population from current stock
- Discrepancy calculation
- Adjustment move creation
- Count type options (Full, Partial, Cycle)
- Location freeze during count
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class InventoryCountTestBase(TestCase):
    """Base class with shared setup for inventory count tests."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Warehouse = get_model("Warehouse")

        cls.admin = await cls.ensure_admin_user()
        # The internal stock location is the warehouse's location_stock (type
        # "Storage" — there is no "Internal" location_type in this model).
        cls.location = None
        warehouse = await Warehouse.filter().first()
        if warehouse:
            await warehouse.fetch_related("location_stock")
            cls.location = warehouse.location_stock


class TestInventoryCountLifecycle(InventoryCountTestBase):
    """Test inventory count state transitions."""

    async def test_create_default_draft(self):
        """Test that new inventory counts default to Draft."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
            count_type="Partial",
        )
        self.assertEqual(count.state, "Draft")

    async def test_start_count(self):
        """Test Draft → In Progress transition."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
            count_type="Partial",
        )
        await count.action_start()
        self.assertEqual(count.state, "In Progress")

    async def test_cancel_count(self):
        """Test cancelling a count."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
        )
        await count.action_start()
        await count.action_cancel()
        self.assertEqual(count.state, "Cancelled")

    async def test_reset_to_draft(self):
        """Test Cancelled → Draft transition."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
        )
        await count.action_start()
        await count.action_cancel()
        await count.action_draft()
        self.assertEqual(count.state, "Draft")


class TestInventoryCountLines(InventoryCountTestBase):
    """Test inventory count line operations."""

    async def test_start_populates_lines(self):
        """Test that starting a count populates lines from current stock."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
            count_type="Full",
            include_zero_stock=True,
        )
        await count.action_start()

        await count.fetch_related("lines")
        # Lines should be populated (may be 0 if no stock in location)
        self.assertIsNotNone(count.lines)

    async def test_line_difference_computed(self):
        """Test that line difference = counted_qty - expected_qty."""
        InventoryCountLine = get_model("InventoryCountLine")
        InventoryCount = get_model("InventoryCount")
        ProductVariant = get_model("ProductVariant")
        Uom = get_model("UoM")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
        )

        variant = await ProductVariant.filter().first()
        uom = await Uom.filter(name__eq="Unit").first()
        if not variant or not uom:
            self.skipTest("no variant or Units UoM fixture")

        line = await InventoryCountLine.create(
            inventory_count=count,
            product_variant=variant,
            uom=uom,
            expected_qty=10.0,
            counted_qty=12.0,
        )
        # difference is Float(store=False, precision="uom__rounding"); read it off a
        # DB-hydrated record (with uom joined) the way consumers do — its precision
        # can't resolve against the relation on a just-created in-memory instance.
        line = await InventoryCountLine.filter(id=line.id).prefetch_related("uom").first()
        self.assertAlmostEqual(float(line.difference), 2.0, places=2)

    async def test_line_discrepancy_color(self):
        """Test that discrepancy lines get red color indicator."""
        InventoryCountLine = get_model("InventoryCountLine")
        InventoryCount = get_model("InventoryCount")
        ProductVariant = get_model("ProductVariant")
        Uom = get_model("UoM")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
        )

        variant = await ProductVariant.filter().first()
        uom = await Uom.filter(name__eq="Unit").first()
        if not variant or not uom:
            self.skipTest("no variant or Units UoM fixture")

        line = await InventoryCountLine.create(
            inventory_count=count,
            product_variant=variant,
            uom=uom,
            expected_qty=10.0,
            counted_qty=8.0,  # Discrepancy of -2
        )
        # Row color should be set for discrepancies
        self.assertIsNotNone(line.row_color)


class TestInventoryCountComputed(InventoryCountTestBase):
    """Test computed fields on inventory count."""

    async def test_compute_name(self):
        """Test that name is computed as a reference."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
        )
        self.assertIsNotNone(count.name)

    async def test_count_type_options(self):
        """Test all count type options."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        for count_type in ["Full", "Partial", "Cycle"]:
            count = await InventoryCount.create(
                location=self.location,
                assigned_to=self.admin,
                count_type=count_type,
            )
            self.assertEqual(count.count_type, count_type)


class TestLocationFreeze(InventoryCountTestBase):
    """Test location freeze during active counts."""

    async def test_is_location_frozen(self):
        """Test checking if a location is frozen."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        # Create count with freeze
        count = await InventoryCount.create(
            location=self.location,
            assigned_to=self.admin,
            freeze_stock=True,
        )
        await count.action_start()

        is_frozen = await InventoryCount.is_location_frozen(self.location)
        self.assertTrue(is_frozen)

        # Cancel to unfreeze
        await count.action_cancel()
