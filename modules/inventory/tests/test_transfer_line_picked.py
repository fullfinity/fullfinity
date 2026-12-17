# SPDX-License-Identifier: Apache-2.0
"""A transfer line's Picked tick fills Qty Done — it is not a second record of the pick.

Run: ./fullfinity-server -c config.yaml test --module inventory -k transfer_line_picked
"""

from fullfinity.engine.base import UserError, get_model
from fullfinity.engine.testing import TestCase


class TestTransferLinePicked(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Company = get_model("Company")

        self.company = await Company.create(name="Picked Co")
        self.stock = await Location.create(name="PK Stock", location_type="Storage")
        self.customer = await Location.create(name="PK Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="PK Warehouse", code="PK-WH", company=self.company)
        self.delivery_type = await TransferType.create(
            name="PK Delivery", code="PK-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock,
            default_dest_location=self.customer, reservation_policy="Partial",
            backorder_policy="Never",
        )
        self.product = await Product.create(name="PK Product", track_inventory=True, tracking="None")
        self.variant = await ProductVariant.filter(product=self.product).first()
        # 5 on hand: a demand of 8 leaves one held line of 5 and one waiting line of 3.
        await StockLevel.update_quantity(
            product_variant=self.variant, location=self.stock, quantity_change=5
        )

    async def _delivery(self, qty):
        Transfer = get_model("Transfer")
        transfer = await Transfer.create(
            transfer_type=self.delivery_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer,
        )
        await get_model("TransferPlan").create(transfer=transfer, product_variant=self.variant, quantity=qty)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _lines(self, transfer):
        lines = await get_model("TransferLine").filter(transfer=transfer).order_by("id ASC").all()
        held = [line for line in lines if line.reservation_id]
        waiting = [line for line in lines if not line.reservation_id]
        return held, waiting

    async def _reread(self, line):
        line = await get_model("TransferLine").filter(id=line.id).first()
        await line.compute_picked()
        return line

    async def test_ticking_fills_qty_done_and_starts_the_transfer(self):
        transfer = await self._delivery(5)
        (line,), _ = await self._lines(transfer)
        await line.update(picked=True)
        line = await self._reread(line)
        self.assertEqual(line.done_qty, 5)
        self.assertTrue(line.picked)
        # The line's own update() saw done_qty: a recorded pick starts the transfer.
        transfer = await get_model("Transfer").filter(id=transfer.id).first()
        self.assertEqual(transfer.state, "In Progress")

    async def test_clearing_the_tick_empties_qty_done(self):
        transfer = await self._delivery(5)
        (line,), _ = await self._lines(transfer)
        await line.update(picked=True)
        await (await self._reread(line)).update(picked=False)
        self.assertEqual((await self._reread(line)).done_qty, 0)

    async def test_a_short_pick_is_not_ticked_and_clearing_keeps_it(self):
        transfer = await self._delivery(5)
        (line,), _ = await self._lines(transfer)
        await line.update(done_qty=3)
        line = await self._reread(line)
        self.assertFalse(line.picked)
        await line.update(picked=False)
        self.assertEqual((await self._reread(line)).done_qty, 3)

    async def test_a_line_with_nothing_held_cannot_be_ticked(self):
        """A delivery's rows exist for stock held, but one can still hold nothing — a row
        added by hand. Ticking it would ship goods that are not there."""
        transfer = await self._delivery(8)
        held, none = await self._lines(transfer)
        self.assertEqual(none, [], "the unheld part of the demand has no row")
        waiting = (await get_model("TransferLine").create(
            transfer=transfer.id, transfer_plan=held[0].transfer_plan_id,
            product_variant=self.variant.id, planned_qty=3, uom=held[0].uom_id,
            source_location=held[0].source_location_id, dest_location=held[0].dest_location_id,
        ))[0]
        waiting = await self._reread(waiting)
        self.assertFalse(waiting.can_pick)
        self.assertTrue((await self._reread(held[0])).can_pick)
        with self.assertRaises(UserError):
            await waiting.update(picked=True)

    async def test_ticking_from_the_transfer_form_saves(self):
        """A grid edit reaches the line as an O2M edit command — an update()."""
        transfer = await self._delivery(5)
        (line,), _ = await self._lines(transfer)
        await transfer.update(lines=[["edit", line.id, {"picked": True}]])
        self.assertEqual((await self._reread(line)).done_qty, 5)

    async def test_ticking_on_the_form_shows_qty_done_before_saving(self):
        TransferLine = get_model("TransferLine")
        transfer = await self._delivery(5)
        (line,), _ = await self._lines(transfer)
        on_form = await TransferLine.new({
            "id": line.id, "transfer": transfer.id, "product_variant": self.variant.id,
            "planned_qty": 5, "done_qty": 0, "reservation": line.reservation_id, "picked": True,
        }, False)
        on_form, changed = await on_form.trigger_ui_effects("picked")
        self.assertEqual(on_form.done_qty, 5)
        self.assertIn("done_qty", changed)
