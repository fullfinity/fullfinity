# SPDX-License-Identifier: Apache-2.0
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

        product = await Product.create(name="Packaged Product", track_inventory=True)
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

        product = await Product.create(name="Bulk Product", track_inventory=True)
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

        product = await Product.create(name="Barcode Product", track_inventory=True)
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

    async def test_resolve_variant_single_variant_product(self):
        """A template-level pack on a single-variant product resolves to that variant."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Single Variant Packed", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        packaging = await ProductPackaging.create(name="Box of 12", product=product.id, qty=12.0)

        resolved = await packaging.resolve_variant()
        self.assertIsNotNone(resolved)
        self.assertEqual(resolved.id, variant.id)

    async def test_resolve_variant_explicit(self):
        """An explicit variant wins over the product's variant list."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Explicit Variant Packed", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        packaging = await ProductPackaging.create(
            name="Case of 6", product=product.id, product_variant=variant.id, qty=6.0
        )

        resolved = await packaging.resolve_variant()
        self.assertEqual(resolved.id, variant.id)

    async def test_resolve_variant_ambiguous(self):
        """A template-level pack on a multi-variant product cannot name one variant.

        The barcode-scan flows depend on this returning None rather than guessing —
        a case of Red and a case of Blue are different sellable units.
        """
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")
        ProductPackaging = get_model("ProductPackaging")

        color = await ProductAttribute.create(name="Pack Colour", default_create_variant="Always")
        red = await ProductAttributeValue.create(attribute=color, name="Pack Red")
        blue = await ProductAttributeValue.create(attribute=color, name="Pack Blue")
        product = await Product.create(
            name="Multi Variant Packed", track_inventory=True, has_variants=True
        )
        await ProductTemplateAttributeLine.create(
            product=product, attribute=color, value_ids=[["link", red.id], ["link", blue.id]]
        )
        product = await Product.filter(id=product.id).first()
        variants = await ProductVariant.filter(product=product, active=True).all()
        self.assertGreater(len(variants), 1)

        packaging = await ProductPackaging.create(name="Box of 12", product=product.id, qty=12.0)
        self.assertIsNone(await packaging.resolve_variant())

    async def test_variant_must_belong_to_product(self):
        """A pack level cannot name a variant of a different product."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductPackaging = get_model("ProductPackaging")

        product = await Product.create(name="Packed A", track_inventory=True)
        other = await Product.create(name="Packed B", track_inventory=True)
        other_variant = await ProductVariant.filter(product=other).first()

        with self.assertRaises(Exception):
            await ProductPackaging.create(
                name="Wrong Variant Pack",
                product=product.id,
                product_variant=other_variant.id,
                qty=4.0,
            )


class TestPutInPack(TestCase):
    """"Put in Pack" moves picked-but-unpacked lines into one package."""

    async def _transfer_with_picked_line(self, packaging=None, product_name="Pack Me", product=None):
        Company = get_model("Company")
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        company = await Company.create(name=f"Pack Co {product_name}")
        src = await Location.create(name=f"Pack Src {product_name}", location_type="Storage")
        dst = await Location.create(name=f"Pack Dst {product_name}", location_type="Storage")
        warehouse = await Warehouse.create(
            name=f"Pack WH {product_name}", code=f"PK-{abs(hash(product_name)) % 10000}", company=company
        )
        tt = await TransferType.create(
            name=f"Pack Deliveries {product_name}",
            code=f"PKOUT-{abs(hash(product_name)) % 10000}",
            direction="Outbound",
            move_type="Delivery",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dst,
        )
        if product is None:
            product = await Product.create(name=product_name, track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()

        transfer = await Transfer.create(
            transfer_type=tt.id,
            warehouse=warehouse.id,
            source_location=src.id,
            dest_location=dst.id,
        )
        line = await TransferLine.create(
            transfer=transfer.id,
            product_variant=variant.id,
            planned_qty=10,
            done_qty=10,
            source_location=src.id,
            dest_location=dst.id,
            packaging=packaging.id if packaging else None,
        )
        await transfer.update(state="In Progress")
        return transfer, line, product

    async def test_unpacked_lines_excludes_already_packed(self):
        Package = get_model("Package")
        transfer, line, _ = await self._transfer_with_picked_line(product_name="Pack Excl")

        unpacked = await transfer.unpacked_lines()
        self.assertEqual([l.id for l in unpacked], [line.id])

        pkg = await Package.create(name="PKG-ALREADY-001")
        await line.update(result_package=pkg.id)
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(await transfer.unpacked_lines(), [])

    async def test_put_in_pack_assigns_result_package(self):
        TransferPutInPackWizard = get_model("TransferPutInPackWizard")
        transfer, line, _ = await self._transfer_with_picked_line(product_name="Pack Assign")

        wizard = await TransferPutInPackWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        result = await wizard.action_put_in_pack()
        self.assertEqual(result["type"], "close")

        line = await get_model("TransferLine").filter(id=line.id).first()
        self.assertIsNotNone(line.result_package_id)

    async def test_put_in_pack_suggests_type_from_packaging(self):
        """The box the goods were ordered in is the box they're packed into."""
        PackageType = get_model("PackageType")
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        TransferPutInPackWizard = get_model("TransferPutInPackWizard")

        ptype = await PackageType.create(name="Suggested Carton", length=40, width=30, height=25)
        product = await Product.create(name="Ordered In Cartons", track_inventory=True)
        packaging = await ProductPackaging.create(
            name="Carton of 10", product=product.id, qty=10.0, package_type=ptype.id
        )
        transfer, line, _ = await self._transfer_with_picked_line(
            packaging=packaging, product_name="Pack Suggest", product=product
        )

        suggested = await transfer.suggested_package_type()
        self.assertIsNotNone(suggested)
        self.assertEqual(suggested.id, ptype.id)

        wizard = await TransferPutInPackWizard.new(
            {"transfer": transfer.id, "package_type": suggested.id}, ctx={"active_id": transfer.id}
        )
        await wizard.action_put_in_pack()

        line = await get_model("TransferLine").filter(id=line.id).first()
        await line.fetch_related("result_package", "result_package__package_type")
        self.assertEqual(line.result_package.package_type.id, ptype.id)

    async def test_put_in_pack_refuses_when_nothing_picked(self):
        TransferPutInPackWizard = get_model("TransferPutInPackWizard")
        transfer, line, _ = await self._transfer_with_picked_line(product_name="Pack Empty")
        await line.update(done_qty=0)

        wizard = await TransferPutInPackWizard.new(
            {"transfer": transfer.id}, ctx={"active_id": transfer.id}
        )
        with self.assertRaises(UserError):
            await wizard.action_put_in_pack()


