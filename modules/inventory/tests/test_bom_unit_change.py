# SPDX-License-Identifier: Apache-2.0
"""A bill keeps its recipe when its unit changes.

A bill for 1 desk taking 1 top, switched to Dozens, used to say 1 dozen desks take 1 top:
every order built from it then consumed a twelfth of the parts, and nothing said so.

Run with:
    ./fullfinity-server -c config.yaml test --module inventory -k test_bom_unit_change
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestBomUnitChange(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        UoM = get_model("UoM")
        units = await get_model("UoMCategory").filter(name="Units").first()
        self.unit = await UoM.filter(identifier="uom_unit").first()
        self.dozen = await UoM.create(
            name="Recipe Dozen", category=units, factor=12.0, is_base_uom=False, rounding=0.01
        )
        desk = await Product.create(name="Recipe Desk", uom=self.unit)
        top = await Product.create(name="Recipe Top", uom=self.unit)
        legs = await Product.create(name="Recipe Legs", uom=self.unit)
        self.top_v = await ProductVariant.filter(product=top.id).first()
        self.legs_v = await ProductVariant.filter(product=legs.id).first()
        self.bom = (await get_model("Bom").create(product=desk.id, quantity=1.0, uom=self.unit.id))[0]
        BomLine = get_model("BomLine")
        self.top_line = (await BomLine.create(
            bom=self.bom.id, component_variant=self.top_v.id, quantity=1.0, uom=self.unit.id
        ))[0]
        self.legs_line = (await BomLine.create(
            bom=self.bom.id, component_variant=self.legs_v.id, quantity=4.0, uom=self.unit.id
        ))[0]

    async def _reload(self):
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        bom = await Bom.filter(id=self.bom.id).get()
        lines = {
            line.component_variant_id: line.quantity
            for line in await BomLine.filter(bom=self.bom.id).all()
        }
        return bom, lines

    async def test_units_to_dozens_scales_the_components(self):
        await self.bom.update(uom=self.dozen.id)
        bom, lines = await self._reload()
        self.assertEqual(bom.quantity, 1.0)
        self.assertEqual(lines[self.top_v.id], 12.0)
        self.assertEqual(lines[self.legs_v.id], 48.0)

    async def test_dozens_to_units_restates_the_quantity(self):
        """1 Dozen is 12 Units — a whole number, so the bill says that and the components
        stand: no line turns into a twelfth of a part."""
        await self.bom.update(uom=self.dozen.id)
        await self.bom.update(uom=self.unit.id)
        bom, lines = await self._reload()
        self.assertEqual(bom.quantity, 12.0)
        self.assertEqual(lines[self.top_v.id], 12.0)
        self.assertEqual(lines[self.legs_v.id], 48.0)

    async def test_a_line_edited_in_the_same_save_is_left_as_typed(self):
        await self.bom.update(
            uom=self.dozen.id, lines=[["edit", self.top_line.id, {"quantity": 10.0}]]
        )
        _bom, lines = await self._reload()
        self.assertEqual(lines[self.top_v.id], 10.0)
        self.assertEqual(lines[self.legs_v.id], 48.0)

    async def test_a_quantity_given_with_the_unit_is_what_the_components_follow(self):
        """Units → Dozens with the quantity set to 2: two dozen desks, so 24 tops."""
        await self.bom.update(uom=self.dozen.id, quantity=2.0)
        bom, lines = await self._reload()
        self.assertEqual(bom.quantity, 2.0)
        self.assertEqual(lines[self.top_v.id], 24.0)
