# SPDX-License-Identifier: Apache-2.0
"""On Hand counts stock we HAVE — never the virtual counterpart a move booked against.

Producing 22 units leaves +22 in Stock and −22 at the warehouse's Production location,
which sits inside the warehouse. On Hand summed every StockLevel row of the product, so
each finished unit cancelled out against its own production: the product form read
"On Hand 0, Available −22" while a delivery held all 22 from Stock.

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_on_hand_physical_only
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestOnHandPhysicalOnly(TestCase):
    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        self.company = (await get_model("Company").create(name=f"OnHand {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(self.company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(
                name=f"OH {sfx}", code=f"O{sfx[:4]}", company=self.company.id))[0]
        await warehouse.fetch_related("location_stock")
        self.stock = warehouse.location_stock
        # Inside the warehouse, as a standard warehouse's own Production location is.
        self.production = (await get_model("Location").create(
            name=f"OH Production {sfx}", location_type="Production", warehouse=warehouse.id))[0]
        with as_company(self.company.id):
            self.product = (await get_model("Product").create(
                name=f"OH Desk {sfx}", track_inventory=True, tracking="None",
                cost_price=10.0, company=self.company.id))[0]
            self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
            # What a finished manufacturing order books: production → stock.
            await get_model("TransferMove").record(
                product_variant=self.variant, quantity=22, source_location=self.production,
                dest_location=self.stock, move_type="Internal", unit_cost=10.0, origin="MO-test")

    async def test_the_production_row_exists(self):
        """The premise — otherwise the assertions below prove nothing."""
        level = await get_model("StockLevel").filter(
            product_variant=self.variant.id, location=self.production.id).first()
        self.assertIsNotNone(level)
        self.assertEqual(level.quantity, -22)

    async def test_variant_on_hand_ignores_production(self):
        with as_company(self.company.id):
            variant = await get_model("ProductVariant").filter(id=self.variant.id).first()
        self.assertEqual(variant.qty_on_hand, 22)
        self.assertEqual(variant.qty_available, 22)

    async def test_product_on_hand_ignores_production(self):
        with as_company(self.company.id):
            product = await get_model("Product").filter(id=self.product.id).first()
        self.assertEqual(product.qty_on_hand, 22)
        self.assertEqual(product.qty_available, 22)

    async def test_kit_counts_its_components_physical_stock(self):
        with as_company(self.company.id):
            kit = (await get_model("Product").create(
                name=f"OH Kit {uuid.uuid4().hex[:6]}", is_kit=True))[0]
            bom = await get_model("Bom").create(product=kit, quantity=1.0)
            await get_model("BomLine").create(bom=bom, component_variant=self.variant, quantity=2.0)
            kit_variant = await get_model("ProductVariant").filter(product=kit.id).first()
            on_hand, available = await kit_variant.kit_quantities()
        self.assertEqual(on_hand, 11)
        self.assertEqual(available, 11)
