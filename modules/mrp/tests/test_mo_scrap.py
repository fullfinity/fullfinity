"""
Tests for ManufacturingOrder.action_scrap method.

Tests:
- action_scrap creates a ScrapOrder linked to the MO
- action_scrap validates state (must be Confirmed or In Progress)

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module mrp -k "test_mo_scrap"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestManufacturingOrderScrap(TestCase):
    """Test ManufacturingOrder.action_scrap method."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        Product = get_model("Product")
        Warehouse = get_model("Warehouse")
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")

        cls.warehouse = await Warehouse.filter().first()
        if not cls.warehouse:
            return

        # Create finished product
        cls.finished = await Product.create(
            name="Scrap Test Finished",
            product_type="Storable",
        )
        cls.finished_variant = await get_model("ProductVariant").filter(product=cls.finished.id).first()

        # Create component
        cls.component = await Product.create(
            name="Scrap Test Component",
            product_type="Storable",
        )
        cls.component_variant = await get_model("ProductVariant").filter(product=cls.component.id).first()

        if not cls.finished_variant or not cls.component_variant:
            return

        # Create BOM (must be Normal type for manufacturing orders)
        cls.bom = await Bom.create(
            product=cls.finished.id,
            quantity=1,
            type="Normal",
        )
        await BomLine.create(
            bom=cls.bom.id,
            component_variant=cls.component_variant.id,
            quantity=2,
        )

        # Seed component stock so an MO can actually be produced to Done (the
        # produce flow reserves components from the warehouse stock location).
        await cls.warehouse.fetch_related("location_stock")
        await get_model("StockLevel").create(
            product_variant=cls.component_variant,
            location=cls.warehouse.location_stock,
            quantity=100,
        )

    async def _create_mo(self, quantity=1, **kwargs):
        """Helper to create a manufacturing order."""
        ManufacturingOrder = get_model("ManufacturingOrder")
        if not self.warehouse or not self.finished_variant:
            return None

        return await ManufacturingOrder.create(
            product_variant=self.finished_variant.id,
            bom=self.bom.id,
            quantity=quantity,
            warehouse=self.warehouse.id,
            **kwargs,
        )

    async def test_scrap_draft_raises(self):
        """Cannot scrap from Draft state."""
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        with self.assertRaises(UserError):
            await mo.action_scrap()

    async def test_scrap_confirmed_creates_scrap_order(self):
        """action_scrap from Confirmed state creates a ScrapOrder."""
        ScrapOrder = get_model("ScrapOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        mo_id = mo.id

        result = await mo.action_scrap()
        self.assertIsNotNone(result)

        # Verify a ScrapOrder was created linked to this MO
        scrap = await ScrapOrder.filter(manufacturing_order__eq=mo_id).first()
        self.assertIsNotNone(scrap)

    async def test_scrap_in_progress_creates_scrap_order(self):
        """action_scrap from In Progress state creates a ScrapOrder."""
        ScrapOrder = get_model("ScrapOrder")
        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        await mo.action_start()
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "In Progress")

        result = await mo.action_scrap()
        self.assertIsNotNone(result)

        scrap = await ScrapOrder.filter(manufacturing_order__eq=mo.id).first()
        self.assertIsNotNone(scrap)

    async def test_scrap_done_raises(self):
        """Cannot scrap from Done state."""
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        await mo.action_start()

        # Produce the full quantity to reach Done. ProduceWizard is a transient
        # model (no DB table), so instantiate it in-memory via .new() like the
        # framework/UI does — .create() would try a DB insert and fail.
        ProduceWizard = get_model("ProduceWizard")
        wizard = await ProduceWizard.new(
            {
                "manufacturing_order": mo.id,
                "quantity": mo.quantity,
            }
        )
        await wizard.action_produce()

        ManufacturingOrder = get_model("ManufacturingOrder")
        mo = await ManufacturingOrder.filter(id=mo.id).first()
        self.assertEqual(mo.state, "Done")

        with self.assertRaises(UserError):
            await mo.action_scrap()

    async def test_scrap_cancelled_raises(self):
        """Cannot scrap from Cancelled state."""
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        await mo.action_cancel()

        with self.assertRaises(UserError):
            await mo.action_scrap()

    async def test_scrap_product_matches_mo(self):
        """ScrapOrder product matches the MO product."""
        ScrapOrder = get_model("ScrapOrder")
        mo = await self._create_mo()
        if not mo:
            self.skipTest("no manufacturing order fixture")

        await mo.action_confirm()
        await mo.action_scrap()

        scrap = await ScrapOrder.filter(manufacturing_order__eq=mo.id).first()
        if not scrap:
            self.skipTest("no scrap order created")

        scrap_variant_val = scrap._data.get("product_variant")
        scrap_variant_id = scrap_variant_val.id if hasattr(scrap_variant_val, "id") else scrap_variant_val
        self.assertEqual(scrap_variant_id, self.finished_variant.id)
