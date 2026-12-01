# SPDX-License-Identifier: Apache-2.0
"""Selling a kit at the register moves its components, not the bundle.

A kit holds no stock of its own — what leaves the shop is the parts it explodes into. The
register used to move nothing at all for a kit line: the bundle had no stock level to
decrement, and nothing exploded it, so every kit sold left its components on the books
forever and on-hand drifted up by the whole sale. Nothing surfaced it either, because the
skip was inferred from a `track_inventory` flag a Kit BoM had switched off, which read as
"this product isn't stocked" rather than "this sale moved nothing".

Run with:
    ./fullfinity-server -c config.yaml test --module pos -k kit
"""

import uuid

from fullfinity.engine.base import get_model

from fullfinity.modules.pos.tests.test_pos_cash_sale import PosTestBase


class TestPosKitSale(PosTestBase):
    async def _make_kit(self, price, components):
        """A kit product whose Kit BoM consumes `components` — [(variant, qty_per_kit)]."""
        Bom = get_model("Bom")
        BomLine = get_model("BomLine")
        u = uuid.uuid4().hex[:6]

        # Kit-ness is the product's own declaration now, and a kit is never stocked.
        product = await self.Product.create(
            name=f"POS Kit {u}", is_kit=True, sale_price=price
        )
        bom = await Bom.create(product=product, quantity=1.0)
        for variant, qty in components:
            await BomLine.create(bom=bom, component_variant=variant, quantity=qty)

        product = await self.Product.filter(id=product.id).bypass_cache().first()
        variant = await self.ProductVariant.filter(product=product.id).first()
        return product, variant

    async def _sell(self, register, variant, qty, unit_price, tender):
        session = await self.RegisterSession.create(register=register.id, company=self.company.id)
        await session.action_open(opening_float=0.0)
        sale = await self.PosSale.start(register, session)
        await sale.add_line(variant, qty=qty, unit_price=unit_price)
        await sale.add_tender(tender, unit_price * qty)
        await sale.action_finalize()
        return sale, session

    async def test_selling_a_kit_decrements_its_components(self):
        """Three kits of (2x A + 1x B) must take 6 A and 3 B off the shelf."""
        _pa, comp_a = await self._make_product(5.0, name="Kit Comp A")
        _pb, comp_b = await self._make_product(7.0, name="Kit Comp B")
        await self._add_stock(comp_a, 100)
        await self._add_stock(comp_b, 100)

        kit_product, kit_variant = await self._make_kit(30.0, [(comp_a, 2.0), (comp_b, 1.0)])
        self.assertTrue(kit_product.is_kit)

        a_before = float(await self.StockLevel.get_quantity(comp_a, self.stock_loc))
        b_before = float(await self.StockLevel.get_quantity(comp_b, self.stock_loc))

        register = await self._make_register()
        sale, _session = await self._sell(register, kit_variant, 3, 30.0, self.cash_tender)
        self.assertEqual(sale.state, "Done")

        a_after = float(await self.StockLevel.get_quantity(comp_a, self.stock_loc))
        b_after = float(await self.StockLevel.get_quantity(comp_b, self.stock_loc))
        self.assertAlmostEqual(a_before - a_after, 6.0, places=2)
        self.assertAlmostEqual(b_before - b_after, 3.0, places=2)

    async def test_the_bundle_itself_never_moves(self):
        """The kit is charged for, but no stock move names it — it has no stock to move."""
        TransferMove = get_model("TransferMove")
        _pa, comp_a = await self._make_product(5.0, name="Kit Bundle Comp")
        await self._add_stock(comp_a, 50)
        _kit_product, kit_variant = await self._make_kit(20.0, [(comp_a, 1.0)])

        register = await self._make_register()
        sale, _session = await self._sell(register, kit_variant, 2, 20.0, self.cash_tender)

        moves = await TransferMove.filter(origin=sale.name).all()
        self.assertTrue(moves, "the sale must move its components")
        moved_variants = {m.product_variant_id for m in moves}
        self.assertNotIn(kit_variant.id, moved_variants)
        self.assertIn(comp_a.id, moved_variants)

    async def test_refunding_a_kit_returns_its_components(self):
        """The refund walks the same component list backwards, into stock."""
        _pa, comp_a = await self._make_product(5.0, name="Kit Refund Comp")
        await self._add_stock(comp_a, 100)
        _kit_product, kit_variant = await self._make_kit(20.0, [(comp_a, 4.0)])

        register = await self._make_register()
        sale, session = await self._sell(register, kit_variant, 2, 20.0, self.cash_tender)

        sold = float(await self.StockLevel.get_quantity(comp_a, self.stock_loc))

        refund = await self.PosSale.refund_from(sale, session=session)
        await refund.add_tender(self.cash_tender, -40.0)
        await refund.action_finalize()

        restored = float(await self.StockLevel.get_quantity(comp_a, self.stock_loc))
        self.assertAlmostEqual(restored - sold, 8.0, places=2)

    async def test_untracked_component_moves_nothing(self):
        """A service inside a kit behaves exactly as it would on its own line."""
        TransferMove = get_model("TransferMove")
        _pa, comp_a = await self._make_product(5.0, name="Kit Mixed Good")
        await self._add_stock(comp_a, 40)

        service = await self.Product.create(
            name=f"Kit Fitting Service {uuid.uuid4().hex[:6]}", track_inventory=False, sale_price=15.0
        )
        service_variant = await self.ProductVariant.filter(product=service.id).first()

        _kit_product, kit_variant = await self._make_kit(35.0, [(comp_a, 1.0), (service_variant, 1.0)])

        register = await self._make_register()
        sale, _session = await self._sell(register, kit_variant, 1, 35.0, self.cash_tender)

        moved = {m.product_variant_id for m in await TransferMove.filter(origin=sale.name).all()}
        self.assertIn(comp_a.id, moved)
        self.assertNotIn(service_variant.id, moved)

    async def test_a_kit_inside_a_kit_explodes_to_leaves(self):
        """Nesting resolves to real goods — an inner bundle would otherwise move nothing."""
        _pa, leaf = await self._make_product(3.0, name="Kit Leaf")
        await self._add_stock(leaf, 200)

        _inner_product, inner_variant = await self._make_kit(10.0, [(leaf, 3.0)])
        _outer_product, outer_variant = await self._make_kit(25.0, [(inner_variant, 2.0)])

        before = float(await self.StockLevel.get_quantity(leaf, self.stock_loc))

        register = await self._make_register()
        await self._sell(register, outer_variant, 1, 25.0, self.cash_tender)

        after = float(await self.StockLevel.get_quantity(leaf, self.stock_loc))
        self.assertAlmostEqual(before - after, 6.0, places=2)
