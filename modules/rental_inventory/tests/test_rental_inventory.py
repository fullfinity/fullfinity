# SPDX-License-Identifier: Apache-2.0
"""Bridge: rentals drawn from — and returned to — real warehouse stock.

Two things this bridge must get right, both of which fail silently:

  * **The toggle is off by default.** A rental fleet is normally its own pool,
    not sellable warehouse stock. With the toggle off, pickup and return must not
    touch on-hand at all, and availability must keep using the variant's
    "Units for Rent". If the bridge moved stock unconditionally, installing
    Inventory alongside Rental would start failing pickups on "insufficient
    stock" for equipment the business owns outright.

  * **A partial return moves the DELTA, not the cumulative returned quantity.**
    `qty_returned` accumulates across returns, so restocking off that field
    instead of the per-return delta double-counts every unit returned in an
    earlier batch — inventing stock that does not exist.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_inventory
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class RentalInventoryTestBase(TestCase):
    async def setUp(self):
        self.RentalOrder = get_model("RentalOrder")
        self.RentalOrderLine = get_model("RentalOrderLine")
        self.RentalReservation = get_model("RentalReservation")
        self.RentalPricing = get_model("RentalPricing")
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")
        self.StockLevel = get_model("StockLevel")
        self.Warehouse = get_model("Warehouse")
        self.Contact = get_model("Contact")
        self.Currency = get_model("Currency")

        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.contact = (await self.Contact.create(name="Rental Stock Customer"))[0]
        self.warehouse = await self.Warehouse.filter().order_by("sequence ASC").first()
        if self.warehouse:
            await self.warehouse.fetch_related("location_stock")

        self.start = utc_now().replace(microsecond=0) + timedelta(days=7)
        self.end = self.start + timedelta(days=3)

    async def _set_toggle(self, on):
        await set_param("rental_manage_warehouse_stock", "true" if on else "false")
        params_cache.invalidate(self.env.db_name)

    async def _rentable(self, name="Stocked Excavator", tracked=True, rental_quantity=0.0):
        product = (await self.Product.create(
            name=name, is_rentable=True, track_inventory=tracked, sale_price=50.0,
        ))[0]
        await self.RentalPricing.create(product=product.id, period="Day", price=50.0)
        variant = await self.ProductVariant.filter(product=product.id).first()
        await variant.update(rental_quantity=rental_quantity)
        return await self.ProductVariant.filter(id=variant.id).first()

    async def _stock(self, variant, qty):
        await self.StockLevel.update_quantity(
            product_variant=variant, location=self.warehouse.location_stock, quantity_change=qty
        )

    async def _on_hand(self, variant):
        levels = await self.StockLevel.filter(
            product_variant=variant.id, location=self.warehouse.location_stock.id
        ).all()
        return sum(l.quantity or 0.0 for l in levels)

    async def _order(self, variant, qty=1.0):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
            warehouse=self.warehouse.id,
        ))[0]
        await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id,
            quantity=qty, description="Stocked rental line",
        )
        return await self.RentalOrder.filter(id=order.id).first()

    async def _reload(self, order):
        return await self.RentalOrder.filter(id=order.id).first()

    async def _pickup(self, order):
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        return await self._reload(order)

    async def _return(self, order, qty=None):
        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        defaults = await Wizard._default_get({"active_id": order.id})
        wizard.lines = defaults.get("lines") or []
        for wl in wizard.lines:
            if qty is not None:
                wl.qty_returned = qty
        await wizard.action_confirm_return()
        return await self._reload(order)


class TestToggleOff(RentalInventoryTestBase):
    """Default install: Rental + Inventory coexist without touching each other."""

    async def setUp(self):
        await super().setUp()
        await self._set_toggle(False)

    async def test_pickup_does_not_move_stock(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable(rental_quantity=5.0)
        await self._stock(variant, 10)

        order = await self._order(variant, qty=2.0)
        await self._pickup(order)

        self.assertEqual(await self._on_hand(variant), 10.0, "warehouse stock must be untouched")

    async def test_pickup_succeeds_with_no_warehouse_stock_at_all(self):
        """The fleet is its own pool — a rental must not fail on 'insufficient
        stock' for equipment that was never received into the warehouse."""
        if not self.warehouse:
            self.skipTest("no warehouse fixture")
        variant = await self._rentable(rental_quantity=3.0)

        order = await self._order(variant, qty=2.0)
        order = await self._pickup(order)
        self.assertEqual(order.state, "Picked Up")

    async def test_availability_uses_the_units_for_rent_count(self):
        variant = await self._rentable(rental_quantity=4.0)
        await self._stock(variant, 99)

        total = await self.RentalReservation.get_total_rentable(variant)
        self.assertEqual(total, 4.0, "the owned-fleet count is the ceiling, not on-hand")


