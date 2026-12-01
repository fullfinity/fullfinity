# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestProductAttribute(TestCase):
    """Test ProductAttribute and ProductAttributeValue models."""

    async def setUp(self):
        """Set up test fixtures."""
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")

        # Create Color attribute
        self.color_attr = await ProductAttribute.create(
            name="Color",
            display_type="Color",
            default_create_variant="Always",
        )

        # Create Size attribute
        self.size_attr = await ProductAttribute.create(
            name="Size",
            display_type="Radio",
            default_create_variant="Always",
        )

        # Create color values
        self.red = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Red",
            html_color="#FF0000",
        )
        self.blue = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Blue",
            html_color="#0000FF",
        )

        # Create size values
        self.small = await ProductAttributeValue.create(
            attribute=self.size_attr,
            name="Small",
        )
        self.large = await ProductAttributeValue.create(
            attribute=self.size_attr,
            name="Large",
        )

    async def test_create_attribute(self):
        """Test creating a product attribute."""
        self.assertIsNotNone(self.color_attr.id)
        self.assertEqual(self.color_attr.name, "Color")
        self.assertEqual(self.color_attr.display_type, "Color")
        self.assertEqual(self.color_attr.default_create_variant, "Always")
        self.assertTrue(self.color_attr.active)

    async def test_create_attribute_value(self):
        """Test creating attribute values."""
        self.assertIsNotNone(self.red.id)
        self.assertEqual(self.red.name, "Red")
        await self.red.fetch_related("attribute")
        attr = self.red.attribute
        self.assertEqual(attr.id, self.color_attr.id)
        self.assertEqual(self.red.html_color, "#FF0000")

    async def test_attribute_value_verbose_name(self):
        """Test attribute value display name includes attribute."""
        await self.red.get_display_name()
        self.assertEqual(self.red.display_name, "Color: Red")

    async def test_attribute_has_values(self):
        """Test attribute has related values."""
        attr = await get_model("ProductAttribute").filter(id=self.color_attr.id).prefetch_related("values").first()

        self.assertEqual(len(attr.values), 2)
        value_names = [v.name for v in attr.values]
        self.assertIn("Red", value_names)
        self.assertIn("Blue", value_names)


