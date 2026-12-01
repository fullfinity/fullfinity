# SPDX-License-Identifier: Apache-2.0
"""Under Average costing, consumption takes the average and a vendor return takes the cost
the goods came in at — never the value an open layer happens to carry.

An open Average layer's remaining value is the pool's book spread over the units on hand
(`CostLayer._restate_average_pool`), not what those units cost. Found by the independent
costing proof (tests/book_proofs.py, `costing_math`), which rebuilds every valuation from the
source documents:

- components moved into production were carried there at the oldest layers' spread value, so
  a kit made of five tops averaging 43.02 was costed at the 45.00 the opening layer still held;
- a vendor return left at the spread value (29.63 for two lamps received at 14.435), leaving
  0.76 on GR/IR that the receipt credited at 28.87.

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_average_consumption_and_returns
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestAverageConsumptionAndReturns(TestCase):
    async def _setup(self, tag):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Avg {tag} {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(
                name=f"AC {sfx}", code=f"C{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        Location = get_model("Location")
        self.company = company
        TransferType = get_model("TransferType")
        self.in_type = await TransferType.filter(warehouse=warehouse.id, move_type="Receipt").first()
        self.out_type = await TransferType.filter(warehouse=warehouse.id, move_type="Delivery").first()
        self.stock = warehouse.location_stock
        self.supplier = await Location.filter(location_type="Supplier").first()
        self.customer = await Location.filter(location_type="Customer").first()
        self.production = (await Location.create(
            name=f"AC Production {sfx}", location_type="Production"))[0]
        category = (await get_model("ProductCategory").create(
            name=f"AC Avg {sfx}", costing_method="Average"))[0]
        with as_company(company.id):
            product = (await get_model("Product").create(
                name=f"AC Top {sfx}", default_code=f"AC-{sfx}", track_inventory=True,
                tracking="None", category=category.id, cost_price=45.0, company=company.id,
            ))[0]
            self.variant = await get_model("ProductVariant").filter(product=product.id).first()

    async def _record(self, qty, source, dest, move_type, unit_cost=None, transfer=None):
        return await get_model("TransferMove").record(
            product_variant=self.variant, quantity=qty, source_location=source, dest_location=dest,
            move_type=move_type, unit_cost=unit_cost, origin="test", transfer=transfer,
        )

    async def _value(self, move):
        rows = await get_model("CostLayer").filter(transfer_move=move.id, location=move.location_from_id).all()
        return -round(sum(r.total_cost for r in rows), 2)

    async def _spread_the_pool(self):
        # 10 at 45 and 10 at 41, then 5 delivered at the average (43): the delivery releases
        # the oldest layer's own 45s, and the difference is spread over what is left — so the
        # oldest layer no longer carries the average.
        await self._record(10, self.supplier, self.stock, "Receipt", unit_cost=45.0)
        await self._record(10, self.supplier, self.stock, "Receipt", unit_cost=41.0)
        await self._record(5, self.stock, self.customer, "Delivery")

    async def test_consumption_into_production_takes_the_average(self):
        await self._setup("consume")
        CostLayer = get_model("CostLayer")
        with as_company(self.company.id):
            await self._spread_the_pool()
            average = round(await self.variant.get_cost_price(), 4)
            self.assertAlmostEqual(average, 43.0, places=4)
            move = await self._record(5, self.stock, self.production, "Internal")
            self.assertAlmostEqual(await self._value(move), round(5 * average, 2), places=2)
            # What arrived in production is exactly what left stock, and stock keeps its book.
            at_production = float(await CostLayer.filter(
                product_variant=self.variant.id, location=self.production.id).sum("total_cost"))
            self.assertAlmostEqual(at_production, 215.0, places=2)
            stock = CostLayer.filter(product_variant=self.variant.id, location=self.stock.id)
            self.assertAlmostEqual(float(await stock.sum("total_cost")), 10 * 43.0, places=2)
            self.assertAlmostEqual(float(await stock.sum("remaining_value")), 10 * 43.0, places=2)

    async def test_vendor_return_leaves_at_the_receipt_cost(self):
        await self._setup("return")
        CostLayer = get_model("CostLayer")
        Transfer = get_model("Transfer")
        with as_company(self.company.id):
            await self._spread_the_pool()
            receipt = (await Transfer.create(
                transfer_type=self.in_type.id, source_location=self.supplier, dest_location=self.stock,
                origin="AC receipt"))[0]
            await self._record(10, self.supplier, self.stock, "Receipt", unit_cost=47.0, transfer=receipt)
            # Another delivery at the average spreads its difference over the new receipt too.
            await self._record(3, self.stock, self.customer, "Delivery")
            spread = await CostLayer.filter(transfer=receipt.id, quantity__gt=0).first()
            self.assertTrue(abs(spread.remaining_value - 470.0) > 0.005, spread.remaining_value)
            back = (await Transfer.create(
                transfer_type=self.out_type.id, source_location=self.stock, dest_location=self.supplier,
                is_return=True,
                return_transfer=receipt.id, origin="AC return"))[0]
            move = await self._record(2, self.stock, self.supplier, "Internal", transfer=back)
            # The two units go back at the 47.00 they were received at, not the pool's spread.
            self.assertAlmostEqual(await self._value(move), 94.0, places=2)
            layers = CostLayer.filter(product_variant=self.variant.id, company=self.company.id)
            self.assertAlmostEqual(
                float(await layers.sum("remaining_value")), float(await layers.sum("total_cost")), places=2)

    async def test_a_return_states_the_cost_it_came_back_at(self):
        """4 delivered at the average 10.00; the average then moves to 15.00 (10 more in at
        20.00 against 6 left at 10.00: 60 + 200 = 260 / 16 = 16.25 — anything but 10). The
        4 sent back re-enter at the 10.00 they left at, and the return's move says 10.00,
        not the product's cost of the day it was recorded."""
        await self._setup("restate")
        Transfer = get_model("Transfer")
        TransferMove = get_model("TransferMove")
        with as_company(self.company.id):
            await self._record(10, self.supplier, self.stock, "Receipt", unit_cost=10.0)
            delivery = (await Transfer.create(
                transfer_type=self.out_type.id, source_location=self.stock, dest_location=self.customer,
                origin="AC delivery"))[0]
            await self._record(4, self.stock, self.customer, "Delivery", transfer=delivery)
            await self._record(10, self.supplier, self.stock, "Receipt", unit_cost=20.0)
            back = (await Transfer.create(
                transfer_type=self.in_type.id, source_location=self.customer, dest_location=self.stock,
                is_return=True, return_transfer=delivery.id, origin="AC customer return"))[0]
            move = await self._record(4, self.customer, self.stock, "Internal", transfer=back)
            move = await TransferMove.filter(id=move.id).first()
            self.assertAlmostEqual(move.unit_cost, 10.0, places=4)
            layers = await get_model("CostLayer").filter(transfer_move=move.id).values_list("total_cost", flat=True).all()
            self.assertAlmostEqual(sum(float(v) for v in layers), 40.0, places=2)
