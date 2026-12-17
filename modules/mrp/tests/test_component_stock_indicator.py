# SPDX-License-Identifier: Apache-2.0
"""A draft order's components carry the same stock indicator as a quote's lines.

One calculation (`Warehouse.stock_availability`) answers both, at the order's warehouse:
status against the required quantity, and — when short — when supply is expected, an open
manufacturing order for a made-in-house component included.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k test_component_stock_indicator
"""

from fullfinity.engine.base import get_model, RecordList
from fullfinity.engine.testing import TestCase


class TestComponentStockIndicator(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        self.currency = await get_model("Currency").filter(name="USD").first()
        company = await get_model("Company").create(name="Indicator Co", currency=self.currency)
        self.warehouse = await get_model("Warehouse").create(
            name="Indicator WH", code="IND-WH", company=company
        )
        await self.warehouse.fetch_related("location_stock")
        self.unit = await get_model("UoM").filter(identifier="uom_unit").first()

        def make(name):
            return Product.create(name=name, track_inventory=True, uom=self.unit, company=company)

        part = await make("Indicator Part")
        sub = await make("Indicator Sub-assembly")
        finished = await make("Indicator Finished")
        self.part_v = await ProductVariant.filter(product=part.id).first()
        self.sub_v = await ProductVariant.filter(product=sub.id).first()
        self.finished_v = await ProductVariant.filter(product=finished.id).first()

        await get_model("StockLevel").update_quantity(
            product_variant=self.part_v, location=self.warehouse.location_stock, quantity_change=3
        )
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        self.bom = (await Bom.create(product=finished.id, quantity=1.0))[0]
        await BomLine.create(bom=self.bom.id, component_variant=self.part_v.id, quantity=5.0)
        await BomLine.create(bom=self.bom.id, component_variant=self.sub_v.id, quantity=1.0)
        self.sub_bom = (await Bom.create(product=sub.id, quantity=1.0))[0]
        await BomLine.create(bom=self.sub_bom.id, component_variant=self.part_v.id, quantity=1.0)

    async def _draft_lines(self):
        mo = await get_model("ManufacturingOrder").new({
            "product_variant": self.finished_v.id, "warehouse": self.warehouse.id,
            "currency": self.currency.id, "quantity": 1.0,
        })
        mo.bom = self.bom
        await mo.on_bom_change()
        lines = list(mo.lines)
        await RecordList(lines).hydrate_calculated_fields(only_fields={"stock_summary"})
        return {line.product_variant.id: line.stock_summary for line in lines}

    @staticmethod
    def _row(summary, label):
        return next((row["value"] for row in summary["rows"] if row["label"] == label), None)

    async def test_short_component_is_partial_with_its_figures(self):
        summary = (await self._draft_lines())[self.part_v.id]
        self.assertEqual(summary["status"], "Partial")
        self.assertEqual(summary["color"], "orange")
        self.assertEqual(self._row(summary, "Available"), 3.0)
        self.assertEqual(summary["uom"], self.unit.name)

    async def test_an_open_order_for_a_made_component_is_its_expected_supply(self):
        MO = get_model("ManufacturingOrder")
        sub_order = (await MO.create(
            product_variant=self.sub_v.id, bom=self.sub_bom.id, quantity=1.0,
            warehouse=self.warehouse.id, currency=self.currency.id,
        ))[0]
        # The order schedules itself; its own finish date is when the sub-assembly arrives.
        sub_order = await MO.filter(id=sub_order.id).get()
        self.assertIsNotNone(sub_order.scheduled_end)
        summary = (await self._draft_lines())[self.sub_v.id]
        self.assertEqual(summary["status"], "Out of Stock")
        self.assertEqual(self._row(summary, "Expected"), sub_order.scheduled_end.date().isoformat())
