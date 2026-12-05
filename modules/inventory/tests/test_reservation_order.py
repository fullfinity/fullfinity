# SPDX-License-Identifier: Apache-2.0
"""Who gets scarce stock — one ordering, wherever stock is handed out to several orders.

The daily sweep reserved waiting deliveries in the Transfer default order, latest-scheduled
first, so when stock was short the orders due last were served and the urgent ones waited,
and the transfer's Priority was read by nothing. A wrong answer with no error, which is why
the order is pinned here rather than described.
"""

from datetime import timedelta

from fullfinity.engine.base import get_model, utc_now
from fullfinity.engine.testing import TestCase


class _ScarceStock(TestCase):
    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        self.stock = await Location.create(name="RO Stock", location_type="Storage")
        self.customer = await Location.create(name="RO Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="RO Warehouse", code="RO-WH")
        self.delivery_type = await TransferType.create(
            name="RO Deliveries", code="RO-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock,
            default_dest_location=self.customer, reservation_policy="Partial",
        )
        product = await Product.create(name="RO Bracket", track_inventory=True, tracking="None",
                                       allow_negative_stock=True)
        self.variant = await ProductVariant.filter(product=product).first()

    async def _delivery(self, due_in_days, quantity=10, priority=0):
        Transfer = get_model("Transfer")
        transfer = (await Transfer.create(
            transfer_type=self.delivery_type, warehouse=self.warehouse,
            source_location=self.stock, dest_location=self.customer,
            scheduled_date=utc_now() + timedelta(days=due_in_days), priority=priority,
        ))[0]
        await get_model("TransferPlan").create(transfer=transfer, product_variant=self.variant,
                                               quantity=quantity)
        await transfer.action_confirm()
        return transfer

    async def _stock(self, quantity):
        await get_model("StockLevel").update_quantity(
            product_variant=self.variant, location=self.stock, quantity_change=quantity)

    async def _held(self, transfer):
        reservations = await get_model("StockReservation").filter(
            origin_model="Transfer", origin_id=transfer.id,
            state__in=["Reserved", "Partially Consumed"]).all()
        return sum(r.quantity - r.quantity_consumed for r in reservations)


class TestTheSweepServesTheMostUrgentFirst(_ScarceStock):
    async def test_the_order_needed_soonest_gets_short_stock(self):
        late = await self._delivery(20)
        soon = await self._delivery(2)
        middle = await self._delivery(10)
        await self._stock(10)

        await get_model("Transfer").run_auto_reserve_waiting()

        self.assertEqual(await self._held(soon), 10, "the order due first was not served first")
        self.assertEqual(await self._held(middle), 0)
        self.assertEqual(await self._held(late), 0)

    async def test_priority_comes_before_the_date(self):
        soon = await self._delivery(2)
        urgent_but_late = await self._delivery(20, priority=1)
        await self._stock(15)

        await get_model("Transfer").run_auto_reserve_waiting()

        self.assertEqual(await self._held(urgent_but_late), 10, "priority was ignored")
        self.assertEqual(await self._held(soon), 5)


class TestAShortfallTakesStockBackFromTheLastInLine(_ScarceStock):
    async def test_the_order_due_last_gives_stock_back_first(self):
        await self._stock(20)
        soon = await self._delivery(2)
        late = await self._delivery(20)
        self.assertEqual((await self._held(soon), await self._held(late)), (10, 10))

        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(product_variant=self.variant, location=self.stock).first()
        await level.update(quantity=10)
        await get_model("StockReservation").reconcile_stock_level(level)

        self.assertEqual(await self._held(soon), 10, "the urgent order lost its stock")
        self.assertEqual(await self._held(late), 0)


class TestOneOrdering(TestCase):
    async def test_the_rule_is_priority_then_needed_by_then_first_raised(self):
        from fullfinity.modules.inventory.models._procurement import RESERVATION_ORDER

        self.assertEqual(RESERVATION_ORDER, ("priority DESC", "scheduled_date ASC", "id ASC"))


class TestTheOriginalSlipIsRefused(TestCase):
    async def test_filtering_move_type_on_a_direction_value_raises(self):
        """The sweep filtered `move_type` on "Outbound" — a value of `direction` — and so
        reserved no delivery for as long as it existed. That filter now refuses to run."""
        from fullfinity.engine.exceptions import ORMError

        with self.assertRaises(ORMError):
            await get_model("TransferType").filter(move_type__in=["Outbound", "Internal"]).count()
        await get_model("TransferType").filter(direction__in=["Outbound", "Internal"]).count()
