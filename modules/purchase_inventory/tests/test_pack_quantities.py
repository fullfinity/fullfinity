# SPDX-License-Identifier: Apache-2.0
"""Ordering in packs on every path, not only on the form.

A pack and a pack count used to become a quantity only when somebody typed them on the
order form; a line raised through the API as "2 cartons" ordered 1 unit. The quantity and
the count are kept in step by the line itself (`compute_pack_quantities`).

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory -k pack_quantities
"""

import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestPackQuantities(TestCase):
    async def setUp(self):
        unique = uuid.uuid4().hex[:6]
        self.vendor = await get_model("Contact").create(
            name=f"Pack Vendor {unique}", is_vendor=True
        )
        self.product = (await get_model("Product").create(
            name=f"Pack Part {unique}", purchase_allowed=True, track_inventory=True,
            cost_price=2.0,
        ))[0]
        self.variant = await get_model("ProductVariant").filter(product=self.product.id).first()
        self.carton = (await get_model("ProductPackaging").create(
            name="Carton of 48", product=self.product.id, qty=48.0
        ))[0]
        self.order = (await get_model("PurchaseOrder").create(vendor=self.vendor.id))[0]

    async def _line(self, **vals):
        Line = get_model("PurchaseOrderLine")
        line = (await Line.create(order=self.order.id, product_variant=self.variant.id, **vals))[0]
        return await Line.filter(id=line.id).first()

    async def test_a_pack_count_without_a_quantity_orders_that_many_packs(self):
        line = await self._line(packaging=self.carton.id, packaging_qty=2)
        self.assertEqual(line.quantity, 96.0)
        self.assertEqual(line.packaging_qty, 2.0)

    async def test_naming_only_a_pack_orders_one_of_it(self):
        line = await self._line(packaging=self.carton.id)
        self.assertEqual(line.quantity, 48.0)
        self.assertEqual(line.packaging_qty, 1.0)

    async def test_a_given_quantity_is_the_contract_and_the_packs_follow(self):
        line = await self._line(packaging=self.carton.id, quantity=24)
        self.assertEqual(line.quantity, 24.0)
        self.assertAlmostEqual(line.packaging_qty, 0.5, places=3)

        await line.update(quantity=144)
        line = await get_model("PurchaseOrderLine").filter(id=line.id).first()
        self.assertAlmostEqual(line.packaging_qty, 3.0, places=3)

    async def test_writing_a_pack_count_moves_the_quantity(self):
        line = await self._line(packaging=self.carton.id, quantity=48)
        await line.update(packaging_qty=3)
        line = await get_model("PurchaseOrderLine").filter(id=line.id).first()
        self.assertEqual(line.quantity, 144.0)
        self.assertAlmostEqual(line.packaging_qty, 3.0, places=3)

    async def test_a_line_without_a_pack_orders_one_unit_unless_told(self):
        line = await self._line()
        self.assertEqual(line.quantity, 1.0)
        self.assertEqual(line.packaging_qty, 0.0)
        line = await self._line(quantity=7)
        self.assertEqual(line.quantity, 7.0)

    async def test_the_form_multiplies_packs_out_both_ways(self):
        Line = get_model("PurchaseOrderLine")
        row = await Line.new({"order": self.order.id})
        self.assertEqual(row.quantity, 1.0)

        line = await self._line(quantity=1)
        on_form = await Line.new(
            {"id": line.id, "order": self.order.id, "packaging": self.carton.id}, False
        )
        on_form, changed = await on_form.trigger_ui_effects("packaging")
        self.assertEqual(on_form.quantity, 48.0)
        self.assertAlmostEqual(on_form.packaging_qty, 1.0, places=3)
        self.assertIn("quantity", changed)

        on_form = await Line.new(
            {"id": line.id, "order": self.order.id, "packaging": self.carton.id,
             "packaging_qty": 3, "quantity": 48},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("packaging_qty")
        self.assertEqual(on_form.quantity, 144.0)

        on_form = await Line.new(
            {"id": line.id, "order": self.order.id, "packaging": self.carton.id,
             "packaging_qty": 1, "quantity": 96},
            False,
        )
        on_form, _changed = await on_form.trigger_ui_effects("quantity")
        self.assertAlmostEqual(on_form.packaging_qty, 2.0, places=3)
        self.assertEqual(on_form.quantity, 96.0)
