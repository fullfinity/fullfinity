# SPDX-License-Identifier: Apache-2.0
"""A sale over the counter re-plans the reservation it takes stock from — it is not blocked.

A till sells what is physically on the shelf (`allow_negative=True` on its delivery move),
even when that stock was reserved for a confirmed delivery. The delivery must then be
re-planned to what is still on hand: its reservation shrinks, and validating it ships what is
left instead of failing with "Insufficient stock" on goods it was told were reserved. Found by
the simulated-company run (tests/simulated_company.py), where a delivery reserved 3 lamps, the
till sold 2, and the delivery could no longer be validated at all.

Run:
    ./fullfinity-server -c config.yaml test --module inventory -k test_till_sale_replans_reservation
"""
from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTillSaleReplansReservation(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        self.company = (await get_model("Company").create(name="Till Replan Co"))[0]
        self.stock = (await Location.create(name="TR Stock", location_type="Storage"))[0]
        self.customer = (await Location.create(name="TR Customer", location_type="Customer"))[0]
        self.warehouse = (await get_model("Warehouse").create(name="TR WH", code="TR-WH", company=self.company))[0]
        self.delivery_type = (await get_model("TransferType").create(
            name="TR Deliveries", code="TR-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock,
            default_dest_location=self.customer, reservation_policy="Partial",
        ))[0]
        product = (await get_model("Product").create(name="TR Lamp", default_code="TR-LAMP",
                                                     track_inventory=True, tracking="None"))[0]
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=3, dest_location=self.stock,
            move_type="Adjustment", unit_cost=5.0, origin="test")

    async def _delivery(self, quantity):
        Transfer = get_model("Transfer")
        transfer = (await Transfer.create(
            transfer_type=self.delivery_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer))[0]
        await get_model("TransferPlan").create(transfer=transfer, product_variant=self.variant, quantity=quantity)
        await transfer.action_confirm()
        return await Transfer.filter(id=transfer.id).first()

    async def test_reserved_stock_sold_at_the_till_replans_the_delivery(self):
        delivery = await self._delivery(3)
        self.assertEqual(delivery.state, "Ready")

        # The till sells 2 of the 3 reserved units — exactly as PosSale records it.
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=2, source_location=self.stock,
            dest_location=self.customer, move_type="Delivery", origin="till", allow_negative=True)

        lines = await get_model("TransferLine").filter(transfer=delivery).all()
        held = sum(line.planned_qty for line in lines if line.reservation_id)
        self.assertAlmostEqual(held, 1.0, places=3, msg="the delivery holds what is left, no more, no less")

        # What is still reserved can be shipped; the rest follows as a backorder.
        delivery = await get_model("Transfer").filter(id=delivery.id).first()
        if held:
            for line in lines:
                if line.reservation_id:
                    await line.update(done_qty=line.planned_qty)
            await delivery.with_ctx(create_backorder=True).action_validate()
            delivery = await get_model("Transfer").filter(id=delivery.id).first()
            self.assertEqual(delivery.state, "Done")
        level = await get_model("StockLevel").filter(product_variant=self.variant, location=self.stock).first()
        self.assertGreaterEqual(level.quantity, 0.0)

    async def test_a_till_sale_takes_only_what_it_needs_from_the_reservation(self):
        """Selling 1 of 3 reserved units leaves the delivery holding the other 2 — the
        reservation is trimmed to what is on hand, not dropped altogether."""
        delivery = await self._delivery(3)
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=1, source_location=self.stock,
            dest_location=self.customer, move_type="Delivery", origin="till", allow_negative=True)

        lines = await get_model("TransferLine").filter(transfer=delivery).all()
        held = sum(line.planned_qty for line in lines if line.reservation_id)
        self.assertAlmostEqual(held, 2.0, places=3)
        delivery = await get_model("Transfer").filter(id=delivery.id).first()
        self.assertEqual(delivery.state, "Ready")
        level = await get_model("StockLevel").filter(product_variant=self.variant, location=self.stock).first()
        await level.compute_reserved_quantity()
        self.assertAlmostEqual(level.reserved_quantity, 2.0, places=3)
