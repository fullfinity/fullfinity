# SPDX-License-Identifier: Apache-2.0
"""Fixture test for the rental_inventory `data` ledger hook (schema_changes.yaml).

Run with:
    ./fullfinity-server -c config.yaml test --module rental_inventory -k test_schema_replay
"""

from fullfinity.engine.base import env_ctx, get_model

from fullfinity.modules.rental.migrations import record_handover_movements
from fullfinity.modules.rental_inventory.migrations import bring_rented_stock_back_onto_the_books
from fullfinity.modules.rental_inventory.tests.test_rental_inventory import RentalInventoryTestBase


class BringRentedStockBackOntoTheBooksTest(RentalInventoryTestBase):
    """`data` id=1: an order picked up the old way (a delivery to the Customer location) has
    its outstanding units brought back to On Rent, at what the pickup issued them at."""

    async def setUp(self):
        await super().setUp()
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        await self._set_toggle(True)
        Location = get_model("Location")
        self.customer_loc = (await Location.create(name="Legacy Customers", location_type="Customer"))[0]
        self.variant = await self._rentable(name="Legacy Mixer")
        await self._stock(self.variant, 5)
        self.order = await self._order(self.variant, qty=3.0)
        await self.order.action_confirm()
        await self.order.update(state="Picked Up")
        # The old pickup: a Delivery out of stock to the Customer location.
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=3.0,
            source_location=self.warehouse.location_stock, dest_location=self.customer_loc,
            move_type="Delivery", origin=self.order.name,
        )
        # Rental's own upgrade runs first (dependencies replay before dependants): an order out
        # before the handover ledger gets its pickup recorded on it.
        await get_model("RentalOrder").filter(id=self.order.id).update(picked_up_at=self.order.rental_start)
        await record_handover_movements(env_ctx.get())

    async def _at(self, location):
        levels = await self.StockLevel.filter(product_variant=self.variant.id, location=location.id).all()
        return sum(l.quantity for l in levels)

    async def test_outstanding_units_come_back_to_on_rent(self):
        await bring_rented_stock_back_onto_the_books(env_ctx.get())

        warehouse = await self.Warehouse.filter(id=self.warehouse.id).first()
        on_rent = await warehouse.rental_location()
        self.assertEqual(await self._at(on_rent), 3.0)

        # Returning the order now relocates from On Rent to the shelf, like any new one.
        order = await self._return(await self._reload(self.order))
        self.assertEqual(order.state, "Returned")
        self.assertEqual(await self._at(on_rent), 0.0)
        self.assertEqual(await self._on_hand(self.variant), 5.0)

    async def test_what_already_came_back_is_netted_off(self):
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=1.0,
            source_location=self.customer_loc, dest_location=self.warehouse.location_stock,
            move_type="Internal", origin=f"Return {self.order.name}",
        )
        await bring_rented_stock_back_onto_the_books(env_ctx.get())

        warehouse = await self.Warehouse.filter(id=self.warehouse.id).first()
        self.assertEqual(await self._at(await warehouse.rental_location()), 2.0)

    async def test_replay_is_idempotent(self):
        env = env_ctx.get()
        await bring_rented_stock_back_onto_the_books(env)
        await bring_rented_stock_back_onto_the_books(env)

        warehouse = await self.Warehouse.filter(id=self.warehouse.id).first()
        self.assertEqual(await self._at(await warehouse.rental_location()), 3.0)
