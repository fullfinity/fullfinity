# SPDX-License-Identifier: Apache-2.0
"""Lot trace through manufacturing — and the recall that follows it.

Exercises `LotTraceReport.ui_trace` (the trace tree) and `Lot.action_recall` after a REAL
production: an order confirmed against lot-tracked stock and produced through the Produce
panel, exactly as a user does it. Manufacturing is what joins lots to each other (via
`Lot._trace_links`), so this is where a trace has depth.

The recall used to stop at the recalled lot's own deliveries: a customer who received a
finished product built from a bad component lot was never on the list, and the finished
stock built from it stayed pickable. These tests pin both.

Run with:
    ./fullfinity-server -c config.yaml test --module mrp -k "test_lot_trace_manufacturing"
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model

from fullfinity.modules.mrp.tests._production_fixtures import lot_tracked_production, produce


async def _trace(lot, direction):
    report = await get_model("LotTraceReport").new({})
    return (await report.ui_trace(lot_id=lot.id, direction=direction))["rows"]


def _children(rows, row):
    return [r for r in rows if r["parent"] == row["id"]]


class TestLotTraceManufacturing(TestCase):

    async def test_trace_back_shows_what_it_was_made_from(self):
        """A finished lot's backward trace: the order that made it, and under it the
        component lot it consumed, with the quantity in the unit's own precision."""
        fx = await lot_tracked_production(self, suffix="MF")
        mo = await produce(fx, 3, lot_name="FIN-MF")
        finished_lot = await get_model("Lot").filter(name="FIN-MF").get()

        rows = await _trace(finished_lot, "Backward")
        roots = [r for r in rows if r["parent"] is None]
        self.assertEqual([r["name"] for r in roots], ["FIN-MF"])
        # The root carries no quantity of its own — blank, never a misleading 0.
        self.assertIsNone(roots[0]["quantity"])
        made = [r for r in _children(rows, roots[0]) if r["kind"] == "Manufactured"]
        self.assertEqual([r["name"] for r in made], [mo.name])
        components = _children(rows, made[0])
        self.assertEqual([r["name"] for r in components], ["CMP-MF"])
        self.assertAlmostEqual(components[0]["quantity"], 6.0, places=3)
        unit = components[0]["uom"]
        self.assertTrue(unit and unit["display_name"] and unit["rounding"])
        self.assertEqual(get_model("LotTraceReport")._fields["quantity"].precision, "uom__rounding")

    async def test_trace_forward_shows_what_was_made_from_it(self):
        """A component lot's forward trace: the order that consumed it, and under it the
        finished lot — plus what is left of the component on the shelf."""
        fx = await lot_tracked_production(self, suffix="WU")
        mo = await produce(fx, 2, lot_name="FIN-WU")

        rows = await _trace(fx["comp_lot"], "Forward")
        root = [r for r in rows if r["parent"] is None][0]
        kinds = {r["kind"]: r for r in _children(rows, root)}
        self.assertEqual(kinds["Consumed"]["name"], mo.name)
        self.assertEqual([r["name"] for r in _children(rows, kinds["Consumed"])], ["FIN-WU"])
        self.assertAlmostEqual(kinds["In Stock"]["quantity"], 46.0)

    async def test_serial_finished_products_each_trace_back(self):
        """A serial-tracked product has no single lot on its order — every serial produced
        still traces back to the component lot, and forward lists every serial."""
        fx = await lot_tracked_production(self, suffix="SN", finished_tracking="Serial")
        await produce(fx, 2, serial_prefix="DESK")
        serials = await get_model("Lot").filter(product=fx["finished"].id).order_by("name ASC").all()
        self.assertEqual(len(serials), 2)

        for serial in serials:
            rows = await _trace(serial, "Backward")
            self.assertIn("CMP-SN", [r["name"] for r in rows if r["kind"] == "Lot"])

        rows = await _trace(fx["comp_lot"], "Forward")
        self.assertEqual(sorted(r["name"] for r in rows if r["kind"] == "Serial"),
                         sorted(s.name for s in serials))

    async def test_recall_reaches_finished_goods_and_their_customers(self):
        """Recalling a component lot recalls every lot made from it, and the trace it opens
        names the customer who received the finished goods."""
        fx = await lot_tracked_production(self, suffix="RC")
        await produce(fx, 3, lot_name="FIN-RC")
        Lot = get_model("Lot")
        finished_lot = await Lot.filter(name="FIN-RC").get()

        customer = await get_model("Contact").create(name="Recall Customer")
        delivery = await self._deliver(fx, finished_lot, 2, customer)

        component = await Lot.filter(id=fx["comp_lot"].id).get()
        action = await component.action_recall()

        self.assertEqual((await Lot.filter(id=component.id).get()).lot_state, "Recalled")
        self.assertEqual((await Lot.filter(id=finished_lot.id).get()).lot_state, "Recalled")
        self.assertEqual(action["ctx"]["direction"], "Forward")
        self.assertEqual(action["ctx"]["lot_id"], component.id)

        rows = await _trace(component, "Forward")
        shipped = [r for r in rows if r["kind"] == "Delivery"]
        self.assertEqual([(r["name"], r["contact"]) for r in shipped], [(delivery.name, "Recall Customer")])

    async def test_lot_on_hand_counts_only_physical_stock(self):
        """A produced lot reads what is on the shelf, and a consumed lot what is left.
        Both used to include the Production location's bookings: the finished lot summed
        to zero and the component lot still counted what production used."""
        fx = await lot_tracked_production(self, suffix="OH")
        await produce(fx, 3, lot_name="FIN-OH")
        Lot = get_model("Lot")
        finished = await Lot.filter(name="FIN-OH").get()
        component = await Lot.filter(id=fx["comp_lot"].id).get()
        self.assertAlmostEqual(finished.qty_on_hand, 3.0)
        self.assertAlmostEqual(component.qty_on_hand, 44.0)

    async def test_no_links_is_single_root(self):
        """A lot that never moved and was never manufactured is just its own root row."""
        fx = await lot_tracked_production(self, suffix="NA")
        lone = await get_model("Lot").create(name="LONE-0001", product=fx["comp"].id, lot_type="Lot")
        for direction in ("Backward", "Forward"):
            rows = await _trace(lone, direction)
            self.assertEqual(len(rows), 1)
            self.assertIsNone(rows[0]["parent"])

    async def _deliver(self, fx, lot, qty, customer):
        Transfer = get_model("Transfer")
        delivery_type = await get_model("TransferType").filter(
            warehouse=fx["warehouse"].id, move_type="Delivery"
        ).first()
        customers = await get_model("Location").filter(location_type="Customer").first()
        transfer = await Transfer.create(
            transfer_type=delivery_type, warehouse=fx["warehouse"],
            source_location=fx["warehouse"].location_stock, dest_location=customers,
            contact=customer,
        )
        await get_model("TransferPlan").create(
            transfer=transfer, product_variant=fx["finished_v"], quantity=qty, lot=lot,
        )
        await transfer.action_confirm()
        for line in await get_model("TransferLine").filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()
        return transfer
