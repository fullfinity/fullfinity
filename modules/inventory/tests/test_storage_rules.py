# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestStorageRule(TestCase):
    """Test StorageRule model for putaway logic."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        ProductVariant = get_model("ProductVariant")

        # Create locations
        self.input_loc = await Location.create(
            name="Input Zone",
            location_type="Storage",
        )
        self.storage_zone_a = await Location.create(
            name="Storage Zone A",
            location_type="Storage",
        )
        self.storage_zone_b = await Location.create(
            name="Storage Zone B",
            location_type="Storage",
        )
        self.shelf_a1 = await Location.create(
            name="Shelf A1",
            parent=self.storage_zone_a,
            location_type="Storage",
        )
        self.shelf_a2 = await Location.create(
            name="Shelf A2",
            parent=self.storage_zone_a,
            location_type="Storage",
        )

        # Create categories
        self.category_electronics = await ProductCategory.create(
            name="Electronics",
        )
        self.category_food = await ProductCategory.create(
            name="Food",
        )

        # Create products
        self.product_laptop = await Product.create(
            name="Laptop",
            track_inventory=True,
            category=self.category_electronics,
        )
        self.product_phone = await Product.create(
            name="Phone",
            track_inventory=True,
            category=self.category_electronics,
        )
        self.product_apple = await Product.create(
            name="Apple",
            track_inventory=True,
            category=self.category_food,
        )

        # Get default variants for StockLevel tests
        self.variant_phone = await ProductVariant.filter(product=self.product_phone).first()

    async def test_create_storage_rule(self):
        """Test creating a basic storage rule."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Electronics to Zone A",
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_a,
            product_category=self.category_electronics,
        )

        self.assertIsNotNone(rule.id)
        self.assertEqual(rule.name, "Electronics to Zone A")
        self.assertTrue(rule.active)
        self.assertEqual(rule.storage_method, "Fixed")
        self.assertEqual(rule.sequence, 10)

    async def test_rule_matches_product(self):
        """Test rule matching with specific product."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Laptops to Shelf A1",
            trigger_location=self.input_loc,
            storage_location=self.shelf_a1,
            product=self.product_laptop,
        )

        # Fetch relations needed by matches()
        await rule.fetch_related("product", "product_category")

        # Should match laptop
        self.assertTrue(await rule.matches(product=self.product_laptop))

        # Should not match phone
        self.assertFalse(await rule.matches(product=self.product_phone))

        # Should not match apple
        self.assertFalse(await rule.matches(product=self.product_apple))

    async def test_rule_matches_category(self):
        """Test rule matching with product category."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Electronics to Zone A",
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_a,
            product_category=self.category_electronics,
        )

        # Fetch relations needed by matches()
        await rule.fetch_related("product", "product_category")

        # Should match laptop (electronics)
        self.assertTrue(await rule.matches(product=self.product_laptop))

        # Should match phone (electronics)
        self.assertTrue(await rule.matches(product=self.product_phone))

        # Should not match apple (food)
        self.assertFalse(await rule.matches(product=self.product_apple))

    async def test_rule_matches_all(self):
        """Test rule without product/category matches all."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Default Storage",
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_b,
        )

        # Fetch relations needed by matches()
        await rule.fetch_related("product", "product_category")

        # Should match all products
        self.assertTrue(await rule.matches(product=self.product_laptop))
        self.assertTrue(await rule.matches(product=self.product_phone))
        self.assertTrue(await rule.matches(product=self.product_apple))

    async def test_inactive_rule_no_match(self):
        """Test that inactive rules don't match."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Inactive Rule",
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_a,
            active=False,
        )

        # Fetch relations needed by matches()
        await rule.fetch_related("product", "product_category")

        # Should not match when inactive
        self.assertFalse(await rule.matches(product=self.product_laptop))

    async def test_find_storage_location_priority(self):
        """Test that rules are evaluated in sequence order."""
        StorageRule = get_model("StorageRule")

        # Create specific rule with high priority (low sequence)
        await StorageRule.create(
            name="Laptops to Shelf A1",
            sequence=5,
            trigger_location=self.input_loc,
            storage_location=self.shelf_a1,
            product=self.product_laptop,
        )

        # Create category rule with lower priority
        await StorageRule.create(
            name="Electronics to Zone A",
            sequence=10,
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_a,
            product_category=self.category_electronics,
        )

        # Create default rule with lowest priority
        await StorageRule.create(
            name="Default to Zone B",
            sequence=100,
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_b,
        )

        # Laptop should go to Shelf A1 (most specific, highest priority)
        loc = await StorageRule.find_storage_location(
            trigger_location=self.input_loc,
            product=self.product_laptop,
        )
        self.assertEqual(loc.id, self.shelf_a1.id)

        # Phone should go to Zone A (category match)
        loc = await StorageRule.find_storage_location(
            trigger_location=self.input_loc,
            product=self.product_phone,
        )
        self.assertEqual(loc.id, self.storage_zone_a.id)

        # Apple should go to Zone B (default rule)
        loc = await StorageRule.find_storage_location(
            trigger_location=self.input_loc,
            product=self.product_apple,
        )
        self.assertEqual(loc.id, self.storage_zone_b.id)

    async def test_find_storage_location_no_match(self):
        """Test no matching rule returns None."""
        StorageRule = get_model("StorageRule")

        # Create rule for different trigger location
        other_input = await get_model("Location").create(
            name="Other Input",
            location_type="Storage",
        )
        await StorageRule.create(
            name="Other Rule",
            trigger_location=other_input,
            storage_location=self.storage_zone_a,
        )

        # No rule for input_loc
        loc = await StorageRule.find_storage_location(
            trigger_location=self.input_loc,
            product=self.product_laptop,
        )
        self.assertIsNone(loc)

    async def test_storage_method_fixed(self):
        """Test fixed storage method returns exact location."""
        StorageRule = get_model("StorageRule")

        rule = await StorageRule.create(
            name="Fixed to Shelf A1",
            trigger_location=self.input_loc,
            storage_location=self.shelf_a1,
            storage_method="Fixed",
        )

        loc = await rule.get_storage_location(product=self.product_laptop)
        self.assertEqual(loc.id, self.shelf_a1.id)

    async def test_storage_method_empty(self):
        """Test empty storage method finds empty child location."""
        StorageRule = get_model("StorageRule")
        StockLevel = get_model("StockLevel")

        # Put stock in shelf_a1
        await StockLevel.create(
            product_variant=self.variant_phone,
            location=self.shelf_a1,
            quantity=10,
        )

        rule = await StorageRule.create(
            name="Find Empty in Zone A",
            trigger_location=self.input_loc,
            storage_location=self.storage_zone_a,
            storage_method="Empty",
        )

        # Should find shelf_a2 (empty) not shelf_a1 (has stock)
        loc = await rule.get_storage_location(product=self.product_laptop)
        self.assertEqual(loc.id, self.shelf_a2.id)


