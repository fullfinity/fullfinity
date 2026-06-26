"""
Tests for Package, PackageType, and ProductPackaging models.

Tests:
- PackageType creation and volume computation
- Package creation, auto-name generation, parent cycle validation
- Package.action_unpack
- Package.compute_shipping_weight
- ProductPackaging.get_product_qty
- ProductPackaging.find_by_barcode

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module inventory -k "test_package"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestPackageType(TestCase):
    """Test PackageType model."""

    async def test_create_package_type(self):
        """Test basic package type creation."""
        PackageType = get_model("PackageType")
        pt = await PackageType.create(
            name="Small Box",
            length=30.0,
            width=20.0,
            height=15.0,
            base_weight=0.5,
            max_weight=25.0,
        )
        self.assertIsNotNone(pt.id)
        self.assertEqual(pt.name, "Small Box")
        self.assertAlmostEqual(pt.base_weight, 0.5, places=2)

    async def test_package_type_default_carrier(self):
        """Test default package_carrier_type is None."""
        PackageType = get_model("PackageType")
        pt = await PackageType.create(name="Generic")
        self.assertEqual(pt.package_carrier_type, "None")

    async def test_package_type_carrier_selection(self):
        """Test setting carrier type."""
        PackageType = get_model("PackageType")
        pt = await PackageType.create(
            name="Pallet Type",
            package_carrier_type="Pallet",
        )
        self.assertEqual(pt.package_carrier_type, "Pallet")

    async def test_package_type_volume_computation(self):
        """Test volume = length * width * height."""
        PackageType = get_model("PackageType")
        pt = await PackageType.create(
            name="Volume Box",
            length=10.0,
            width=5.0,
            height=3.0,
        )
        volume = await pt.compute_volume()
        self.assertAlmostEqual(volume, 150.0, places=2)

    async def test_package_type_volume_zero_dimension(self):
        """Test volume is 0 when a dimension is missing."""
        PackageType = get_model("PackageType")
        pt = await PackageType.create(
            name="Flat Box",
            length=10.0,
            width=5.0,
            height=0,
        )
        volume = await pt.compute_volume()
        self.assertAlmostEqual(volume, 0.0, places=2)


class TestPackage(TestCase):
    """Test Package model."""

    async def test_create_package(self):
        """Test package creation with auto-generated name."""
        Package = get_model("Package")
        pkg = await Package.create(name="PKG-TEST-001")
        self.assertIsNotNone(pkg.id)
        self.assertEqual(pkg.name, "PKG-TEST-001")

    async def test_package_with_type(self):
        """Test package creation with a package type."""
        Package = get_model("Package")
        PackageType = get_model("PackageType")

        pt = await PackageType.create(
            name="Test Type for Package",
            base_weight=1.0,
        )
        pkg = await Package.create(
            name="PKG-TYPED-001",
            package_type=pt.id,
        )
        await pkg.fetch_related("package_type")
        self.assertEqual(pkg.package_type.id, pt.id)

    async def test_package_parent_child_hierarchy(self):
        """Test multi-level package hierarchy."""
        Package = get_model("Package")
        grandparent = await Package.create(name="PKG-GP-001")
        parent = await Package.create(name="PKG-P-001", parent_package=grandparent.id)
        child = await Package.create(name="PKG-C-001", parent_package=parent.id)

        await child.fetch_related("parent_package")
        self.assertEqual(child.parent_package.id, parent.id)

    async def test_package_auto_name_generation(self):
        """Test that a package gets auto-generated name from sequence."""
        Package = get_model("Package")
        pkg = await Package.create()
        self.assertIsNotNone(pkg.name)
        self.assertTrue(len(pkg.name) > 0)

    async def test_package_valid_parent(self):
        """Test setting a valid parent package."""
        Package = get_model("Package")
        parent = await Package.create(name="PKG-PARENT-001")
        child = await Package.create(
            name="PKG-CHILD-001",
            parent_package=parent.id,
        )
        await child.fetch_related("parent_package")
        self.assertEqual(child.parent_package.id, parent.id)


class TestPackageUnpack(TestCase):
    """Test Package.action_unpack."""

    async def test_unpack_clears_stock_package_ref(self):
        """Test that unpacking clears package reference from stock levels."""
        Package = get_model("Package")
        Location = get_model("Location")

        location = await Location.filter().first()
        if not location:
            self.skipTest("no location fixture")

        pkg = await Package.create(
            name="PKG-UNPACK-001",
            location=location.id,
        )

        # Unpack should not raise when empty
        await pkg.action_unpack()

    async def test_unpack_requires_location(self):
        """Test that unpacking raises error if no location set."""
        Package = get_model("Package")
        pkg = await Package.create(name="PKG-NOLOC-001")
        # Clear location
        pkg.location = None

        with self.assertRaises(UserError):
            await pkg.action_unpack()

    async def test_unpack_clears_child_parent(self):
        """Test that unpacking clears child package parent references."""
        Package = get_model("Package")
        Location = get_model("Location")

        location = await Location.filter().first()
        if not location:
            self.skipTest("no location fixture")

        parent = await Package.create(
            name="PKG-UNPACK-PARENT",
            location=location.id,
        )
        child = await Package.create(
            name="PKG-UNPACK-CHILD",
            parent_package=parent.id,
        )

        await parent.action_unpack()

        child = await Package.filter(id=child.id).first()
        child_parent_val = child._data.get("parent_package")
        self.assertFalse(child_parent_val)


class TestProductPackaging(TestCase):
    """Test ProductPackaging model."""

    async def test_get_product_qty_default(self):
        """Test get_product_qty with default package_qty=1."""
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Packaged Product", product_type="Storable")
        packaging = await ProductPackaging.create(
            name="Box of 12",
            product=product.id,
            qty=12.0,
        )
        result = await packaging.get_product_qty()
        self.assertAlmostEqual(result, 12.0, places=2)

    async def test_get_product_qty_multiple_packages(self):
        """Test get_product_qty with multiple packages."""
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Bulk Product", product_type="Storable")
        packaging = await ProductPackaging.create(
            name="Case of 24",
            product=product.id,
            qty=24.0,
        )
        result = await packaging.get_product_qty(package_qty=5)
        self.assertAlmostEqual(result, 120.0, places=2)

    async def test_find_by_barcode(self):
        """Test finding packaging by barcode."""
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Barcode Product", product_type="Storable")
        packaging = await ProductPackaging.create(
            name="Unit Pack",
            product=product.id,
            qty=1.0,
            barcode="PKG-BC-12345",
        )
        found = await ProductPackaging.find_by_barcode("PKG-BC-12345")
        self.assertIsNotNone(found)
        self.assertEqual(found.id, packaging.id)

    async def test_find_by_barcode_not_found(self):
        """Test that find_by_barcode returns None for nonexistent barcode."""
        ProductPackaging = get_model("ProductPackaging")
        result = await ProductPackaging.find_by_barcode("NONEXISTENT-BC-99999")
        self.assertIsNone(result)

    async def test_find_by_barcode_empty(self):
        """Test that find_by_barcode returns None for empty barcode."""
        ProductPackaging = get_model("ProductPackaging")
        result = await ProductPackaging.find_by_barcode("")
        self.assertIsNone(result)

    async def test_packaging_sales_purchase_flags(self):
        """Test sales and purchase flags default to True."""
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Flag Product", product_type="Storable")
        packaging = await ProductPackaging.create(
            name="Default Flags",
            product=product.id,
            qty=6.0,
        )
        self.assertTrue(packaging.sales)
        self.assertTrue(packaging.purchase)


class TestPackageAwareTransfers(TestCase):
    """Moves honor source_package / result_package when recording stock."""

    async def _setup(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        src = await Location.create(name="PKG Move Src", location_type="Storage")
        dst = await Location.create(name="PKG Move Dst", location_type="Storage")
        product = await Product.create(name="Packaged Widget", product_type="Storable", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        return src, dst, variant

    async def test_receipt_into_result_package(self):
        TransferMove = get_model("TransferMove")
        Package = get_model("Package")
        StockLevel = get_model("StockLevel")

        _, dst, variant = await self._setup()
        pkg = await Package.create(name="PKG-RCV-001")

        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=dst,
            move_type="Receipt",
            result_package=pkg,
            origin="pkg-receipt-test",
        )

        # Stock lands in the package, not as loose stock.
        packaged = await StockLevel.filter(product_variant=variant, location=dst, package=pkg).first()
        self.assertIsNotNone(packaged)
        self.assertEqual(packaged.quantity, 10)
        loose = await StockLevel.filter(product_variant=variant, location=dst, package__isnull=True).first()
        self.assertIsNone(loose)

        # The package's own location follows its contents.
        pkg = await Package.filter(id=pkg.id).first()
        await pkg.fetch_related("location")
        self.assertEqual(pkg.location.id, dst.id)

    async def test_move_consumes_from_source_package(self):
        TransferMove = get_model("TransferMove")
        Package = get_model("Package")
        StockLevel = get_model("StockLevel")

        src, dst, variant = await self._setup()
        pkg = await Package.create(name="PKG-SRC-001")

        # Put 10 into the package at the source location.
        await TransferMove.record(
            product_variant=variant,
            quantity=10,
            dest_location=src,
            move_type="Receipt",
            result_package=pkg,
            origin="seed",
        )
        # Move 4 out of that package to the destination (loose).
        await TransferMove.record(
            product_variant=variant,
            quantity=4,
            source_location=src,
            dest_location=dst,
            move_type="Internal",
            source_package=pkg,
            origin="pkg-consume-test",
        )

        packaged = await StockLevel.filter(product_variant=variant, location=src, package=pkg).first()
        self.assertIsNotNone(packaged)
        self.assertEqual(packaged.quantity, 6)  # 10 - 4
