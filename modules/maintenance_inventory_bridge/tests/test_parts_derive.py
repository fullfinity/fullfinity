# SPDX-License-Identifier: Apache-2.0
"""A spare part and a request's parts location derive on every path, not only the form.

A part added through the API, an import or an assistant used to arrive with no unit and a
cost of 0 — the request's parts cost under-reported the job — and a request raised that way
had no parts location. Each is an editable compute now: derived when the caller is silent,
the caller's when given, derived again when the part (or the warehouse) changes.

Run:
    ./fullfinity-server -c config.yaml test --module maintenance_inventory_bridge -k test_parts_derive
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class PartsDeriveTest(TestCase):

    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        tag = uuid.uuid4().hex[:6]
        cls.warehouse = await get_model("Warehouse").filter().first()
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock")
        Product = get_model("Product")
        Variant = get_model("ProductVariant")
        seal = (await Product.create(
            name=f"Seal Kit {tag}", track_inventory=False, cost_price=12.5,
        ))[0]
        await seal.fetch_related("uom")
        cls.seal_unit = seal.uom
        cls.seal = await Variant.filter(product=seal.id).first()
        await cls.seal.get_display_name()
        bolt = (await Product.create(
            name=f"Bolt {tag}", track_inventory=False, cost_price=0.4,
        ))[0]
        cls.bolt = await Variant.filter(product=bolt.id).first()
        await cls.bolt.get_display_name()

    async def _request(self, **vals):
        equipment = (await get_model("Equipment").create(name="Derive Pump"))[0]
        vals.setdefault("name", "Fix pump")
        vals["equipment"] = equipment.id
        return (await get_model("MaintenanceRequest").create(**vals))[0]

    async def test_an_api_part_has_its_name_unit_and_cost(self):
        Line = get_model("MaintenancePartLine")
        request = await self._request()
        line = (await Line.create(request=request.id, product_variant=self.seal.id, quantity=2.0))[0]
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, self.seal.display_name)
        self.assertEqual(line.uom_id, self.seal_unit.id)
        self.assertEqual(line.unit_cost, 12.5, "0 here is the part the API used to store")
        self.assertEqual(line.subtotal, 25.0)

    async def test_what_the_caller_gives_stands_until_the_part_changes(self):
        Line = get_model("MaintenancePartLine")
        request = await self._request()
        line = (await Line.create(
            request=request.id, product_variant=self.seal.id, quantity=1.0,
            description="Seal kit (from van stock)", unit_cost=9.0,
        ))[0]
        await line.update(quantity=3.0)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, "Seal kit (from van stock)")
        self.assertEqual(line.unit_cost, 9.0)

        await line.update(product_variant=self.bolt.id)
        line = await Line.filter(id=line.id).first()
        self.assertEqual(line.description, self.bolt.display_name)
        self.assertEqual(line.unit_cost, 0.4)

    async def test_the_form_derives_the_same_part_and_clearing_empties_it(self):
        Line = get_model("MaintenancePartLine")
        request = await self._request()
        on_form = await Line.new({"request": request.id, "product_variant": self.seal.id}, False)
        on_form, changed = await on_form.trigger_ui_effects("product_variant")
        self.assertEqual(on_form.unit_cost, 12.5)
        self.assertEqual(on_form.uom.id, self.seal_unit.id)
        for field in ("description", "uom", "unit_cost"):
            self.assertIn(field, changed, f"{field} derived but never reported to the browser")

        line = (await Line.create(request=request.id, product_variant=self.seal.id))[0]
        on_form = await Line.new({"id": line.id, "product_variant": None}, False)
        on_form, _changed = await on_form.trigger_ui_effects("product_variant")
        self.assertFalse(on_form.description)
        self.assertIsNone(on_form.uom)
        self.assertEqual(on_form.unit_cost, 0.0)

    async def test_a_request_draws_from_its_warehouse_s_stock(self):
        if not (self.warehouse and self.warehouse.location_stock):
            self.skipTest("no warehouse with a stock location")
        Request = get_model("MaintenanceRequest")
        request = await self._request(warehouse=self.warehouse.id)
        request = await Request.filter(id=request.id).first()
        self.assertEqual(request.source_location_id, self.warehouse.location_stock.id)

        on_form = await Request.new({"id": request.id, "warehouse": None}, False)
        on_form, _changed = await on_form.trigger_ui_effects("warehouse")
        self.assertIsNone(on_form.source_location)
        on_form = await Request.new({"id": request.id, "warehouse": self.warehouse.id, "source_location": None}, False)
        on_form, changed = await on_form.trigger_ui_effects("warehouse")
        self.assertEqual(on_form.source_location.id, self.warehouse.location_stock.id)
        self.assertIn("source_location", changed)
