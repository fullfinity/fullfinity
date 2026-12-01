# SPDX-License-Identifier: Apache-2.0
"""A bill, its lines and a manufacturing order created without the form still get a unit.

The form fills each unit in from the product; a record made any other way (an import, an
API call, a script) used to be saved with none, and its quantities then read as bare
numbers on every screen — "5.00" to produce, "2.00" of a component.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_default_units"
"""

from fullfinity.engine.base import get_model
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestDefaultUnits(MRPTestBase):

    async def test_units_default_from_the_product(self):
        unit = await get_model("UoM").filter(identifier="uom_unit").get()
        bom = await get_model("Bom").create(product=self.finished_product.id, quantity=1.0)
        line = await get_model("BomLine").create(
            bom=bom.id, component_variant=self.comp_a_variant.id, quantity=2.0)
        mo = await get_model("ManufacturingOrder").create(
            product_variant=self.finished_variant.id, bom=bom.id, quantity=3.0,
            warehouse=self.warehouse.id)
        self.assertEqual(bom.uom_id, unit.id)
        self.assertEqual(line.uom_id, unit.id)
        self.assertEqual(mo.uom_id, unit.id)

    async def test_a_given_unit_is_kept(self):
        dozen = await get_model("UoM").filter(name="Dozens").first()
        if not dozen:
            self.skipTest("no Dozens unit seeded")
        bom = await get_model("Bom").create(product=self.finished_product.id, quantity=1.0,
                                            uom=dozen.id)
        self.assertEqual(bom.uom_id, dozen.id)