class TestProductVariant(TestCase):
    """Test ProductVariant model and variant generation."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Create product with variants enabled (skip default variant for testing)
        self.product = await Product.create(
            ctx={"skip_default_variant": True},
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Create attributes
        self.color_attr = await ProductAttribute.create(
            name="Color",
            display_type="Color",
            default_create_variant="Always",
        )
        self.size_attr = await ProductAttribute.create(
            name="Size",
            display_type="Radio",
            default_create_variant="Always",
        )

        # Create values
        self.red = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Red",
        )
        self.blue = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Blue",
        )
        self.small = await ProductAttributeValue.create(
            attribute=self.size_attr,
            name="Small",
        )
        self.large = await ProductAttributeValue.create(
            attribute=self.size_attr,
            name="Large",
        )

        # Link attributes to product (skip auto-sync for controlled setup)
        self.color_line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await self.color_line.with_ctx(skip_variant_sync=True).update(
            value_ids=[["link", self.red.id], ["link", self.blue.id]]
        )

        self.size_line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.size_attr,
        )
        await self.size_line.with_ctx(skip_variant_sync=True).update(
            value_ids=[["link", self.small.id], ["link", self.large.id]]
        )

    async def test_product_has_variants_flag(self):
        """Test product has_variants flag is set."""
        self.assertTrue(self.product.has_variants)

    async def test_product_has_attribute_lines(self):
        """Test product has attribute lines."""
        product = await get_model("Product").filter(id=self.product.id).prefetch_related("attribute_lines").first()

        self.assertEqual(len(product.attribute_lines), 2)

    async def test_generate_variants(self):
        """Test variant generation creates all combinations."""
        # Reload product
        product = await get_model("Product").filter(id=self.product.id).first()

        # Generate variants
        result = await product.action_generate_variants()

        # Should create 4 variants (2 colors x 2 sizes)
        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter(product=product).all()
        self.assertEqual(len(variants), 4)

        # Check notification result
        self.assertEqual(result["type"], "notify")
        self.assertIn("4", result["message"])

    async def test_generate_variants_idempotent(self):
        """Test generating variants twice doesn't create duplicates."""
        product = await get_model("Product").filter(id=self.product.id).first()

        # Generate variants twice
        await product.action_generate_variants()
        result = await product.action_generate_variants()

        # Should still have only 4 variants
        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter(product=product).all()
        self.assertEqual(len(variants), 4)

        # Second call should report "all exist". `color` is the key the toast actually
        # reads — `notification_type` was never wired to anything.
        self.assertEqual(result["color"], "blue")

    async def test_variant_name_computed(self):
        """Test variant name is computed from product + attributes."""
        product = await get_model("Product").filter(id=self.product.id).first()
        await product.action_generate_variants()

        ProductVariant = get_model("ProductVariant")
        variant = await ProductVariant.filter(product=product).prefetch_related("attribute_values").first()

        variant = await get_model("ProductVariant").filter(id=variant.id).first()

        # Should contain T-Shirt in the name
        await variant.get_display_name()
        self.assertIn("T-Shirt", variant.display_name or variant.name)

    async def test_default_code_generated(self):
        """Test variant code is auto-generated."""
        product = await get_model("Product").filter(id=self.product.id).first()
        await product.action_generate_variants()

        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter(product=product).all()

        for variant in variants:
            self.assertIsNotNone(variant.default_code)
            self.assertTrue(variant.default_code.startswith("TSHIRT-"))

    async def test_create_variant_manually(self):
        """Test creating a variant manually with an absolute per-variant cost."""
        ProductVariant = get_model("ProductVariant")

        variant = await ProductVariant.create(
            product=self.product,
            cost=5.00,
        )
        await variant.update(attribute_values=[["link", self.red.id], ["link", self.small.id]])

        self.assertIsNotNone(variant.id)
        self.assertEqual(variant.cost, 5.00)

    async def test_variant_pricing(self):
        """Sale price = product base + attribute-value surcharges; cost = the variant's own
        absolute cost (Standard), or the product's when blank."""
        await self.product.update(sale_price=20.00, cost_price=10.00)
        # "Small" carries a +5 surcharge — the composable pricing model.
        await self.small.update(price_extra=5.00)

        ProductVariant = get_model("ProductVariant")
        # A variant with its own absolute cost, and the Small attribute value.
        variant = await ProductVariant.create(product=self.product, cost=12.00)
        await variant.update(attribute_values=[["link", self.small.id]])
        variant = await ProductVariant.filter(id=variant.id).prefetch_related(
            "product", "product__category", "attribute_values"
        ).first()

        self.assertEqual(await variant.get_sale_price(), 25.00)  # 20 base + 5 (Small)
        self.assertEqual(await variant.get_cost_price(), 12.00)  # own absolute cost (Standard)

        # A variant with no own cost inherits the product's.
        plain = await ProductVariant.create(product=self.product)
        plain = await ProductVariant.filter(id=plain.id).prefetch_related(
            "product", "product__category"
        ).first()
        self.assertEqual(await plain.get_cost_price(), 10.00)  # inherits product cost_price


