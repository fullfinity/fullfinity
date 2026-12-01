# SPDX-License-Identifier: Apache-2.0
"""The lot number for a run is taken when the run is produced, not when the panel opens.

Opening the Produce panel used to draw the next lot number (or serial prefix) from its
sequence to pre-fill the field. Every panel opened and closed without producing burned a
number, so the lots a factory actually made ran with gaps — nothing raised, the numbers
were simply missing.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_lot_number_on_produce"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.mrp.tests._production_fixtures import lot_tracked_production


class TestLotNumberOnProduce(TestCase):

    async def _next_number(self, identifier):
        seq = await get_model("Sequence").filter(identifier=identifier).get()
        return seq.next_number

    async def _confirmed_order(self, fx, quantity):
        MO = get_model("ManufacturingOrder")
        mo = await MO.create(
            product_variant=fx["finished_v"].id, bom=fx["bom"].id, quantity=quantity,
            warehouse=fx["warehouse"].id, currency=fx["currency"].id,
        )
        await mo.action_confirm()
        return await MO.filter(id=mo.id).get()

    async def test_opening_the_panel_takes_no_number(self):
        fx = await lot_tracked_production(self, suffix="LN1")
        mo = await self._confirmed_order(fx, 2)
        before = await self._next_number("lot_number_sequence")

        Wizard = get_model("ProduceWizard")
        for _ in range(3):
            wizard = await Wizard.new({}, ctx={"active_id": mo.id})
            self.assertFalse(wizard.lot_name)
        self.assertEqual(await self._next_number("lot_number_sequence"), before)

        await wizard.action_produce()
        self.assertEqual(await self._next_number("lot_number_sequence"), before + 1)
        mo = await get_model("ManufacturingOrder").filter(id=mo.id).prefetch_related("lot").get()
        self.assertTrue(mo.lot and mo.lot.name)

    async def test_a_typed_lot_number_takes_none(self):
        fx = await lot_tracked_production(self, suffix="LN2")
        mo = await self._confirmed_order(fx, 1)
        before = await self._next_number("lot_number_sequence")
        wizard = await get_model("ProduceWizard").new(
            {"lot_name": "BATCH-ALPHA"}, ctx={"active_id": mo.id})
        await wizard.action_produce()
        self.assertEqual(await self._next_number("lot_number_sequence"), before)
        self.assertTrue(await get_model("Lot").filter(name="BATCH-ALPHA").exists())

    async def test_serial_prefix_is_taken_on_produce(self):
        fx = await lot_tracked_production(self, suffix="LN3", finished_tracking="Serial")
        mo = await self._confirmed_order(fx, 2)
        before = await self._next_number("serial_number_sequence")
        wizard = await get_model("ProduceWizard").new({}, ctx={"active_id": mo.id})
        self.assertFalse(wizard.serial_prefix)
        self.assertEqual(await self._next_number("serial_number_sequence"), before)
        await wizard.action_produce()
        self.assertEqual(await self._next_number("serial_number_sequence"), before + 1)
        self.assertEqual(await get_model("Lot").filter(product=fx["finished"].id).count(), 2)
