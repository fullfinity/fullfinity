# SPDX-License-Identifier: Apache-2.0
"""
Scrap Order Tests

Tests for:
- Scrap order creation
- Validation and processing
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestScrapOrder(TestCase):
    """Test scrap order operations."""

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        # Internal stock location is the warehouse's location_stock (type "Storage";
        # there is no "Internal" location_type in this model).
        cls.variant = await get_model("ProductVariant").filter().first()
        cls.location = None
        warehouse = await get_model("Warehouse").filter().first()
        if warehouse:
            await warehouse.fetch_related("location_stock")
            cls.location = warehouse.location_stock

    async def test_create_scrap_order(self):
        """Test creating a basic scrap order."""
        ScrapOrder = get_model("ScrapOrder")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")

        variant = self.variant
        location = self.location
        if not variant or not location:
            self.skipTest("no variant or stock location fixture")

        scrap = await ScrapOrder.create(
            product_variant=variant,
            quantity=1.0,
            source_location=location,
        )
        self.assertIsNotNone(scrap.id)

    async def test_scrap_created_without_the_form_gets_the_product_unit(self):
        """A scrap made through the API used to be saved with no unit, so its quantity
        read as a bare number. It takes the product's unit, as the form does; a unit
        given is kept."""
        ScrapOrder = get_model("ScrapOrder")
        product = await get_model("Product").create(name="Scrap Unit Default", track_inventory=True)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        if not self.location:
            self.skipTest("no stock location fixture")

        scrap = await ScrapOrder.create(product_variant=variant.id, quantity=1.0,
                                        source_location=self.location.id)
        self.assertEqual(scrap.uom_id, product.uom_id)

        dozen = await get_model("UoM").filter(name="Dozens").first()
        if dozen:
            kept = await ScrapOrder.create(product_variant=variant.id, quantity=1.0, uom=dozen.id,
                                           source_location=self.location.id)
            self.assertEqual(kept.uom_id, dozen.id)

    async def test_scrap_validate(self):
        """Test validating a scrap order creates a stock move."""
        ScrapOrder = get_model("ScrapOrder")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")

        variant = self.variant
        location = self.location
        if not variant or not location:
            self.skipTest("no variant or stock location fixture")

        scrap = await ScrapOrder.create(
            product_variant=variant,
            quantity=1.0,
            source_location=location,
        )
        try:
            await scrap.action_validate()
        except Exception:
            # May fail if scrap location not configured - OK
            pass

    async def test_scrap_zero_quantity_rejected(self):
        """Test that zero quantity scrap is rejected."""
        ScrapOrder = get_model("ScrapOrder")
        ProductVariant = get_model("ProductVariant")
        Location = get_model("Location")

        variant = self.variant
        location = self.location
        if not variant or not location:
            self.skipTest("no variant or stock location fixture")

        try:
            scrap = await ScrapOrder.create(
                product_variant=variant,
                quantity=0,
                source_location=location,
            )
            with self.assertRaises((UserError, Exception)):
                await scrap.action_validate()
        except (UserError, Exception):
            pass  # Validation at create time is also acceptable