class TestStockLevelWithVariants(TestCase):
    """Test StockLevel model with product variants (variant-centric)."""

    async def setUp(self):
        """Set up test fixtures."""
        Location = get_model("Location")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")

        # Create location
        self.stock_loc = await Location.create(
            name="Stock",
            location_type="Storage",
        )

        # Create product (skip default variant for controlled test setup)
        self.product = await Product.create(
            ctx={"skip_default_variant": True},
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Create attribute and values
        self.color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        self.red = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Red",
        )
        self.blue = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Blue",
        )

        # Create variants manually
        self.red_variant = await ProductVariant.create(product=self.product)
        await self.red_variant.update(attribute_values=[["link", self.red.id]])

        self.blue_variant = await ProductVariant.create(product=self.product)
        await self.blue_variant.update(attribute_values=[["link", self.blue.id]])

    async def test_stock_level_requires_variant(self):
        """Test creating stock level requires product_variant (variant-centric)."""
        StockLevel = get_model("StockLevel")

        # Create stock level with variant (required now)
        stock_level = await StockLevel.create(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity=100,
        )

        self.assertIsNotNone(stock_level.id)
        pv = stock_level.product_variant
        self.assertEqual(pv.id, self.red_variant.id)
        self.assertEqual(stock_level.quantity, 100)

    async def test_separate_stock_levels_per_variant(self):
        """Test that different variants have separate stock_levels."""
        StockLevel = get_model("StockLevel")

        # Add stock for red variant (variant-centric API)
        await StockLevel.update_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity_change=50,
        )

        # Add stock for blue variant
        await StockLevel.update_quantity(
            product_variant=self.blue_variant,
            location=self.stock_loc,
            quantity_change=30,
        )

        # Should have two separate stock levels
        stock_levels = await StockLevel.filter(location=self.stock_loc).all()

        self.assertEqual(len(stock_levels), 2)

        # Check stock levelities
        red_stock_level = next(q for q in stock_levels if q.product_variant.id == self.red_variant.id)
        blue_stock_level = next(q for q in stock_levels if q.product_variant.id == self.blue_variant.id)

        self.assertEqual(red_stock_level.quantity, 50)
        self.assertEqual(blue_stock_level.quantity, 30)

    async def test_get_quantity_by_variant(self):
        """Test getting quantity for specific variant."""
        StockLevel = get_model("StockLevel")

        await StockLevel.update_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity_change=75,
        )

        # Get stock levelity for variant (variant-centric API)
        qty = await StockLevel.get_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
        )

        self.assertEqual(qty, 75)

        # Blue variant should have zero
        blue_qty = await StockLevel.get_quantity(
            product_variant=self.blue_variant,
            location=self.stock_loc,
        )

        self.assertEqual(blue_qty, 0)

    async def test_get_quantity_by_product(self):
        """Test getting aggregate quantity for all variants of a product."""
        StockLevel = get_model("StockLevel")

        # Add stock for both variants
        await StockLevel.update_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity_change=50,
        )
        await StockLevel.update_quantity(
            product_variant=self.blue_variant,
            location=self.stock_loc,
            quantity_change=30,
        )

        # Get aggregate quantity for product
        total_qty = await StockLevel.get_quantity_by_product(
            product=self.product,
            location=self.stock_loc,
        )

        self.assertEqual(total_qty, 80)  # 50 + 30

    async def test_update_quantity_adds_to_existing_variant_stock_level(self):
        """Test update_quantity adds to existing stock level for same variant."""
        StockLevel = get_model("StockLevel")

        # Add initial stock
        await StockLevel.update_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity_change=50,
        )

        # Add more stock
        await StockLevel.update_quantity(
            product_variant=self.red_variant,
            location=self.stock_loc,
            quantity_change=25,
        )

        # Should still be one stock_level with combined quantity
        stock_levels = await StockLevel.filter(
            product_variant=self.red_variant,
            location=self.stock_loc,
        ).all()

        self.assertEqual(len(stock_levels), 1)
        self.assertEqual(stock_levels[0].quantity, 75)


