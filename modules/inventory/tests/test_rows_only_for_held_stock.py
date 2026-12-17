# SPDX-License-Identifier: Apache-2.0
"""On a transfer that reserves, an operation row exists for stock held — not for demand.

A delivery for 2 Dozens with 22 units on the shelf used to show two rows for the same
product: 1.83 held, and a second row reading "0/0.17" for the part with no stock behind it.
Users read the second row as clutter, and the held row compared its reservation with itself
("1.83/1.83", green) while the order was short. Now the shortfall stays on the demand row,
which reads "1.83/2 Dozens" in orange, and Reserve Stock gives rows to what it holds.
Transfers that never reserve (a receipt, a type whose policy is None) keep rows for their
whole demand, since there a row is simply the quantity to move.

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_rows_only_for_held_stock
"""
import uuid

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.modules.inventory.migrations import drop_waiting_operation_rows


class TestRowsOnlyForHeldStock(TestCase):
    async def setUp(self):
        sfx = uuid.uuid4().hex[:6]
        Location = get_model("Location")
        TransferType = get_model("TransferType")
        self.company = await get_model("Company").create(name=f"Held Rows {sfx}")
        self.warehouse = await get_model("Warehouse").create(
            name=f"HR {sfx}", code=f"H{sfx[:4]}", company=self.company)
        self.stock = await Location.create(name=f"HR Stock {sfx}", location_type="Storage")
        self.customer = await Location.create(name=f"HR Customer {sfx}", location_type="Customer")
        self.supplier = await Location.create(name=f"HR Supplier {sfx}", location_type="Supplier")
        common = {
            "warehouse": self.warehouse,
            "backorder_policy": "Never",
        }
        self.delivery = await TransferType.create(
            name=f"HR Out {sfx}", code=f"HRO{sfx[:3]}", direction="Outbound", move_type="Delivery",
            reservation_policy="Partial", default_source_location=self.stock,
            default_dest_location=self.customer, **common)
        self.unreserved_delivery = await TransferType.create(
            name=f"HR Out None {sfx}", code=f"HRN{sfx[:3]}", direction="Outbound", move_type="Delivery",
            reservation_policy="None", default_source_location=self.stock,
            default_dest_location=self.customer, **common)
        self.receipt = await TransferType.create(
            name=f"HR In {sfx}", code=f"HRI{sfx[:3]}", direction="Inbound", move_type="Receipt",
            default_source_location=self.supplier, default_dest_location=self.stock, **common)
        self.product = await get_model("Product").create(
            name=f"HR Desk {sfx}", track_inventory=True, tracking="None")
        self.variant = await get_model("ProductVariant").filter(product=self.product).first()
        self.dozen = await get_model("UoM").filter(identifier="uom_dozen").first()

    async def _stock(self, qty):
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=self.stock, quantity_change=qty)

    async def _confirmed(self, transfer_type, qty, uom=None, source=None, dest=None):
        Transfer = get_model("Transfer")
        transfer = await Transfer.create(
            transfer_type=transfer_type, warehouse=self.warehouse,
            source_location=source or self.stock, dest_location=dest or self.customer)
        vals = {"transfer": transfer, "product_variant": self.variant, "quantity": qty}
        if uom:
            vals["uom"] = uom
        await get_model("TransferPlan").create(**vals)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _rows(self, transfer):
        return await get_model("TransferLine").filter(transfer=transfer.id).order_by("id ASC").all()

    async def _plan(self, transfer):
        plan = await get_model("TransferPlan").filter(transfer=transfer.id).first()
        await plan.compute_reserved_summary()
        return plan

    async def test_a_short_delivery_has_one_row_and_the_demand_reports_the_gap(self):
        """The reported case: 2 Dozens ordered, 22 units on the shelf."""
        await self._stock(22)
        transfer = await self._confirmed(self.delivery, 2, uom=self.dozen)

        rows = await self._rows(transfer)
        self.assertEqual(len(rows), 1, "only the held stock gets a row")
        self.assertIsNotNone(rows[0].reservation_id)
        await rows[0].compute_reserved_qty()
        self.assertEqual(rows[0].reserved_summary, "1.83 Dozens")
        self.assertEqual(rows[0].reserved_color, "")

        plan = await self._plan(transfer)
        self.assertEqual(plan.reserved_summary, "1.83/2 Dozens")
        self.assertEqual(plan.reserved_color, "orange")
        self.assertEqual(transfer.state, "Ready")

        # Ticking Picked takes what is held: 22 units (1.83 Dozens), not a rounded-up 2.
        await rows[0].update(picked=True)
        row = await get_model("TransferLine").filter(id=rows[0].id).first()
        self.assertLess(row.done_qty, 2)
        self.assertEqual(round(await row.get_qty_in_product_uom(row.done_qty)), 22)

    async def test_no_stock_means_no_rows(self):
        transfer = await self._confirmed(self.delivery, 10)
        self.assertEqual(await self._rows(transfer), [])
        plan = await self._plan(transfer)
        self.assertEqual(plan.reserved_summary, "0/10 Units")
        self.assertEqual(plan.reserved_color, "red")
        self.assertEqual(transfer.state, "Waiting")

    async def test_reserving_later_adds_rows_for_what_it_holds_only(self):
        await self._stock(4)
        transfer = await self._confirmed(self.delivery, 10)
        self.assertEqual(len(await self._rows(transfer)), 1)

        await self._stock(3)
        await transfer.reserve_available_stock()
        rows = await self._rows(transfer)
        self.assertEqual(len(rows), 2)
        self.assertTrue(all(row.reservation_id for row in rows))
        self.assertAlmostEqual(sum(row.planned_qty for row in rows), 7, places=6)
        plan = await self._plan(transfer)
        self.assertEqual(plan.reserved_summary, "7/10 Units")

        await self._stock(10)
        await transfer.reserve_available_stock()
        plan = await self._plan(transfer)
        self.assertEqual(plan.reserved_summary, "10/10 Units")
        self.assertEqual(plan.reserved_color, "green")

    async def test_unreserve_removes_the_rows_and_keeps_the_demand(self):
        await self._stock(10)
        transfer = await self._confirmed(self.delivery, 10)
        await transfer.action_unreserve_stock()
        self.assertEqual(await self._rows(transfer), [])
        plan = await self._plan(transfer)
        self.assertEqual(plan.quantity, 10)
        self.assertEqual(plan.reserved_summary, "0/10 Units")

    async def test_mark_all_done_ships_what_is_held(self):
        await self._stock(4)
        transfer = await self._confirmed(self.delivery, 10)
        wizard = await get_model("TransferValidateWizard").new({"transfer": transfer.id})
        await wizard.action_mark_all_done()
        rows = await self._rows(transfer)
        self.assertAlmostEqual(sum(row.done_qty for row in rows), 4, places=6)

    async def test_a_transfer_that_does_not_reserve_keeps_rows_for_the_whole_demand(self):
        transfer = await self._confirmed(self.unreserved_delivery, 10)
        rows = await self._rows(transfer)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].planned_qty, 10, places=6)
        await rows[0].compute_reserved_qty()
        self.assertEqual(rows[0].reserved_summary, "10 Units")
        plan = await self._plan(transfer)
        self.assertEqual(plan.reserved_summary, "")

        receipt = await self._confirmed(self.receipt, 6, source=self.supplier, dest=self.stock)
        rows = await self._rows(receipt)
        self.assertAlmostEqual(sum(row.planned_qty for row in rows), 6, places=6)

    async def test_migration_drops_waiting_rows_only(self):
        """A database written before this keeps a placeholder row per shortfall."""
        await self._stock(4)
        transfer = await self._confirmed(self.delivery, 10)
        plan = await self._plan(transfer)
        TransferLine = get_model("TransferLine")
        placeholder = (await TransferLine.create(
            transfer=transfer.id, transfer_plan=plan.id, product_variant=self.variant.id,
            planned_qty=6, uom=plan.uom_id, source_location=self.stock.id,
            dest_location=self.customer.id))[0]
        picked = (await TransferLine.create(
            transfer=transfer.id, transfer_plan=plan.id, product_variant=self.variant.id,
            planned_qty=1, done_qty=1, uom=plan.uom_id, source_location=self.stock.id,
            dest_location=self.customer.id))[0]
        none_type = await self._confirmed(self.unreserved_delivery, 5)
        await TransferLine.flush("TransferLine")

        await drop_waiting_operation_rows(self.env)
        await drop_waiting_operation_rows(self.env)  # idempotent

        remaining = {r["id"] for r in await self.env.conn.fetch(
            "SELECT id FROM transferline WHERE transfer_id = ANY($1::bigint[])",
            [transfer.id, none_type.id])}
        self.assertNotIn(placeholder.id, remaining)
        self.assertIn(picked.id, remaining, "a row with a pick on it is the picker's record")
        held = [row.id for row in await self._rows(transfer) if row.reservation_id]
        self.assertTrue(held and all(i in remaining for i in held))
        self.assertEqual(len([i for i in remaining if i not in held and i != picked.id]), 1,
                         "the None-policy transfer keeps its row")
