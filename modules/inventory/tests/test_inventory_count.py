# SPDX-License-Identifier: Apache-2.0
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
from fullfinity.engine.base import get_model, UserError, FullfinityError
from fullfinity.engine.context import env_ctx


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
            name="Create Default Draft",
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
            name="Start Count",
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
            name="Cancel Count",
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
            name="Reset To Draft",
            location=self.location,
            assigned_to=self.admin,
        )
        await count.action_start()
        await count.action_cancel()
        await count.action_draft()
        self.assertEqual(count.state, "Draft")


class TestInventoryCountFreeze(InventoryCountTestBase):
    """Once a count leaves Draft it is frozen via `_controlled_edits`, but its own
    workflow transitions must still work. `action_draft`/`action_validate` don't only
    flip `state` — they also stamp `start_date`/`end_date` — so those timestamps have
    to be excluded too, or the transition rejects itself on an already-frozen record.

    The freeze is bypassed under `elevate()`, and every test method runs inside the
    harness's ambient `elevate()`; `act_as_role` turns it off so the check fires exactly
    as it does for a real (non-elevated) API call.
    """

    async def test_reset_to_draft_while_frozen(self):
        """Regression: a Cancelled count must reopen to Draft as a real user.

        Before the fix, `action_draft` writing `start_date`/`end_date` (not excluded)
        was rejected by `_controlled_edits` with "This record cannot be modified".
        """
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            name="Reset To Draft While Frozen", location=self.location, assigned_to=self.admin
        )
        await count.action_start()
        await count.action_cancel()
        self.assertEqual(count.state, "Cancelled")

        async with self.act_as_role("inventory_manager_group"):
            type(self).env.active_company_ids = [count.company_id]
            await count.action_draft()

        self.assertEqual(count.state, "Draft")
        self.assertIsNone(count.start_date)
        self.assertIsNone(count.end_date)

    async def test_non_workflow_field_still_frozen(self):
        """The freeze still bites: a plain field edit on a non-Draft count is rejected."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            name="Non Workflow Field Still Frozen", location=self.location, assigned_to=self.admin
        )
        await count.action_start()
        await count.action_cancel()

        raised = None
        async with self.act_as_role("inventory_manager_group"):
            type(self).env.active_company_ids = [count.company_id]
            try:
                await InventoryCount.update([count], name="Tampered")
            except FullfinityError as e:
                raised = e
        self.assertIsNotNone(raised, "expected the frozen count to reject a plain field edit")
        self.assertIn("cannot be modified", str(raised))


class TestInventoryCountLines(InventoryCountTestBase):
    """Test inventory count line operations."""

    async def test_start_populates_lines(self):
        """Test that starting a count populates lines from current stock."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            name="Start Populates Lines",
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
            name="Line Difference Computed",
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
            name="Line Discrepancy Color",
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

    async def test_editable_name(self):
        """Test that the name is a plain editable reference the user sets."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        count = await InventoryCount.create(
            name="Q3 Warehouse A Cycle Count",
            location=self.location,
            assigned_to=self.admin,
        )
        self.assertEqual(count.name, "Q3 Warehouse A Cycle Count")

    async def test_count_type_options(self):
        """Test all count type options."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        for count_type in ["Full", "Partial", "Cycle"]:
            count = await InventoryCount.create(
                name="Count Type Options",
                location=self.location,
                assigned_to=self.admin,
                count_type=count_type,
            )
            self.assertEqual(count.count_type, count_type)