class TestStockLevelOwner(TestCase):
    """Test StockLevel owner field for consignment tracking."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Contact = get_model("Contact")

        self.stock_loc = await Location.create(
            name="Stock",
            location_type="Storage",
        )
        product = await Product.create(
            name="Test Product",
            track_inventory=True,
        )
        # Get the default variant created with the product
        self.product = await ProductVariant.filter(product=product.id).first()
        self.supplier = await Contact.create(
            name="Supplier Co",
            entity_type="Company",
        )

    async def test_stock_level_with_owner(self):
        """Test creating stock level with owner (consignment)."""
        StockLevel = get_model("StockLevel")

        stock_level = await StockLevel.create(
            product_variant=self.product,
            location=self.stock_loc,
            quantity=100,
            owner=self.supplier,
        )

        self.assertIsNotNone(stock_level.id)
        await stock_level.fetch_related("owner")
        self.assertEqual(stock_level.owner.id, self.supplier.id)

    async def test_stock_level_without_owner(self):
        """Test creating stock level without owner (company-owned)."""
        StockLevel = get_model("StockLevel")

        stock_level = await StockLevel.create(
            product_variant=self.product,
            location=self.stock_loc,
            quantity=100,
        )

        self.assertIsNotNone(stock_level.id)
        self.assertIsNone(stock_level.owner)

    async def test_update_quantity_with_owner(self):
        """Test update_quantity respects owner separation."""
        StockLevel = get_model("StockLevel")

        # Create company-owned stock
        await StockLevel.update_quantity(
            product_variant=self.product,
            location=self.stock_loc,
            quantity_change=50,
        )

        # Create consignment stock (same product, same location, different owner)
        await StockLevel.update_quantity(
            product_variant=self.product,
            location=self.stock_loc,
            quantity_change=100,
            owner=self.supplier,
        )

        # Should have two separate stock levels
        stock_levels = (
            await StockLevel.filter(
                product_variant=self.product,
                location=self.stock_loc,
            )
            .prefetch_related("owner")
            .all()
        )
        self.assertEqual(len(stock_levels), 2)

        # Check stock levelities
        company_stock_level = next(q for q in stock_levels if q.owner is None)
        supplier_stock_level = next(q for q in stock_levels if q.owner and q.owner.id == self.supplier.id)

        self.assertEqual(company_stock_level.quantity, 50)
        self.assertEqual(supplier_stock_level.quantity, 100)

    async def test_update_quantity_adds_to_existing_owner_stock_level(self):
        """Test update_quantity adds to existing stock level with same owner."""
        StockLevel = get_model("StockLevel")

        # Add consignment stock
        await StockLevel.update_quantity(
            product_variant=self.product,
            location=self.stock_loc,
            quantity_change=50,
            owner=self.supplier,
        )

        # Add more consignment stock from same owner
        await StockLevel.update_quantity(
            product_variant=self.product,
            location=self.stock_loc,
            quantity_change=30,
            owner=self.supplier,
        )

        # Should still be one stock_level with combined quantity
        stock_levels = await StockLevel.filter(
            product_variant=self.product,
            location=self.stock_loc,
            owner=self.supplier,
        ).all()
        self.assertEqual(len(stock_levels), 1)
        self.assertEqual(stock_levels[0].quantity, 80)


class TestPutawayOnReceipt(TestCase):
    """Putaway rules are applied when confirming a receipt — lines route to storage bin."""

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductCategory = get_model("ProductCategory")
        ProductVariant = get_model("ProductVariant")
        Company = get_model("Company")

        self.company = await Company.create(name="Putaway Co")

        self.supplier_loc = await Location.create(name="PA Supplier", location_type="Supplier")
        self.input_loc = await Location.create(name="PA Input", location_type="Storage")
        self.freezer_loc = await Location.create(name="PA Freezer", location_type="Storage")
        self.ambient_loc = await Location.create(name="PA Ambient", location_type="Storage")

        self.warehouse = await Warehouse.create(name="PA Warehouse", code="PA-WH", company=self.company)

        self.receipt_type = await TransferType.create(
            name="PA Receipts",
            code="PA-IN",
            direction="Inbound",
            move_type="Receipt",
            warehouse=self.warehouse,
            default_source_location=self.supplier_loc,
            default_dest_location=self.input_loc,
        )

        self.frozen_cat = await ProductCategory.create(name="PA Frozen Foods")
        self.ambient_cat = await ProductCategory.create(name="PA Ambient Goods")

        self.frozen_product = await Product.create(
            name="PA Frozen Fish",
            track_inventory=True,
            category=self.frozen_cat,
        )
        self.ambient_product = await Product.create(
            name="PA Dry Biscuits",
            track_inventory=True,
            category=self.ambient_cat,
        )
        self.frozen_variant = await ProductVariant.filter(product=self.frozen_product).first()
        self.ambient_variant = await ProductVariant.filter(product=self.ambient_product).first()

    async def test_receipt_line_routed_to_freezer_by_category_rule(self):
        """Receipt of frozen product is routed to Freezer by category putaway rule."""
        StorageRule = get_model("StorageRule")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        await StorageRule.create(
            name="Frozen → Freezer",
            trigger_location=self.input_loc,
            storage_location=self.freezer_loc,
            product_category=self.frozen_cat,
            storage_method="Fixed",
        )

        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_loc,
            dest_location=self.input_loc,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.frozen_variant, quantity=10)
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).all()
        self.assertEqual(len(lines), 1)
        await lines[0].fetch_related("dest_location")
        self.assertEqual(
            lines[0].dest_location.id, self.freezer_loc.id, "Frozen product should be routed to Freezer, not Input"
        )

    async def test_receipt_line_without_matching_rule_keeps_default_dest(self):
        """Receipt with no matching putaway rule keeps the transfer's dest_location."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        # No StorageRule created for ambient_product
        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_loc,
            dest_location=self.input_loc,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.ambient_variant, quantity=5)
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).all()
        await lines[0].fetch_related("dest_location")
        self.assertEqual(
            lines[0].dest_location.id, self.input_loc.id, "No matching rule: line should stay at default dest Input"
        )

    async def test_different_products_routed_to_different_locations(self):
        """Two products on the same receipt go to different locations per putaway rules."""
        StorageRule = get_model("StorageRule")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        await StorageRule.create(
            name="Frozen → Freezer",
            trigger_location=self.input_loc,
            storage_location=self.freezer_loc,
            product_category=self.frozen_cat,
            storage_method="Fixed",
        )
        await StorageRule.create(
            name="Ambient → Ambient",
            trigger_location=self.input_loc,
            storage_location=self.ambient_loc,
            product_category=self.ambient_cat,
            storage_method="Fixed",
        )

        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_loc,
            dest_location=self.input_loc,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.frozen_variant, quantity=10)
        await TransferPlan.create(transfer=receipt, product_variant=self.ambient_variant, quantity=20)
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).prefetch_related("dest_location", "product_variant").all()
        dest_by_variant = {line.product_variant.id: line.dest_location.id for line in lines}

        self.assertEqual(dest_by_variant[self.frozen_variant.id], self.freezer_loc.id)
        self.assertEqual(dest_by_variant[self.ambient_variant.id], self.ambient_loc.id)

    async def test_validated_stock_lands_in_putaway_location(self):
        """After validation, stock is in the putaway location, not the default dest."""
        StorageRule = get_model("StorageRule")
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        StockLevel = get_model("StockLevel")

        await StorageRule.create(
            name="Frozen → Freezer",
            trigger_location=self.input_loc,
            storage_location=self.freezer_loc,
            product_category=self.frozen_cat,
            storage_method="Fixed",
        )

        receipt = await Transfer.create(
            transfer_type=self.receipt_type,
            warehouse=self.warehouse,
            source_location=self.supplier_loc,
            dest_location=self.input_loc,
        )
        await TransferPlan.create(transfer=receipt, product_variant=self.frozen_variant, quantity=10)
        await receipt.action_confirm()

        lines = await TransferLine.filter(transfer=receipt).all()
        for line in lines:
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        # Stock should be in Freezer, not Input
        in_freezer = await StockLevel.filter(
            product_variant=self.frozen_variant,
            location=self.freezer_loc,
        ).first()
        in_input = await StockLevel.filter(
            product_variant=self.frozen_variant,
            location=self.input_loc,
        ).first()

        self.assertIsNotNone(in_freezer)
        self.assertAlmostEqual(in_freezer.quantity, 10.0, places=2)
        self.assertIsNone(in_input)
