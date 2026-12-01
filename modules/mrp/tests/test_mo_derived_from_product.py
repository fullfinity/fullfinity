# SPDX-License-Identifier: Apache-2.0
"""A manufacturing order is complete however it is raised.

The bill, the unit and the three locations were filled in by form effects, so an order
created through the API with only a product and a quantity was refused ("Bill of
Materials: this field is required"). They are the order's own derivation now — the bill
from the product (`Bom.find_production_bom`, the same resolver the form used), the
locations from the warehouse — kept when given, re-derived when what they follow changes.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_mo_derived_from_product"
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestOrderDerivedFromProduct(MRPTestBase):

    async def _mo(self, **vals):
        MO = get_model("ManufacturingOrder")
        mo = (await MO.create(**vals))[0]
        return await MO.filter(id=mo.id).first()

    async def test_an_order_raised_with_only_product_and_quantity_is_complete(self):
        await self.finished_product.fetch_related("uom")
        mo = await self._mo(
            product_variant=self.finished_variant.id, quantity=2.0, warehouse=self.warehouse.id,
        )
        self.assertEqual(mo.bom_id, self.bom.id)
        self.assertEqual(mo.uom_id, self.finished_product.uom.id)
        self.assertEqual(mo.source_location_id, self.stock_location.id)
        self.assertEqual(mo.dest_location_id, self.stock_location.id)
        self.assertEqual(mo.production_location_id, self.production_location.id)

        await mo.action_confirm()
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).prefetch_related("lines").first()
        self.assertEqual(mo.state, "Confirmed")
        self.assertEqual(len(mo.lines), 2)

    async def test_a_given_bill_and_location_are_kept(self):
        other_bill = (await get_model("Bom").create(
            product=self.finished_product, quantity=1.0, sequence=99,
        ))[0]
        shelf = (await get_model("Location").create(
            name="MO Derived Shelf", location_type="Storage", parent=self.stock_location.id,
        ))[0]
        mo = await self._mo(
            product_variant=self.finished_variant.id, quantity=1.0, warehouse=self.warehouse.id,
            bom=other_bill.id, source_location=shelf.id,
        )
        self.assertEqual(mo.bom_id, other_bill.id)
        self.assertEqual(mo.source_location_id, shelf.id)
        self.assertEqual(mo.dest_location_id, self.stock_location.id)

        # Writing something the bill does not follow leaves it alone…
        await mo.update(quantity=4.0)
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).first()
        self.assertEqual(mo.bom_id, other_bill.id)

    async def test_changing_the_product_through_the_api_brings_its_bill(self):
        """Only the product is written; the bill follows it. Judged before it did, the
        bill-belongs-to-product check saw the NEW product beside the OLD bill and refused."""
        product = (await get_model("Product").create(
            name="MO Derived Second Product", track_inventory=True,
        ))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        bill = (await get_model("Bom").create(product=product.id, quantity=1.0))[0]
        mo = await self._mo(
            product_variant=self.finished_variant.id, quantity=1.0, warehouse=self.warehouse.id,
        )
        self.assertEqual(mo.bom_id, self.bom.id)

        await mo.update(product_variant=variant.id)
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).first()
        self.assertEqual(mo.product_variant_id, variant.id)
        self.assertEqual(mo.bom_id, bill.id)

    async def test_the_form_follows_product_and_warehouse(self):
        MO = get_model("ManufacturingOrder")
        mo = await self._mo(
            product_variant=self.finished_variant.id, quantity=1.0, warehouse=self.warehouse.id,
        )
        on_form = await MO.new({"id": mo.id, "product_variant": None}, False)
        on_form, changed = await on_form.trigger_ui_effects("product_variant")
        self.assertIsNone(on_form.bom)
        self.assertIsNone(on_form.uom)

        fresh = await MO.new({"quantity": 1.0, "warehouse": self.warehouse.id})
        fresh.product_variant = self.finished_variant
        fresh, changed = await fresh.trigger_ui_effects("product_variant")
        self.assertEqual(fresh.bom.id, self.bom.id)
        self.assertIn("bom", changed)
        # The bill's own effect plans the components from it, as before.
        self.assertEqual(len(fresh.lines or []), 2)

        second = (await get_model("Warehouse").create(
            name="MO Derived WH 2", code="MD2", company=self.company,
        ))[0]
        await second.fetch_related("location_stock")
        on_form = await MO.new({"id": mo.id, "warehouse": second.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("warehouse")
        self.assertEqual(on_form.source_location.id, second.location_stock.id)
        self.assertEqual(on_form.dest_location.id, second.location_stock.id)