class TestInventoryCountFilters(InventoryCountTestBase):
    """Test category/product filtering and default-to-current-stock seeding."""

    async def setUp(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductCategory = get_model("ProductCategory")
        TransferMove = get_model("TransferMove")

        self.stock_location = await Location.create(
            name="IC Filter Stock",
            location_type="Storage",
        )
        self.category = await ProductCategory.create(name="IC Filter Category")
        self.product = await Product.create(
            name="IC Filter Product",
            track_inventory=True,
            category=self.category,
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        # Seed 7 on hand at the count location so a populated line has stock.
        await TransferMove.record(
            product_variant=self.variant,
            quantity=7,
            dest_location=self.stock_location,
            move_type="Receipt",
            origin="TEST",
        )

    async def _line_for_variant(self, count):
        InventoryCountLine = get_model("InventoryCountLine")
        return (
            await InventoryCountLine.filter(inventory_count=count, product_variant=self.variant)
            .prefetch_related("uom")
            .first()
        )

    async def test_out_of_company_m2m_member_is_withheld_and_company_named(self):
        """An M2M member owned by an unselected company is WITHHELD, and the field names
        the company that owns it.

        Collections deliberately differ from single references here. A `ManyToOne` renders
        the hidden record as a "🔒 <Company>" pill because there is one label slot to lock.
        A collection has none, so a pill would have to be a synthesized ROW — which would
        disclose how many records the other company has (its business volume) and would be
        rendered through whatever column widgets the view declares (a `Monetary` column
        showing 0.00 reads as a real, zero-valued record). Instead the member is dropped and
        `_restricted_relations` reports only the owning company NAME, so an incomplete
        collection is still distinguishable from an empty one.

        This test previously asserted the single-reference behavior — a pill in the member
        list — which the framework has never produced for a collection. The contract is
        pinned centrally in core's test_restricted_relations.py.
        """
        Company = get_model("Company")
        Currency = get_model("Currency")
        Product = get_model("Product")
        InventoryCount = get_model("InventoryCount")

        env = env_ctx.get()
        company_a = await Company.filter().order_by("id ASC").first()
        if not company_a:
            self.skipTest("no company fixture")

        usd = await Currency.filter(name="USD").first()
        company_b = await Company.create(name="IC Restricted Co B", currency=usd)
        # Shared when linked, then restricted to B: a cross-company reference is refused
        # at the write, so re-companying the member is the one way this state arises.
        product_b = (await Product.create(name="B-only Product", track_inventory=True))[0]

        count = await InventoryCount.create(
            name="M2M Restricted Count",
            location=self.stock_location,
            assigned_to=self.admin,
            company=company_a,
            product_filter="Specific Products",
            products=[["link", product_b.id]],
        )
        await product_b.update(company=company_b.id)

        original = env.active_company_ids
        try:
            env.invalidate_cached("Product", product_b.id)
            env.invalidate_cached("InventoryCount", count.id)
            env.active_company_ids = [company_a.id]  # company B is out of scope
            loaded = await InventoryCount.filter(id=count.id).prefetch_related("products").first()
            self.assertIsNotNone(loaded)

            member_ids = [p.id for p in (loaded.products or [])]
            self.assertNotIn(
                product_b.id, member_ids,
                "a product owned by an unselected company must NOT be returned as a member",
            )

            reported = getattr(loaded, "_restricted_relations", {}).get("products") or []
            self.assertIn(
                "IC Restricted Co B", reported,
                "the field must name the company owning the withheld product, so a partial "
                "product list isn't mistaken for a complete one",
            )
            # Names only — never a count, which would disclose the other company's volume.
            for value in reported:
                self.assertIsInstance(value, str)
        finally:
            env.active_company_ids = original

    async def test_default_to_current_stock_prefills_counted(self):
        """default_current_stock=True seeds counted_qty with the on-hand qty."""
        InventoryCount = get_model("InventoryCount")
        count = await InventoryCount.create(
            name="Default Stock Count",
            location=self.stock_location,
            assigned_to=self.admin,
            product_filter="Specific Products",
            default_current_stock=True,
            products=[["link", self.product.id]],
        )
        await count.action_start()

        line = await self._line_for_variant(count)
        self.assertIsNotNone(line)
        self.assertAlmostEqual(float(line.expected_qty), 7.0, places=2)
        self.assertAlmostEqual(float(line.counted_qty), 7.0, places=2)

    async def test_default_off_leaves_counted_zero(self):
        """default_current_stock=False leaves counted_qty at zero (unchanged behaviour)."""
        InventoryCount = get_model("InventoryCount")
        count = await InventoryCount.create(
            name="Zero Start Count",
            location=self.stock_location,
            assigned_to=self.admin,
            product_filter="Specific Products",
            default_current_stock=False,
            products=[["link", self.product.id]],
        )
        await count.action_start()

        line = await self._line_for_variant(count)
        self.assertIsNotNone(line)
        self.assertAlmostEqual(float(line.counted_qty), 0.0, places=2)

    async def test_specific_categories_filter_populates_lines(self):
        """product_filter='Specific Categories' counts products in the selected categories."""
        InventoryCount = get_model("InventoryCount")
        count = await InventoryCount.create(
            name="Category Count",
            location=self.stock_location,
            assigned_to=self.admin,
            product_filter="Specific Categories",
            categories=[["link", self.category.id]],
        )
        await count.action_start()

        line = await self._line_for_variant(count)
        self.assertIsNotNone(line)


class TestLocationFreeze(InventoryCountTestBase):
    """Test location freeze during active counts."""

    async def test_is_location_frozen(self):
        """Test checking if a location is frozen."""
        InventoryCount = get_model("InventoryCount")
        if not self.admin or not self.location:
            self.skipTest("no admin or location fixture")

        # Create count with freeze
        count = await InventoryCount.create(
            name="Is Location Frozen",
            location=self.location,
            assigned_to=self.admin,
            freeze_stock=True,
        )
        await count.action_start()

        is_frozen = await InventoryCount.is_location_frozen(self.location)
        self.assertTrue(is_frozen)

        # Cancel to unfreeze
        await count.action_cancel()