class TestDynamicVariants(TestCase):
    """Test dynamic variant creation mode."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Skip default variant for controlled test setup
        self.product = await Product.create(
            ctx={"skip_default_variant": True},
            name="Custom Laptop",
            default_code="LAPTOP",
            track_inventory=True,
            has_variants=True,
        )

        # Create a "Dynamic" attribute (variants created on demand)
        self.spec_attr = await ProductAttribute.create(
            name="Spec",
            default_create_variant="Dynamic",
        )
        self.spec_8gb = await ProductAttributeValue.create(
            attribute=self.spec_attr,
            name="8GB RAM",
        )
        self.spec_16gb = await ProductAttributeValue.create(
            attribute=self.spec_attr,
            name="16GB RAM",
        )

        # Link to product (skip auto-sync for setup)
        self.spec_line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.spec_attr,
        )
        await self.spec_line.with_ctx(skip_variant_sync=True).update(
            value_ids=[["link", self.spec_8gb.id], ["link", self.spec_16gb.id]]
        )

    async def test_dynamic_attribute_no_auto_variants(self):
        """Test that Dynamic attributes don't auto-generate variants."""
        product = await get_model("Product").filter(id=self.product.id).first()

        # Try to generate - should return warning since no "Always" attributes
        result = await product.action_generate_variants()
        self.assertEqual(result["color"], "orange")

    async def test_mixed_auto_and_dynamic(self):
        """Test product with both Always and Dynamic attributes."""
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Add an "Always" attribute
        color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        red = await ProductAttributeValue.create(attribute=color_attr, name="Red")
        blue = await ProductAttributeValue.create(attribute=color_attr, name="Blue")

        color_line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=color_attr,
        )
        # This will auto-sync and create variants
        await color_line.update(value_ids=[["link", red.id], ["link", blue.id]])

        ProductVariant = get_model("ProductVariant")
        variants = await ProductVariant.filter(product=self.product, active=True).all()

        # Should have 2 variants (Red, Blue) - not 4 (which would include specs)
        self.assertEqual(len(variants), 2)


class TestAutoVariantSync(TestCase):
    """Test automatic variant synchronization when attributes change."""

    async def setUp(self):
        """Set up test fixtures."""
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")

        # Skip default variant for controlled test setup
        self.product = await Product.create(
            ctx={"skip_default_variant": True},
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Create Color attribute
        self.color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        self.red = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Red",
        )
        self.blue = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Blue",
        )
        self.green = await ProductAttributeValue.create(
            attribute=self.color_attr,
            name="Green",
        )

    async def test_auto_create_on_attribute_line_add(self):
        """Test variants are auto-created when attribute line is added."""
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        # Add attribute line with values
        line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await line.update(value_ids=[["link", self.red.id], ["link", self.blue.id]])

        # Variants should be auto-created
        variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(variants), 2)

    async def test_auto_create_on_value_add(self):
        """Test new variant is created when adding a value."""
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        # Create initial setup with 2 colors
        line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await line.update(value_ids=[["link", self.red.id], ["link", self.blue.id]])

        # Should have 2 variants
        variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(variants), 2)

        # Add green color
        await line.update(value_ids=[["link", self.green.id]])

        # Should now have 3 variants
        variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(variants), 3)

    async def test_auto_archive_on_value_remove(self):
        """Test variant is archived when its value is removed."""
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        # Create initial setup with 3 colors
        line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await line.update(value_ids=[["link", self.red.id], ["link", self.blue.id], ["link", self.green.id]])

        # Should have 3 variants
        variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(variants), 3)

        # Find the green variant
        green_variant = None
        for v in variants:
            await v.fetch_related("attribute_values")
            if any(av.id == self.green.id for av in v.attribute_values):
                green_variant = v
                break
        self.assertIsNotNone(green_variant)

        # Remove green color
        await line.update(value_ids=[["unlink", self.green.id]])

        # Should now have 2 active variants
        active_variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(active_variants), 2)

        # Green variant should be archived (not deleted)
        archived_variant = await ProductVariant.filter(id=green_variant.id).include_archived().first()
        self.assertIsNotNone(archived_variant)
        self.assertFalse(archived_variant.active)

    async def test_auto_reactivate_on_value_readd(self):
        """Test archived variant is reactivated when value is re-added."""
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        # Create initial setup
        line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await line.update(value_ids=[["link", self.red.id], ["link", self.blue.id], ["link", self.green.id]])

        # Find and note the green variant ID
        variants = await ProductVariant.filter(product=self.product).prefetch_related("attribute_values").all()
        green_variant_id = None
        for v in variants:
            if any(av.id == self.green.id for av in v.attribute_values):
                green_variant_id = v.id
                break

        # Remove green
        await line.update(value_ids=[["unlink", self.green.id]])

        # Verify archived
        archived = await ProductVariant.filter(id=green_variant_id).include_archived().first()
        self.assertFalse(archived.active)

        # Re-add green
        await line.update(value_ids=[["link", self.green.id]])

        # Should be reactivated (same record, not new)
        reactivated = await ProductVariant.filter(id=green_variant_id).include_archived().first()
        self.assertIsNotNone(reactivated)
        self.assertTrue(reactivated.active)

    async def test_auto_archive_on_line_delete(self):
        """Test all variants are archived when attribute line is deleted."""
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        # Create initial setup
        line = await ProductTemplateAttributeLine.create(
            product=self.product,
            attribute=self.color_attr,
        )
        await line.update(value_ids=[["link", self.red.id], ["link", self.blue.id]])

        # Should have 2 variants
        variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(variants), 2)

        # Delete the attribute line
        await line.delete()

        # All variants should be archived
        active_variants = await ProductVariant.filter(product=self.product, active=True).all()
        self.assertEqual(len(active_variants), 0)

        # But variants still exist (archived)
        all_variants = await ProductVariant.filter(product=self.product).include_archived().all()
        self.assertEqual(len(all_variants), 2)


