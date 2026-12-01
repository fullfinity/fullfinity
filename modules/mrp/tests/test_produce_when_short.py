# SPDX-License-Identifier: Apache-2.0
"""Producing an order whose components are short.

The Produce button used to stay hidden while the component pick had nothing reserved
(Waiting). That explained nothing to the user, and with Block Production When Short
switched off it made the setting's promise — production proceeds, and a component that
allows negative stock goes below zero — impossible to keep. The button now shows and the
Produce panel decides: it refuses by name under the strict setting and proceeds without it.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_produce_when_short"
"""

from fullfinity.engine.base import get_model, UserError
from fullfinity.modules.mrp.tests.test_mrp import MRPTestBase


class TestProduceWhenShort(MRPTestBase):

    async def _short_order(self):
        Product = get_model("Product")
        short = await Product.create(name="Short Glue", track_inventory=True,
                                     allow_negative_stock=True, company=self.company)
        variant = await get_model("ProductVariant").filter(product=short.id).first()
        bom = await get_model("Bom").create(product=self.finished_product, quantity=1.0)
        await get_model("BomLine").create(bom=bom.id, component_variant=variant.id, quantity=2.0)
        mo = await self._create_and_confirm_mo(quantity=1.0, bom=bom)
        await mo.action_start()
        return await get_model("ManufacturingOrder").filter(id=mo.id).get(), variant

    async def _set_strict(self, value):
        config = await get_model("Configuration").new({"mrp_check_material_availability": value})
        await config.action_save()

    async def test_produce_is_offered_with_nothing_reserved(self):
        mo, _variant = await self._short_order()
        await mo.fetch_related("picking_transfer")
        self.assertEqual(mo.picking_transfer.state, "Waiting")
        self.assertTrue(mo.components_ready)

    async def test_strict_setting_refuses_naming_the_component(self):
        await self._set_strict(True)
        mo, _variant = await self._short_order()
        wizard = await get_model("ProduceWizard").new({"manufacturing_order": mo.id, "quantity": 1.0})
        with self.assertRaises(UserError) as caught:
            await wizard.action_produce()
        self.assertIn("Short Glue", str(caught.exception))

    async def test_without_the_setting_production_goes_below_zero(self):
        await self._set_strict(False)
        mo, variant = await self._short_order()
        wizard = await get_model("ProduceWizard").new({"manufacturing_order": mo.id, "quantity": 1.0})
        await wizard.action_produce()
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).get()
        self.assertEqual(mo.state, "Done")
        on_hand = await get_model("StockLevel").filter(
            product_variant=variant.id, location=self.stock_location.id).sum("quantity")
        self.assertAlmostEqual(on_hand, -2.0)
