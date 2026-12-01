# SPDX-License-Identifier: Apache-2.0
"""Stock value is kept to the company currency's precision — three decimals for a dinar.

Cost layers rounded every value to cents whatever the currency, so a Bahraini company's layers
dropped the mils its ledger kept and stock never agreed with the books (found by the
simulated-company proofs, tests/book_proofs.py `stock_vs_books` on a BHD company).

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_cost_layer_currency_precision
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestCostLayerCurrencyPrecision(TestCase):
    async def test_dinar_stock_is_valued_to_the_mil(self):
        sfx = uuid.uuid4().hex[:6]
        Currency = get_model("Currency")
        bhd = await Currency.filter(name="BHD").include_archived().first()
        if bhd is None:
            bhd = (await Currency.create(name="BHD", symbol="BD", rounding=0.001))[0]
        self.assertAlmostEqual(float(bhd.rounding), 0.001, places=6)
        company = (await get_model("Company").create(name=f"Mil Co {sfx}", currency=bhd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(
                name=f"MC {sfx}", code=f"M{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        stock = warehouse.location_stock
        Location = get_model("Location")
        supplier = await Location.filter(location_type="Supplier").first()
        customer = await Location.filter(location_type="Customer").first()
        CostLayer = get_model("CostLayer")
        Move = get_model("TransferMove")
        for method in ("FIFO", "Average"):
            category = (await get_model("ProductCategory").create(
                name=f"MC {method} {sfx}", costing_method=method))[0]
            with as_company(company.id):
                product = (await get_model("Product").create(
                    name=f"MC {method} {sfx}", default_code=f"MC-{method}-{sfx}", track_inventory=True,
                    tracking="None", category=category.id, cost_price=1.0, company=company.id,
                ))[0]
                variant = await get_model("ProductVariant").filter(product=product.id).first()
                await Move.record(product_variant=variant, quantity=3, source_location=supplier,
                                  dest_location=stock, move_type="Receipt", unit_cost=1.2345, origin="test")
                await Move.record(product_variant=variant, quantity=1, source_location=stock,
                                  dest_location=customer, move_type="Delivery", origin="test")
                layers = await CostLayer.filter(product_variant=variant.id).order_by("id").all()
                # 3 × 1.2345 = 3.7035 → 3.704 (not 3.70); one unit out at 1.235 (not 1.23).
                self.assertAlmostEqual(layers[0].total_cost, 3.704, places=6, msg=method)
                issued = -sum(l.total_cost for l in layers[1:] if l.quantity <= 0)
                self.assertAlmostEqual(issued, 1.235 if method == "FIFO" else 1.235, places=6, msg=method)
                held = sum(l.remaining_value for l in layers if l.remaining_qty > 0)
                book = sum(l.total_cost for l in layers)
                self.assertAlmostEqual(held, book, places=6, msg=method)
                self.assertAlmostEqual(book, 2.469, places=6, msg=method)
