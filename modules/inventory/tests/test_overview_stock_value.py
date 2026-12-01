# SPDX-License-Identifier: Apache-2.0
"""The Inventory overview's stock value is the stock's BOOK value.

It used to multiply each stock level's quantity by the level's own `unit_cost`, a field the
stock moves never write — so every unit received through a transfer was worth nothing on the
overview, and "Total Stock Value" read 0.00 for a warehouse full of stock while the stock
valuation account said otherwise. Found by the simulated-company book proofs
(tests/book_proofs.py, `stock_vs_books`).

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_overview_stock_value
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.context import env_ctx
from fullfinity.engine.testing import TestCase


class TestOverviewStockValue(TestCase):
    async def test_received_stock_is_valued_at_its_cost(self):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Overview Value {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"OV {sfx}", code=f"O{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        category = (await get_model("ProductCategory").create(name=f"OV FIFO {sfx}", costing_method="FIFO"))[0]
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"OV Widget {sfx}", default_code=f"OV-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=7.0, company=company.id,
            ))[0]
            variant = await get_model("ProductVariant").filter(product=product.id).first()
            Move = get_model("TransferMove")
            await Move.record(product_variant=variant, quantity=5, dest_location=warehouse.location_stock,
                              move_type="Adjustment", unit_cost=10.0, origin="test")
            await Move.record(product_variant=variant, quantity=3, dest_location=warehouse.location_stock,
                              move_type="Adjustment", unit_cost=12.0, origin="test")

            kpis = await get_model("InventoryOverview")._compute_all_kpis(env_ctx.get(), company_ids=[company.id])

        self.assertAlmostEqual(kpis["total_stock_value"], 5 * 10.0 + 3 * 12.0, places=2)
        top = {row["id"]: row for row in kpis["top_products"]}
        self.assertIn(product.id, top)
        self.assertAlmostEqual(top[product.id]["value"], 86.0, places=2)
        self.assertAlmostEqual(top[product.id]["qty"], 8.0, places=2)