class TestDefaultVariant(TestCase):
    """Test default variant creation."""

    async def test_product_auto_creates_default_variant(self):
        """Test that creating a product automatically creates a default variant."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # Create product without skip_default_variant
        product = await Product.create(
            name="Simple Product",
            default_code="SIMPLE",
            track_inventory=True,
        )

        # Should have one default variant
        variants = await ProductVariant.filter(product=product).all()
        self.assertEqual(len(variants), 1)

        # Default variant has no attribute values
        variant = variants[0]
        await variant.fetch_related("attribute_values")
        self.assertEqual(len(variant.attribute_values or []), 0)

    async def test_default_variant_name_matches_product(self):
        """Test default variant name is the product name (no attributes)."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        product = await Product.create(
            name="Widget",
            default_code="WIDGET",
            track_inventory=True,
        )

        variant = await ProductVariant.filter(product=product).first()
        variant = await get_model("ProductVariant").filter(id=variant.id).first()

        self.assertEqual(variant.name, "Widget")

    async def test_skip_default_variant_context(self):
        """Test skip_default_variant context prevents auto-creation."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # Create with skip_default_variant context
        product = await Product.create(
            ctx={"skip_default_variant": True},
            name="No Default",
            default_code="NODEF",
            track_inventory=True,
        )

        # Should have no variants
        variants = await ProductVariant.filter(product=product).all()
        self.assertEqual(len(variants), 0)

    async def test_default_variant_archived_when_attributes_added(self):
        """Test default variant is archived when attribute variants are created."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Create product with default variant
        product = await Product.create(
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Should have default variant
        initial_variants = await ProductVariant.filter(product=product).all()
        self.assertEqual(len(initial_variants), 1)
        default_variant_id = initial_variants[0].id

        # Add attribute
        color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        red = await ProductAttributeValue.create(attribute=color_attr, name="Red")
        blue = await ProductAttributeValue.create(attribute=color_attr, name="Blue")

        line = await ProductTemplateAttributeLine.create(
            product=product,
            attribute=color_attr,
        )
        await line.update(value_ids=[["link", red.id], ["link", blue.id]])

        # Default variant should be archived
        default_variant = await ProductVariant.filter(id=default_variant_id).include_archived().first()
        self.assertFalse(default_variant.active)

        # Should have 2 active color variants
        active_variants = await ProductVariant.filter(product=product, active=True).all()
        self.assertEqual(len(active_variants), 2)

    async def test_default_variant_reactivated_when_attributes_removed(self):
        """Test default variant is reactivated when all attributes are removed."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Create product with default variant
        product = await Product.create(
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Get default variant ID
        initial_variants = await ProductVariant.filter(product=product).all()
        default_variant_id = initial_variants[0].id

        # Add attribute
        color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        red = await ProductAttributeValue.create(attribute=color_attr, name="Red")

        line = await ProductTemplateAttributeLine.create(
            product=product,
            attribute=color_attr,
        )
        await line.update(value_ids=[["link", red.id]])

        # Default should be archived
        default_variant = await ProductVariant.filter(id=default_variant_id).include_archived().first()
        self.assertFalse(default_variant.active)

        # Delete the attribute line
        await line.delete()

        # Default variant should be reactivated
        default_variant = await ProductVariant.filter(id=default_variant_id).include_archived().first()
        self.assertTrue(default_variant.active)


class TestProductArchiveCascade(TestCase):
    """Test archive cascade from Product to Variants."""

    async def test_archive_product_archives_variants(self):
        """Test archiving a product archives all its variants."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Create product with variants
        product = await Product.create(
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Add attribute and generate variants
        color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        red = await ProductAttributeValue.create(attribute=color_attr, name="Red")
        blue = await ProductAttributeValue.create(attribute=color_attr, name="Blue")

        line = await ProductTemplateAttributeLine.create(
            product=product,
            attribute=color_attr,
        )
        await line.update(value_ids=[["link", red.id], ["link", blue.id]])

        # Should have active variants
        active_before = await ProductVariant.filter(product=product, active=True).count()
        self.assertEqual(active_before, 2)

        # Archive the product
        await product.update(active=False)

        # All variants should be archived
        active_after = await ProductVariant.filter(product=product, active=True).count()
        self.assertEqual(active_after, 0)

        # Variants still exist (just archived)
        all_variants = await ProductVariant.filter(product=product).include_archived().count()
        self.assertEqual(all_variants, 3)  # 2 color + 1 archived default

    async def test_unarchive_product_restores_valid_variants(self):
        """Test unarchiving a product restores the correct variants."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        ProductTemplateAttributeLine = get_model("ProductTemplateAttributeLine")

        # Create product with variants
        product = await Product.create(
            name="T-Shirt",
            default_code="TSHIRT",
            track_inventory=True,
            has_variants=True,
        )

        # Add attribute
        color_attr = await ProductAttribute.create(
            name="Color",
            default_create_variant="Always",
        )
        red = await ProductAttributeValue.create(attribute=color_attr, name="Red")
        blue = await ProductAttributeValue.create(attribute=color_attr, name="Blue")

        line = await ProductTemplateAttributeLine.create(
            product=product,
            attribute=color_attr,
        )
        await line.update(value_ids=[["link", red.id], ["link", blue.id]])

        # Archive then unarchive
        await product.update(active=False)
        await product.update(active=True)

        # Color variants should be reactivated
        active_variants = await ProductVariant.filter(product=product, active=True).all()
        self.assertEqual(len(active_variants), 2)

        # Verify they're the color variants (not the default)
        for v in active_variants:
            await v.fetch_related("attribute_values")
            self.assertGreater(len(v.attribute_values or []), 0)

    async def test_unarchive_simple_product_restores_default(self):
        """Test unarchiving a simple product (no attributes) restores default variant."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        # Create simple product (no variants config)
        product = await Product.create(
            name="Simple",
            default_code="SIMPLE",
            track_inventory=True,
        )

        # Should have default variant
        default_variant = await ProductVariant.filter(product=product).first()
        self.assertTrue(default_variant.active)

        # Archive product
        await product.update(active=False)

        # Default should be archived
        default_variant = await ProductVariant.filter(product=product).include_archived().first()
        self.assertFalse(default_variant.active)

        # Unarchive product
        await product.update(active=True)

        # Default should be restored
        default_variant = await ProductVariant.filter(product=product).include_archived().first()
        self.assertTrue(default_variant.active)
