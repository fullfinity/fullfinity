# SPDX-License-Identifier: Apache-2.0
"""A kit used as a COMPONENT of a manufactured product explodes into its parts.

A kit is a bundle: it is never stocked, so a manufacturing order that demands one as a
unit asks the warehouse for something that has no stock and can never have any. The
picking used to sit in Waiting forever while the parts it actually needed were never
requested — a dead end with nothing on screen explaining it.

The explosion happens when the component demand is built, not when the bill is expanded
into order lines, so the order still reads the way the bill was written while everything
touching stock sees the real goods.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k kit_component_explosion
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestKitComponentExplodesIntoItsParts(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()

    async def _variant_of(self, product):
        return await get_model("ProductVariant").filter(product=product.id).first()

    async def _part(self, name):
        product = await get_model("Product").create(name=name, track_inventory=True)
        return await self._variant_of(product)

    async def _kit(self, name, parts, with_bill=True):
        """A kit product; `parts` is [(variant, qty_per_kit), …]."""
        kit = await get_model("Product").create(name=name, is_kit=True)
        variant = await self._variant_of(kit)
        if with_bill:
            bom = await get_model("Bom").create(product=kit.id, quantity=1)
            for part, qty in parts:
                await get_model("BomLine").create(
                    bom=bom.id, component_variant=part.id, quantity=qty
                )
        return variant

    async def _mo_for_bill_of(self, name, components, quantity=1):
        """A manufactured product whose bill is `components` = [(variant, qty), …]."""
        finished = await get_model("Product").create(name=name, track_inventory=True)
        variant = await self._variant_of(finished)
        bom = await get_model("Bom").create(product=finished.id, quantity=1)
        for component, qty in components:
            await get_model("BomLine").create(
                bom=bom.id, component_variant=component.id, quantity=qty
            )
        return await get_model("ManufacturingOrder").create(
            product_variant=variant.id,
            bom=bom.id,
            quantity=quantity,
            warehouse=self.warehouse.id,
        )

    async def _demand_uoms(self, mo):
        """{variant_id: uom name} on the demand rows."""
        uoms = {}
        for transfer in await get_model("Transfer").filter(origin=mo.name).all():
            await transfer.fetch_related("plans")
            for plan in transfer.plans or []:
                await plan.fetch_related("uom")
                uoms[plan.product_variant_id] = plan.uom.name if plan.uom else None
            break
        return uoms

    async def _demanded(self, mo):
        """{variant_id: qty} the warehouse was actually asked for."""
        demand = {}
        for transfer in await get_model("Transfer").filter(origin=mo.name).all():
            await transfer.fetch_related("plans")
            for plan in transfer.plans or []:
                demand[plan.product_variant_id] = (
                    demand.get(plan.product_variant_id, 0.0) + (plan.quantity or 0.0)
                )
            break  # every leg carries the same demand; one is enough
        return demand

    async def test_the_parts_are_demanded_and_the_kit_itself_is_not(self):
        part_a, part_b = await self._part("Explode A"), await self._part("Explode B")
        kit = await self._kit("Explode Kit", [(part_a, 2), (part_b, 3)])

        mo = await self._mo_for_bill_of("Explode Finished", [(kit, 1)])
        await mo.action_confirm()

        demand = await self._demanded(mo)
        self.assertNotIn(kit.id, demand, "a kit holds no stock — it must never be picked")
        self.assertAlmostEqual(demand.get(part_a.id), 2.0)
        self.assertAlmostEqual(demand.get(part_b.id), 3.0)

    async def test_the_explosion_scales_with_the_order_quantity(self):
        part_a = await self._part("Scale A")
        kit = await self._kit("Scale Kit", [(part_a, 2)])

        # 3 kits per unit built, 4 units ordered -> 24 parts.
        mo = await self._mo_for_bill_of("Scale Finished", [(kit, 3)], quantity=4)
        await mo.action_confirm()

        self.assertAlmostEqual((await self._demanded(mo)).get(part_a.id), 24.0)

    async def test_a_plain_component_alongside_a_kit_is_untouched(self):
        part_a, loose = await self._part("Mixed A"), await self._part("Mixed Loose")
        kit = await self._kit("Mixed Kit", [(part_a, 2)])

        mo = await self._mo_for_bill_of("Mixed Finished", [(kit, 1), (loose, 5)])
        await mo.action_confirm()

        demand = await self._demanded(mo)
        self.assertAlmostEqual(demand.get(loose.id), 5.0)
        self.assertAlmostEqual(demand.get(part_a.id), 2.0)

    async def test_a_kit_of_kits_resolves_to_leaf_parts(self):
        """Flattening recurses, so nesting does not reintroduce an unstockable demand."""
        leaf = await self._part("Nested Leaf")
        inner = await self._kit("Nested Inner Kit", [(leaf, 2)])
        outer = await self._kit("Nested Outer Kit", [(inner, 3)])

        mo = await self._mo_for_bill_of("Nested Finished", [(outer, 1)])
        await mo.action_confirm()

        demand = await self._demanded(mo)
        self.assertNotIn(inner.id, demand)
        self.assertNotIn(outer.id, demand)
        self.assertAlmostEqual(demand.get(leaf.id), 6.0)

    async def test_a_kit_component_with_no_bill_is_refused_at_confirm(self):
        """Better a clear refusal than a picking that waits forever on unstockable demand."""
        empty_kit = await self._kit("Billless Kit", [], with_bill=False)

        mo = await self._mo_for_bill_of("Billless Finished", [(empty_kit, 1)])

        with self.assertRaises(UserError):
            await mo.action_confirm()

    async def test_a_kit_line_written_in_another_unit_converts_before_exploding(self):
        """The multiplier must reach the flattening in the KIT PRODUCT's unit.

        The flattened figures are per one kit in the kit's own unit, so multiplying them by
        a line quantity written in a different unit of the same category explodes by face
        value — here, picking 2 parts instead of 4.

        Weight is used because it is the only seeded category with two units (the Units
        category ships just "Unit", so there is no Dozen to write the line in). The bug is
        the arithmetic, not the category.
        """
        UoM = get_model("UoM")
        kg = await UoM.filter(identifier="uom_kg").first()
        g = await UoM.filter(identifier="uom_g").first()
        if not kg or not g:
            self.skipTest("no Kilogram/Gram pair in this database")

        part = await self._part("Uom Explode Part")

        # A kit stocked in KILOGRAMS, holding 2 parts per kg.
        kit_product = await get_model("Product").create(
            name="Uom Explode Kit", is_kit=True, uom=kg.id
        )
        kit = await self._variant_of(kit_product)
        kit_bom = await get_model("Bom").create(product=kit_product.id, quantity=1, uom=kg.id)
        await get_model("BomLine").create(
            bom=kit_bom.id, component_variant=part.id, quantity=2
        )

        # The finished product's bill consumes 2000 GRAMS of that kit == 2 kg == 4 parts.
        finished = await get_model("Product").create(
            name="Uom Explode Finished", track_inventory=True
        )
        fv = await self._variant_of(finished)
        bom = await get_model("Bom").create(product=finished.id, quantity=1)
        await get_model("BomLine").create(
            bom=bom.id, component_variant=kit.id, quantity=2000, uom=g.id
        )
        mo = await get_model("ManufacturingOrder").create(
            product_variant=fv.id, bom=bom.id, quantity=1, warehouse=self.warehouse.id
        )
        await mo.action_confirm()

        demand = await self._demanded(mo)
        self.assertAlmostEqual(
            demand.get(part.id), 4.0, msg="2000 g = 2 kg of kit x 2 parts, not 2000 x 2"
        )


    async def test_each_exploded_part_carries_its_own_unit(self):
        """A demand row with no unit reads as blank on the picking and the produce grid.

        The kit's parts are not measured in the kit's unit, so each row is stamped with the
        part's own stocking unit — which is the unit the flattened figures are already in.
        """
        UoM = get_model("UoM")
        kg = await UoM.filter(identifier="uom_kg").first()
        if not kg:
            self.skipTest("no Kilogram in this database")

        # One part stocked in kg, one in the default unit, so a single kit spans two units.
        heavy_product = await get_model("Product").create(
            name="Uom Row Heavy", track_inventory=True, uom=kg.id
        )
        heavy = await self._variant_of(heavy_product)
        plain = await self._part("Uom Row Plain")

        kit = await self._kit("Uom Row Kit", [(heavy, 2), (plain, 3)])
        mo = await self._mo_for_bill_of("Uom Row Finished", [(kit, 1)])
        await mo.action_confirm()

        uoms = await self._demand_uoms(mo)
        # The unit record's own name — the test is about WHICH unit, not its spelling.
        self.assertEqual(uoms.get(heavy.id), kg.name)
        self.assertIsNotNone(uoms.get(plain.id), "every demand row must name a unit")
