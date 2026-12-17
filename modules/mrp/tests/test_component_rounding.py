# SPDX-License-Identifier: Apache-2.0
"""An order never needs a fraction of a part that cannot be split.

A bill written per dozen, built one at a time, needs 1/12 of each component. For a desk
top counted in whole Units that was stored as 0.08 Units, shown as 0, and picked as
nothing — the order looked ready and was short of every part. The need is rounded UP to
what the component's unit can hold; a unit that can be split keeps its exact share.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k test_component_rounding
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestComponentRounding(TestCase):
    async def setUp(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        UoM = get_model("UoM")
        UoMCategory = get_model("UoMCategory")

        self.currency = await get_model("Currency").filter(name="USD").first()
        company = await get_model("Company").create(name="Rounding Co", currency=self.currency)
        self.warehouse = await get_model("Warehouse").create(
            name="Rounding WH", code="RND-WH", company=company
        )
        units = await UoMCategory.filter(name="Units").first()
        self.unit = await UoM.filter(identifier="uom_unit").first()
        self.dozen = await UoM.create(
            name="Rounding Dozen", category=units, factor=12.0, is_base_uom=False, rounding=0.01
        )
        # A unit that CAN be split: a twelfth of it stays a twelfth (to its precision).
        self.fine = await UoM.create(
            name="Rounding Hundredth", category=units, factor=1.0, is_base_uom=False,
            rounding=0.001,
        )

        top = await Product.create(name="Rounding Top", track_inventory=True, uom=self.unit,
                                   company=company)
        oil = await Product.create(name="Rounding Oil", track_inventory=True, uom=self.unit,
                                   company=company)
        desk = await Product.create(name="Rounding Desk", track_inventory=True, uom=self.unit,
                                    company=company)
        self.top_v = await ProductVariant.filter(product=top.id).first()
        self.oil_v = await ProductVariant.filter(product=oil.id).first()
        self.desk_v = await ProductVariant.filter(product=desk.id).first()

        # Written per dozen desks: a dozen take one top and one measure of oil.
        self.bom = await get_model("Bom").create(product=desk.id, quantity=1.0, uom=self.dozen.id)
        BomLine = get_model("BomLine")
        await BomLine.create(bom=self.bom.id, component_variant=self.top_v.id, quantity=1.0,
                             uom=self.unit.id)
        await BomLine.create(bom=self.bom.id, component_variant=self.oil_v.id, quantity=1.0,
                             uom=self.fine.id)

    async def _order(self, quantity):
        MO = get_model("ManufacturingOrder")
        mo = await MO.create(
            product_variant=self.desk_v.id, bom=self.bom.id, quantity=quantity, uom=self.unit.id,
            warehouse=self.warehouse.id, currency=self.currency.id,
        )
        await mo.action_confirm()
        return await MO.filter(id=mo.id).prefetch_related("lines").get()

    def _need(self, mo, variant):
        return sum(line.quantity for line in mo.lines if line.product_variant_id == variant.id)

    async def test_one_desk_needs_a_whole_top(self):
        mo = await self._order(1.0)
        self.assertEqual(self._need(mo, self.top_v), 1.0)
        # The divisible unit keeps its share: 1/12, rounded up to the unit's 0.001. (The
        # order's quantity is not rounded into dozens first — that made it 0.08.)
        self.assertAlmostEqual(self._need(mo, self.oil_v), 0.084, places=6)

    async def test_the_form_plans_the_same_need(self):
        """The Components tab of a new order, before it is saved."""
        mo = await get_model("ManufacturingOrder").new({
            "product_variant": self.desk_v.id, "warehouse": self.warehouse.id,
            "currency": self.currency.id, "uom": self.unit.id, "quantity": 1.0,
        })
        mo.bom = self.bom
        await mo.on_bom_change()
        tops = [line.quantity for line in mo.lines if line.product_variant.id == self.top_v.id]
        self.assertEqual(tops, [1.0])

    async def test_a_full_dozen_is_exact(self):
        mo = await self._order(12.0)
        self.assertEqual(self._need(mo, self.top_v), 1.0)
        self.assertAlmostEqual(self._need(mo, self.oil_v), 1.0, places=6)

    async def test_each_half_of_a_split_still_needs_whole_parts(self):
        mo = await self._order(5.0)
        self.assertEqual(self._need(mo, self.top_v), 1.0)
        await mo.split_off(2.0)
        MO = get_model("ManufacturingOrder")
        kept = await MO.filter(id=mo.id).prefetch_related("lines").get()
        other = await MO.filter(origin=mo.name, state="Draft").prefetch_related("lines").get()
        self.assertEqual(self._need(kept, self.top_v), 1.0)
        self.assertEqual(self._need(other, self.top_v), 1.0)