class TestToggleOn(RentalInventoryTestBase):
    """Opted in: the rental fleet IS warehouse stock."""

    async def setUp(self):
        await super().setUp()
        await self._set_toggle(True)

    async def test_availability_reads_on_hand(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable(rental_quantity=0.0)
        await self._stock(variant, 6)

        total = await self.RentalReservation.get_total_rentable(variant)
        self.assertEqual(total, 6.0)

    async def test_units_out_on_rent_still_count_as_owned(self):
        """A camera in a customer's hands left the warehouse but is still owned
        and coming back — if it dropped out of the owned pool, next month's
        window would show fewer units than the business actually has."""
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 5)

        order = await self._order(variant, qty=2.0)
        await self._pickup(order)

        self.assertEqual(await self._on_hand(variant), 3.0, "two units shipped out")
        total = await self.RentalReservation.get_total_rentable(variant)
        self.assertEqual(total, 5.0, "3 on hand + 2 out on rent = 5 owned")

    async def test_pickup_ships_stock_out(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 10)

        order = await self._order(variant, qty=3.0)
        await self._pickup(order)

        self.assertEqual(await self._on_hand(variant), 7.0)

    async def test_return_brings_stock_back(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 10)

        order = await self._order(variant, qty=3.0)
        order = await self._pickup(order)
        await self._return(order)

        self.assertEqual(await self._on_hand(variant), 10.0, "everything came back")

    async def test_partial_returns_restock_only_the_delta(self):
        """The regression this bridge's `returned_now` map exists to prevent:
        restocking off the cumulative `qty_returned` would put 2 + 4 = 6 units
        back after returning 2 then 2 more, inventing stock from nothing."""
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 10)

        order = await self._order(variant, qty=4.0)
        order = await self._pickup(order)
        self.assertEqual(await self._on_hand(variant), 6.0)

        order = await self._return(order, qty=2.0)
        self.assertEqual(await self._on_hand(variant), 8.0, "2 back, not 2 cumulative")

        order = await self._return(order, qty=2.0)
        self.assertEqual(
            await self._on_hand(variant), 10.0,
            "the second return adds 2 more, not the cumulative 4",
        )

    async def test_a_non_tracked_product_moves_no_stock(self):
        """Services and intangibles have no stock to move. (Overbooking is enabled
        here to get past the availability gate — see the test below for why.)"""
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        await set_param("rental_allow_overbooking", "true")
        params_cache.invalidate(self.env.db_name)

        variant = await self._rentable(name="Operator Service", tracked=False, rental_quantity=5.0)
        order = await self._order(variant, qty=1.0)
        order = await self._pickup(order)

        self.assertEqual(order.state, "Picked Up")
        self.assertEqual(await self._on_hand(variant), 0.0)

    async def test_service_lines_are_unrentable_while_warehouse_stock_is_on(self):
        """Documents a real inconsistency rather than the ideal behaviour.

        `_move_rental_stock` deliberately skips products that aren't inventory-
        tracked, but `get_total_rentable` has no matching carve-out: it reads
        on-hand, a service has none, so availability is 0 and the order cannot be
        confirmed at all. A rental with an Operator or Delivery service line is
        therefore unconfirmable whenever the warehouse toggle is on.

        If `get_total_rentable` is taught to fall back to the base fleet count for
        non-tracked products (mirroring the move-side carve-out), this test should
        be inverted to assert the confirm succeeds."""
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable(name="Delivery Service", tracked=False, rental_quantity=5.0)
        order = await self._order(variant, qty=1.0)

        from fullfinity.engine.base import UserError
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_pickup_relocates_to_on_rent_not_to_a_customer(self):
        """Out on rent is still ours: the units sit at the warehouse's On Rent location,
        a Storage location of the company's own, not at a Customer location."""
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 5)

        order = await self._order(variant, qty=2.0)
        await self._pickup(order)

        warehouse = await self.Warehouse.filter(id=self.warehouse.id).first()
        on_rent = await warehouse.rental_location()
        self.assertEqual(on_rent.location_type, "Storage")
        self.assertEqual(on_rent.warehouse_id, warehouse.id)
        levels = await self.StockLevel.filter(product_variant=variant.id, location=on_rent.id).all()
        self.assertEqual(sum(l.quantity for l in levels), 2.0)
        customer = await self.StockLevel.filter(
            product_variant=variant.id, location__location_type="Customer"
        ).all()
        self.assertEqual(sum(l.quantity for l in customer), 0.0, "nothing was shipped to a customer location")

    async def test_pickup_records_a_move(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 5)

        order = await self._order(variant, qty=2.0)
        order = await self._pickup(order)

        TransferMove = get_model("TransferMove")
        moves = await TransferMove.filter(origin=order.name).all()
        self.assertTrue(moves, "pickup should record a stock move naming the rental")
        self.assertEqual(sum(m.quantity or 0.0 for m in moves), 2.0)

    async def test_return_move_is_labelled_as_a_return(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._rentable()
        await self._stock(variant, 5)

        order = await self._order(variant, qty=2.0)
        order = await self._pickup(order)
        await self._return(order)

        TransferMove = get_model("TransferMove")
        moves = await TransferMove.filter(origin=f"Return {order.name}").all()
        self.assertTrue(moves, "the inbound leg should be traceable to the rental")


class TestWarehouseDefault(RentalInventoryTestBase):
    async def test_a_rental_defaults_to_a_warehouse(self):
        """The field is required=True once the bridge is installed, so the
        default has to resolve or every rental create fails."""
        if not self.warehouse:
            self.skipTest("no warehouse fixture")
        variant = await self._rentable(rental_quantity=1.0)
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        order = await self._reload(order)
        self.assertIsNotNone(order.warehouse_id)


class LessorBooksBase(RentalInventoryTestBase):
    """A company running automated (perpetual) valuation, with five generators bought at 100
    each in its own warehouse — the books a lessor's rentals are checked against. Shared with
    the fleet-asset bridge's tests."""

    requires_modules = ["inventory_accounting"]

    async def setUp(self):
        await super().setUp()
        await self._set_toggle(True)
        Company = get_model("Company")
        Account = get_model("Account")
        Journal = get_model("Journal")
        Sequence = get_model("Sequence")
        Location = get_model("Location")
        ProductCategory = get_model("ProductCategory")
        CompanyConfig = get_model("CompanyConfig")

        self.company = (await Company.create(name="Lessor Co"))[0]
        await self.company.update(currency=self.currency.id)
        self.valuation = (await Account.create(name="Lease Stock", code="LS-VAL", type="Current Assets"))[0]
        self.grir = (await Account.create(name="Lease GRNI", code="LS-GRNI", type="Current Liability"))[0]
        self.cogs = (await Account.create(name="Lease COGS", code="LS-COGS", type="Expense"))[0]
        self.adjustment = (await Account.create(name="Lease Write-off", code="LS-ADJ", type="Expense"))[0]
        for account in (self.valuation, self.grir, self.cogs, self.adjustment):
            await account.update(companies=[["link", self.company.id]])
        seq = (await Sequence.create(name="Lease Seq", prefix="LS-", next_number=1, size=5))[0]
        self.journal = (await Journal.create(
            name="Lease Inventory Journal", type="Miscellaneous", company=self.company.id,
            currency=self.currency.id, numbering_sequence=seq.id,
        ))[0]
        await CompanyConfig.set_value("inventory_journal", self.journal.id, self.company.id)
        await CompanyConfig.set_value("perpetual_inventory", True, self.company.id)

        self.supplier = (await Location.create(name="Lease Supplier", location_type="Supplier"))[0]
        self.lessor_wh = (await self.Warehouse.create(name="Lessor WH", code="LWH", company=self.company))[0]
        await self.lessor_wh.fetch_related("location_stock")
        self.category = (await ProductCategory.create(name="Lease Fleet", costing_method="FIFO"))[0]
        await self.category.update(
            stock_valuation_account=self.valuation.id, grni_account=self.grir.id,
            stock_adjustment_account=self.adjustment.id, expense_account=self.cogs.id,
        )
        product = (await self.Product.create(
            name="Lease Generator", is_rentable=True, track_inventory=True, tracking="None",
            sale_price=80.0, cost_price=100.0, category=self.category.id,
        ))[0]
        await self.RentalPricing.create(product=product.id, period="Day", price=80.0)
        self.variant = await self.ProductVariant.filter(product=product.id).first()
        # Five generators bought at 100 each → 500 of stock on the books.
        await get_model("TransferMove").record(
            product_variant=self.variant, quantity=5, source_location=self.supplier,
            dest_location=self.lessor_wh.location_stock, move_type="Receipt", unit_cost=100.0,
        )

    async def _lessor_order(self, qty):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, company=self.company.id,
            rental_start=self.start, rental_end=self.end, warehouse=self.lessor_wh.id,
        ))[0]
        await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=self.variant.id,
            quantity=qty, description="Generator hire",
        )
        return await self._reload(order)

    async def _entries(self):
        return await get_model("JournalEntry").filter(journal=self.journal.id).all()

    async def _gl(self, account):
        lines = await get_model("JournalEntryLine").filter(account=account.id).prefetch_related("entry").all()
        return round(sum(l.debit - l.credit for l in lines if l.entry and l.entry.state == "Posted"), 2)

    async def _subledger(self):
        rows = await get_model("CostLayer").filter(
            product_variant=self.variant.id, company=self.company.id
        ).values_list("total_cost", "remaining_qty").all()
        return round(sum(float(r[0] or 0) for r in rows), 2), round(sum(float(r[1] or 0) for r in rows), 3)

