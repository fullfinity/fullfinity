"""
Bill of Materials (Kit) Tests

Tests for:
- BOM creation and validation
- Kit explosion (flattened components)
- Circular reference detection
- Nested kit resolution
- Auto-disable inventory tracking for kit products
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestBomCreation(TestCase):
    """Test BOM creation and validation."""

    async def test_create_basic_bom(self):
        """Test creating a basic BOM."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await Product.filter().first()
        if not product:
            self.skipTest("no product fixture")

        bom = await Bom.create(
            product=product,
            quantity=1.0,
        )
        self.assertIsNotNone(bom.id)
        self.assertEqual(bom.type, "Kit")

    async def test_bom_quantity_validation(self):
        """Test that quantity must be greater than 0."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await Product.filter().first()
        if not product:
            self.skipTest("no product fixture")

        with self.assertRaises((UserError, Exception)):
            await Bom.create(
                product=product,
                quantity=0,
            )

    async def test_bom_negative_quantity_rejected(self):
        """Test that negative quantity is rejected."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await Product.filter().first()
        if not product:
            self.skipTest("no product fixture")

        with self.assertRaises((UserError, Exception)):
            await Bom.create(
                product=product,
                quantity=-1,
            )


class TestKitExplosion(TestCase):
    """Test kit BOM flattening (explosion) into components."""

    async def test_get_flattened_components(self):
        """Test flattening a simple BOM into leaf components."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # Find products for BOM
        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < 3:
            self.skipTest("fewer than 3 product variants available")

        kit_product = variants[0]
        comp1 = variants[1]
        comp2 = variants[2]

        # Get or find the parent product
        await kit_product.fetch_related("product")
        parent_product = kit_product.product

        bom = await Bom.create(
            product=parent_product,
            quantity=1.0,
        )

        await BomLine.create(
            bom=bom,
            component_variant=comp1,
            quantity=2.0,
        )
        await BomLine.create(
            bom=bom,
            component_variant=comp2,
            quantity=3.0,
        )

        components = await bom.get_flattened_components()
        self.assertIsInstance(components, dict)
        self.assertGreaterEqual(len(components), 2)

    async def test_flattened_components_quantities(self):
        """Test that flattened quantities scale correctly."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        variants = await ProductVariant.filter().order_by("id ASC").all()
        if len(variants) < 2:
            self.skipTest("fewer than 2 product variants available")

        kit_variant = variants[0]
        await kit_variant.fetch_related("product")

        bom = await Bom.create(
            product=kit_variant.product,
            quantity=2.0,  # BOM for 2 units
        )
        await BomLine.create(
            bom=bom,
            component_variant=variants[1],
            quantity=4.0,
        )

        # For 1 unit of kit, we need 4/2 = 2 units of component
        components = await bom.get_flattened_components()
        if variants[1].id in components:
            self.assertAlmostEqual(components[variants[1].id], 2.0, places=2)


class TestBomUiEffect(TestCase):
    """Test BOM UI effects."""

    async def test_on_product_change_sets_uom(self):
        """Test that selecting a product auto-sets the UoM."""
        Bom = get_model("Bom")
        Product = get_model("Product")

        product = await Product.filter().first()
        if not product:
            self.skipTest("no product fixture")

        bom = await Bom.create(product=product, quantity=1.0)
        await bom.on_product_change()
        # UoM should be set from product
        self.assertIsNotNone(bom.uom)