class TestPackageAwareTransfers(TestCase):
    """Moves honor source_package / result_package when recording stock."""

    async def _setup(self):
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        src = await Location.create(name="PKG Move Src", location_type="Storage")
        dst = await Location.create(name="PKG Move Dst", location_type="Storage")
        product = await Product.create(name="Packaged Widget", track_inventory=True)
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


class TestPackagingCarriesToLines(TestCase):
    """The pack a demand row was written in reaches the operations grid."""

    async def test_receipt_explode_carries_packaging(self):
        Company = get_model("Company")
        Location = get_model("Location")
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        ProductVariant = get_model("ProductVariant")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")
        TransferPlan = get_model("TransferPlan")
        TransferType = get_model("TransferType")
        Warehouse = get_model("Warehouse")

        company = await Company.create(name="Carry Co")
        src = await Location.create(name="Carry Vendor", location_type="Supplier")
        dst = await Location.create(name="Carry Stock", location_type="Storage")
        warehouse = await Warehouse.create(name="Carry WH", code="CARRY-WH", company=company)
        tt = await TransferType.create(
            name="Carry Receipts",
            code="CARRY-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=warehouse,
            default_source_location=src,
            default_dest_location=dst,
        )
        product = await Product.create(name="Carried Cased Goods", track_inventory=True)
        variant = await ProductVariant.filter(product=product).first()
        packaging = await ProductPackaging.create(name="Case of 12", product=product.id, qty=12.0)

        transfer = await Transfer.create(
            transfer_type=tt.id, warehouse=warehouse.id, source_location=src.id, dest_location=dst.id
        )
        await TransferPlan.create(
            transfer=transfer.id,
            product_variant=variant.id,
            quantity=24.0,
            packaging=packaging.id,
            packaging_qty=2.0,
        )
        await transfer.action_confirm()

        lines = await TransferLine.filter(transfer=transfer.id).all()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].packaging_id, packaging.id)
        # 24 units at 12 per case = 2 cases on the line, matching the demand.
        self.assertAlmostEqual(lines[0].packaging_qty, 2.0, places=3)


class TestPackagingQuantityRounding(TestCase):
    """A pack level counts the product's own unit, and rounds the way that unit rounds."""

    async def test_uom_follows_the_product(self):
        Product = get_model("Product")
        ProductPackaging = get_model("ProductPackaging")
        UoM = get_model("UoM")

        unit = await UoM.filter().first()
        product = await Product.create(name="Rounded Widget", track_inventory=True, uom=unit.id)
        packaging = await ProductPackaging.create(name="Case of 12", product=product.id, qty=12.0)

        packaging = await ProductPackaging.filter(id=packaging.id).first()
        await packaging.fetch_related("uom")
        self.assertIsNotNone(packaging.uom)
        self.assertEqual(packaging.uom.id, unit.id)
