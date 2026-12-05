# SPDX-License-Identifier: Apache-2.0
"""Incoming supply is handed out the moment it lands: assigned orders first, then in turn.

Before, an ordinary receipt reserved nothing — the deliveries waiting on those goods stayed
Waiting until someone pressed Reserve or the daily job ran (which, it turned out, never
reserved deliveries at all). And nothing could say "these incoming units are for that order".
"""

from datetime import timedelta
from unittest.mock import patch

from fullfinity.engine.base import get_model, utc_now
from fullfinity.engine.exceptions import UserError
from fullfinity.engine.Q import Q
from fullfinity.engine.testing import TestCase


class _Arrivals(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")

        self.stock = await Location.create(name="SA Stock", location_type="Storage")
        self.vendor = await Location.create(name="SA Vendor", location_type="Supplier")
        self.customer = await Location.create(name="SA Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="SA Warehouse", code="SA-WH")
        self.delivery_type = await TransferType.create(
            name="SA Deliveries", code="SA-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock,
            default_dest_location=self.customer, reservation_policy="Partial",
        )
        self.receipt_type = await TransferType.create(
            name="SA Receipts", code="SA-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor,
            default_dest_location=self.stock, backorder_policy="Always",
        )
        product = await Product.create(name="SA Bracket", track_inventory=True, tracking="None")
        self.variant = await get_model("ProductVariant").filter(product=product).first()

    async def _transfer(self, kind, quantity, due_in_days=5, priority=0):
        Transfer = get_model("Transfer")
        inbound = kind == "in"
        transfer = (await Transfer.create(
            transfer_type=self.receipt_type if inbound else self.delivery_type,
            warehouse=self.warehouse,
            source_location=self.vendor if inbound else self.stock,
            dest_location=self.stock if inbound else self.customer,
            scheduled_date=utc_now() + timedelta(days=due_in_days), priority=priority,
        ))[0]
        await get_model("TransferPlan").create(transfer=transfer, product_variant=self.variant, quantity=quantity)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def _receive(self, receipt, quantity):
        receipt = await get_model("Transfer").filter(id=receipt.id).prefetch_related("lines").first()
        left = quantity
        for line in receipt.lines or []:
            take = min(left, line.planned_qty)
            await line.update(done_qty=take)
            left -= take
        receipt = await get_model("Transfer").filter(id=receipt.id).first()
        await receipt.with_ctx(skip_validate_wizard=True, create_backorder=True).action_validate()

    async def _held(self, transfer):
        reservations = await get_model("StockReservation").filter(
            origin_model="Transfer", origin_id=transfer.id,
            state__in=["Reserved", "Partially Consumed"]).all()
        return sum(r.quantity - r.quantity_consumed for r in reservations)

    async def _plan(self, transfer):
        return await get_model("TransferPlan").filter(transfer=transfer.id).first()


class TestArrivalHandsStockOut(_Arrivals):
    async def test_a_receipt_reserves_the_waiting_deliveries_at_once_most_urgent_first(self):
        later = await self._transfer("out", 10, due_in_days=9)
        sooner = await self._transfer("out", 10, due_in_days=2)
        receipt = await self._transfer("in", 15)

        await self._receive(receipt, 15)

        self.assertEqual(await self._held(sooner), 10, "the urgent delivery waited for the nightly job")
        self.assertEqual(await self._held(later), 5)

    async def test_assigned_units_go_to_their_order_ahead_of_the_queue(self):
        urgent = await self._transfer("out", 10, due_in_days=1, priority=1)
        chosen = await self._transfer("out", 10, due_in_days=20)
        receipt = await self._transfer("in", 10)
        await get_model("SupplyAssignment").assign(await self._plan(chosen), 6, supply_transfer=receipt)

        await self._receive(receipt, 10)

        self.assertEqual(await self._held(chosen), 6, "the assigned units went to someone else")
        self.assertEqual(await self._held(urgent), 4)
        assignment = await get_model("SupplyAssignment").filter(demand_transfer=chosen.id).first()
        self.assertEqual((assignment.state, assignment.quantity_reserved), ("Reserved", 6))

    async def test_what_did_not_arrive_stays_promised_on_the_backorder(self):
        first = await self._transfer("out", 10, due_in_days=2)
        second = await self._transfer("out", 10, due_in_days=4)
        receipt = await self._transfer("in", 20)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(await self._plan(first), 10, supply_transfer=receipt)
        await SupplyAssignment.assign(await self._plan(second), 10, supply_transfer=receipt)

        await self._receive(receipt, 12)

        self.assertEqual(await self._held(first), 10)
        self.assertEqual(await self._held(second), 2)
        backorder = await get_model("Transfer").filter(backorder_of=receipt.id).first()
        self.assertIsNotNone(backorder)
        moved = await SupplyAssignment.filter(supply_transfer=backorder.id, state="Assigned").all()
        self.assertEqual([(a.demand_transfer_id, a.quantity) for a in moved], [(second.id, 8)])

        await self._receive(backorder, 8)
        self.assertEqual(await self._held(second), 10)

    async def test_cannot_assign_more_than_the_supply_has_left(self):
        receipt = await self._transfer("in", 10)
        one = await self._transfer("out", 8)
        two = await self._transfer("out", 8)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(await self._plan(one), 8, supply_transfer=receipt)
        with self.assertRaises(UserError):
            await SupplyAssignment.assign(await self._plan(two), 3, supply_transfer=receipt)
        await SupplyAssignment.assign(await self._plan(two), 2, supply_transfer=receipt)

    async def test_a_cancelled_receipt_voids_what_was_promised_from_it(self):
        receipt = await self._transfer("in", 10)
        demand = await self._transfer("out", 5)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(await self._plan(demand), 5, supply_transfer=receipt)
        await receipt.action_cancel()
        assignment = await SupplyAssignment.filter(demand_transfer=demand.id).first()
        self.assertEqual(assignment.state, "Cancelled")

    async def test_a_failed_reservation_leaves_the_order_as_it_was_and_the_receipt_still_validates(self):
        demand = await self._transfer("out", 5)
        receipt = await self._transfer("in", 5)
        SupplyAssignment = get_model("SupplyAssignment")
        await SupplyAssignment.assign(await self._plan(demand), 5, supply_transfer=receipt)
        Transfer = get_model("Transfer")
        Contact = get_model("Contact")
        marker = "sa half-reserved marker"

        async def failing(self, supply_arrived=False, caps=None):
            await Contact.create(name=marker)  # a write made before the failure
            raise UserError("reservation failed part-way")

        with patch.object(Transfer, "reserve_available_stock", failing):
            await self._receive(receipt, 5)

        self.assertEqual((await Transfer.filter(id=receipt.id).first()).state, "Done")
        self.assertEqual(await Contact.filter(name=marker).count(), 0, "the failed half was committed")
        assignment = await SupplyAssignment.filter(demand_transfer=demand.id).first()
        self.assertEqual(assignment.state, "Assigned")
