from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestLocation(TestCase):
    """Test Location model."""

    async def test_create_location(self):
        """Test creating a location."""
        Location = get_model("Location")

        location = await Location.create(
            name="Stock Room A",
            location_type="Storage",
        )

        self.assertIsNotNone(location.id)
        self.assertEqual(location.name, "Stock Room A")
        self.assertEqual(location.location_type, "Storage")

    async def test_location_hierarchy(self):
        """Test location parent-child hierarchy."""
        Location = get_model("Location")

        parent = await Location.create(
            name="Warehouse Zone",
            location_type="Group",
        )

        child = await Location.create(
            name="Shelf A",
            location_type="Storage",
            parent=parent,
        )

        await child.fetch_related("parent")
        self.assertEqual(child.parent.id, parent.id)

    async def test_location_complete_name(self):
        """Test computed complete_name for nested locations."""
        Location = get_model("Location")

        parent = await Location.create(
            name="Zone A",
            location_type="Group",
        )

        child = await Location.create(
            name="Shelf 1",
            location_type="Storage",
            parent=parent,
        )

        # Reload to get computed field
        child = await Location.filter(id=child.id).first()
        self.assertIn("Zone A", child.complete_name)
        self.assertIn("Shelf 1", child.complete_name)

    async def test_location_type_types(self):
        """Test different location types."""
        Location = get_model("Location")

        storage = await Location.create(name="Storage Loc", location_type="Storage")
        supplier = await Location.create(name="Supplier Loc", location_type="Supplier")
        customer = await Location.create(name="Customer Loc", location_type="Customer")
        adjustment = await Location.create(name="Adjustment", location_type="Adjustment")
        group = await Location.create(name="Container", location_type="Group")

        self.assertTrue(storage.is_storage_location())
        self.assertFalse(supplier.is_storage_location())
        self.assertTrue(supplier.is_logical_location())
        self.assertTrue(customer.is_logical_location())
        self.assertTrue(adjustment.is_logical_location())
        self.assertFalse(group.is_storage_location())

    async def test_scrap_location(self):
        """Test scrap location flag."""
        Location = get_model("Location")

        scrap = await Location.create(
            name="Scrap",
            location_type="Disposal",
            is_scrap=True,
        )

        self.assertTrue(scrap.is_scrap)
        self.assertEqual(scrap.location_type, "Disposal")


class TestWarehouse(TestCase):
    """Test Warehouse model."""

    async def test_create_warehouse_auto_locations(self):
        """Test that creating a warehouse auto-creates default locations."""
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company")

        warehouse = await Warehouse.create(
            name="Main Warehouse",
            code="MAIN",
            company=company,
        )

        self.assertIsNotNone(warehouse.id)
        self.assertEqual(warehouse.name, "Main Warehouse")
        self.assertEqual(warehouse.code, "MAIN")

        # Check auto-created locations
        await warehouse.fetch_related("location_root", "location_stock")
        self.assertIsNotNone(warehouse.location_root)
        self.assertIsNotNone(warehouse.location_stock)
        self.assertEqual(warehouse.location_root.location_type, "Group")
        self.assertEqual(warehouse.location_stock.location_type, "Storage")

    async def test_warehouse_code_unique_per_company(self):
        """Test that warehouse code must be unique per company."""
        Warehouse = get_model("Warehouse")
        Company = get_model("Company")

        company = await Company.create(name="Test Company 2")

        await Warehouse.create(
            name="Warehouse A",
            code="UNIQUE-WH",
            company=company,
        )

        with self.assertRaises(Exception):
            await Warehouse.create(
                name="Warehouse B",
                code="UNIQUE-WH",
                company=company,
            )