class TestOperatingLeaseValuation(LessorBooksBase):
    """A rental is an operating lease: the lessor keeps the asset on its books.

    So under automated (perpetual) valuation, pickup and return must post NOTHING — no cost
    of sales, no valuation entry — and the stock subledger must still hold the units at what
    they cost. Only a unit that never comes back leaves the books, at its cost, as a loss.
    Before this, pickup was a Delivery to the Customer location: it issued the units at cost
    and booked cost of sales as if they had been sold.
    """

    async def test_pickup_and_return_post_nothing_and_keep_the_value(self):
        after_receipt = len(await self._entries())
        self.assertEqual(await self._gl(self.valuation), 500.0)

        order = await self._pickup(await self._lessor_order(2.0))
        self.assertEqual(order.state, "Picked Up")
        self.assertEqual(len(await self._entries()), after_receipt, "pickup posts no entry")
        self.assertEqual(await self._gl(self.cogs), 0.0, "no cost of sales on a lease")
        self.assertEqual(await self._gl(self.valuation), 500.0, "the fleet stays on the books")
        self.assertEqual(await self._subledger(), (500.0, 5.0), "all five units still carried at cost")

        await self._return(order)
        self.assertEqual(len(await self._entries()), after_receipt, "return posts no entry")
        self.assertEqual(await self._gl(self.cogs), 0.0)
        self.assertEqual(await self._gl(self.valuation), 500.0)
        self.assertEqual(await self._subledger(), (500.0, 5.0))
        levels = await self.StockLevel.filter(
            product_variant=self.variant.id, location=self.lessor_wh.location_stock.id
        ).all()
        self.assertEqual(sum(l.quantity for l in levels), 5.0)

    async def test_units_on_rent_count_toward_the_owned_fleet(self):
        await self._pickup(await self._lessor_order(2.0))
        total = await self.RentalReservation.get_total_rentable(self.variant, company=self.company)
        self.assertEqual(total, 5.0, "3 on the shelf + 2 at On Rent — no unit counted twice")

    async def test_a_lost_unit_is_written_off_at_cost(self):
        order = await self._pickup(await self._lessor_order(2.0))
        before = len(await self._entries())

        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        wizard.lines = (await Wizard._default_get({"active_id": order.id})).get("lines") or []
        for wl in wizard.lines:
            wl.qty_returned = 1.0
            wl.return_condition = "Lost"
            wl.damage_charge = 150.0
        await wizard.action_confirm_return()

        self.assertEqual(len(await self._entries()), before + 1, "one write-off entry for the lost unit")
        self.assertEqual(await self._gl(self.adjustment), 100.0, "the loss is the unit's cost")
        self.assertEqual(await self._gl(self.valuation), 400.0)
        self.assertEqual(await self._gl(self.cogs), 0.0, "a loss is not a sale")
        self.assertEqual(await self._subledger(), (400.0, 4.0))

        line = await self.RentalOrderLine.filter(order=order.id, display_type="Product").first()
        self.assertEqual(line.qty_lost, 1.0)
        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up", "the other unit is still out")

        # The remaining unit comes back to the shelf without touching the books.
        await self._return(order)
        self.assertEqual(len(await self._entries()), before + 1)
        self.assertEqual(await self._subledger(), (400.0, 4.0))
        self.assertEqual((await self._reload(order)).state, "Returned")
