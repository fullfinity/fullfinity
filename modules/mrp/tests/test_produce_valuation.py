# SPDX-License-Identifier: Apache-2.0
"""What comes off the line is worth what went into it.

Producing used to value the finished goods at the product's master cost — nothing, for a
product that is only ever made — while the components' value moved into the production
location and stayed there. Every order left a work-in-progress balance behind that nothing
ever cleared, and the finished goods later shipped at a cost of sales of zero. Found by the
simulated-company book proofs (tests/book_proofs.py, `stock_vs_books`): after one month the
production location held 2,835.00 of value with no order open.

Run:
    ./fullfinity-server -c config.yaml test --module mrp -k test_produce_valuation
"""
import uuid

from fullfinity.engine.base import as_company, get_model
from fullfinity.engine.testing import TestCase


class TestProduceValuation(TestCase):
    async def _setup(self, finished_costing):
        sfx = uuid.uuid4().hex[:6]
        usd = await get_model("Currency").filter(name="USD").first()
        company = (await get_model("Company").create(name=f"Produce Value {sfx}", currency=usd.id))[0]
        warehouse = await get_model("Warehouse").main_for_company(company.id)
        if warehouse is None:
            warehouse = (await get_model("Warehouse").create(name=f"PV {sfx}", code=f"P{sfx[:4]}", company=company.id))[0]
        await warehouse.fetch_related("location_stock")
        Category = get_model("ProductCategory")
        fifo = (await Category.create(name=f"PV FIFO {sfx}", costing_method="FIFO"))[0]
        finished_cat = (await Category.create(name=f"PV Finished {sfx}", costing_method=finished_costing))[0]
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        with as_company(company.id):
            frame = (await Product.create(name=f"PV Frame {sfx}", default_code=f"PVF-{sfx}", track_inventory=True,
                                          tracking="None", category=fifo.id, cost_price=90.0, company=company.id))[0]
            top = (await Product.create(name=f"PV Top {sfx}", default_code=f"PVT-{sfx}", track_inventory=True,
                                        tracking="None", category=fifo.id, cost_price=45.0, company=company.id))[0]
            kit = (await Product.create(name=f"PV Kit {sfx}", default_code=f"PVK-{sfx}", track_inventory=True,
                                        tracking="None", category=finished_cat.id, cost_price=0.0, company=company.id))[0]
            frame_v = await Variant.filter(product=frame.id).first()
            top_v = await Variant.filter(product=top.id).first()
            kit_v = await Variant.filter(product=kit.id).first()
            bom = (await get_model("Bom").create(product=kit.id, quantity=1.0))[0]
            await get_model("BomLine").create(bom=bom.id, component_variant=frame_v.id, quantity=1.0)
            await get_model("BomLine").create(bom=bom.id, component_variant=top_v.id, quantity=2.0)
            Move = get_model("TransferMove")
            # Bought at prices that differ from the master cost: the output must follow
            # what the components actually cost.
            await Move.record(product_variant=frame_v, quantity=10, dest_location=warehouse.location_stock,
                              move_type="Adjustment", unit_cost=100.0, origin="test")
            await Move.record(product_variant=top_v, quantity=20, dest_location=warehouse.location_stock,
                              move_type="Adjustment", unit_cost=40.0, origin="test")
        return company, warehouse, usd, bom, kit_v

    async def _produce(self, company, warehouse, usd, bom, kit_v, qty):
        MO = get_model("ManufacturingOrder")
        with as_company(company.id):
            mo = (await MO.create(product_variant=kit_v.id, bom=bom.id, quantity=qty,
                                  warehouse=warehouse.id, currency=usd.id, company=company.id))[0]
            await mo.action_confirm()
            mo = await MO.filter(id=mo.id).get()
            wizard = await get_model("ProduceWizard").new({"manufacturing_order": mo.id, "quantity": qty})
            await wizard.action_produce()
            mo = await MO.filter(id=mo.id).get()
        self.assertEqual(mo.state, "Done")
        return mo

    async def test_fifo_output_carries_the_component_cost(self):
        company, warehouse, usd, bom, kit_v = await self._setup("FIFO")
        await self._produce(company, warehouse, usd, bom, kit_v, 3)
        CostLayer = get_model("CostLayer")
        with as_company(company.id):
            stock_value = float(await CostLayer.filter(
                company=company.id, product_variant=kit_v.id, location=warehouse.location_stock.id
            ).sum("total_cost"))
            await warehouse.fetch_related("location_stock")
            production = await get_model("Location").filter(location_type="Production").all()
            held = float(await CostLayer.filter(
                company=company.id, location__in=[loc.id for loc in production]).sum("total_cost"))
        # 3 kits × (1 frame at 100 + 2 tops at 40)
        self.assertAlmostEqual(stock_value, 3 * 180.0, places=2)
        self.assertAlmostEqual(held, 0.0, places=2, msg="value left behind in the production location")
        await self._assert_production_settled(company)

    async def _assert_production_settled(self, company):
        """Nothing of the run stays at production: per variant, no value, no open layer,
        no quantity — the components were used up and the goods made were received."""
        from fullfinity.engine.Q import Sum
        CostLayer = get_model("CostLayer")
        with as_company(company.id):
            rows = await (
                CostLayer.filter(company=company.id, location__location_type="Production").order_by()
                .annotate(book=Sum("total_cost"), held=Sum("remaining_value"),
                          qty=Sum("quantity"), open_qty=Sum("remaining_qty"))
                .group_by("product_variant__id").all()
            )
        self.assertTrue(rows)
        for row in rows:
            self.assertAlmostEqual(float(row["book"]), 0.0, places=2, msg=row)
            self.assertAlmostEqual(float(row["held"]), 0.0, places=2, msg=row)
            self.assertAlmostEqual(float(row["qty"]), 0.0, places=3, msg=row)
            self.assertAlmostEqual(float(row["open_qty"]), 0.0, places=3, msg=row)

    async def test_average_output_carries_the_component_cost(self):
        company, warehouse, usd, bom, kit_v = await self._setup("Average")
        await self._produce(company, warehouse, usd, bom, kit_v, 2)
        with as_company(company.id):
            stock_value = float(await get_model("CostLayer").filter(
                company=company.id, product_variant=kit_v.id, location=warehouse.location_stock.id
            ).sum("total_cost"))
        self.assertAlmostEqual(stock_value, 2 * 180.0, places=2)
        await self._assert_production_settled(company)

    async def test_standard_output_stays_at_standard(self):
        """A Standard product is carried at its standard, whatever the run cost: the
        difference leaves stock as the production variance instead of being folded into
        the goods — over standard and under it."""
        for standard, expected_drop in ((150.0, 3 * 30.0), (200.0, 3 * -20.0)):
            company, warehouse, usd, bom, kit_v = await self._setup("Standard")
            await get_model("Product").filter(id=kit_v.product_id).update(cost_price=standard)
            CostLayer = get_model("CostLayer")
            with as_company(company.id):
                before = float(await CostLayer.filter(company=company.id).sum("total_cost"))
            await self._produce(company, warehouse, usd, bom, kit_v, 3)
            with as_company(company.id):
                rows = await CostLayer.filter(
                    company=company.id, product_variant=kit_v.id, location=warehouse.location_stock.id
                ).values_list("total_cost", "remaining_qty", "remaining_value").all()
                after = float(await CostLayer.filter(company=company.id).sum("total_cost"))
            self.assertAlmostEqual(sum(float(r[0]) for r in rows), 3 * standard, places=2)
            self.assertAlmostEqual(sum(float(r[1]) for r in rows), 3.0, places=3)
            self.assertAlmostEqual(sum(float(r[2]) for r in rows), 3 * standard, places=2)
            # Components worth 3 × 180 went in; 3 kits at standard came out.
            self.assertAlmostEqual(before - after, expected_drop, places=2)
            await self._assert_production_settled(company)
