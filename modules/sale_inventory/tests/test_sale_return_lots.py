# SPDX-License-Identifier: Apache-2.0
"""Returning tracked goods keeps the lot/serial identity end to end.

Delivering serial-tracked goods records WHICH serials left. Returning them has to name
which of those come back — in the Return Items grid, on the return record, and on the
inbound receipt the return raises — otherwise traceability stops dead at the return: the
serials stay marked as sold while the warehouse is asked to receive anonymous units.

The wizard is driven the way the browser drives it (serialize the wizard instance, post
the rows back through `Model.new`), because that round trip is where the relations on an
in-memory grid row are lost if the serializer drops them.

Run with:
    ./fullfinity-server -c config.yaml test --module sale_inventory -k test_serial
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import serialize


class SerialReturnTestBase(TestCase):
    """A confirmed order for 3 serial-tracked units, delivered as 3 named serials."""

    tracking = "Serial"
    serial_names = ["SRT-0001", "SRT-0002", "SRT-0003"]

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        Lot = get_model("Lot")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Pricelist = get_model("Pricelist")
        Currency = get_model("Currency")

        self.company = await Company.create(name="Serial Return Co")
        self.stock_location = await Location.create(name="SR Stock", location_type="Storage")
        self.customer_location = await Location.create(name="SR Customer", location_type="Customer")
        self.warehouse = await Warehouse.create(name="SR WH", code="SRW", company=self.company)
        self.delivery_type = await TransferType.create(
            name="SR Deliveries", code="SRT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.customer_location, reservation_policy="Partial",
        )
        self.return_type = await TransferType.create(
            name="SR Returns", code="SRT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.customer_location,
            default_dest_location=self.stock_location,
        )

        self.product = await Product.create(
            name="SR Tracked Product", track_inventory=True, tracking=self.tracking
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lots = []
        for name in self.serial_names:
            lot = await Lot.create(
                name=name, product=self.product, lot_type=self.tracking, company=self.company
            )
            self.lots.append(lot)
            await StockLevel.update_quantity(
                product_variant=self.variant,
                location=self.stock_location,
                quantity_change=1,
                lot=lot,
            )

        self.currency = await Currency.filter().first()
        self.pricelist = await Pricelist.filter(active=True).first() or await Pricelist.create(
            name="SR Default", currency=self.currency,
        )
        self.contact = await Contact.create(name="SR Customer Co")

    async def _delivered_order(self, quantity=3, unit_price=100.0):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="SR Widget",
            product_variant=self.variant.id, quantity=quantity, unit_price=unit_price,
        )
        await order.action_confirm()
        delivery = await Transfer.filter(origin=order.name).first()
        await self._validate_transfer(delivery)
        return await SaleOrder.filter(id=order.id).first()

    async def _validate_transfer(self, transfer):
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def _receipt_for(self, order):
        """The restock receipt the order's latest return raised, found through the link
        the return itself keeps — not by matching text in the transfer's origin."""
        SaleReturn = get_model("SaleReturn")
        sale_return = (
            await SaleReturn.filter(sale_order=order.id)
            .prefetch_related("receipt")
            .order_by("id DESC")
            .first()
        )
        self.assertIsNotNone(sale_return, "no return was created for this order")
        self.assertIsNotNone(sale_return.receipt, "the return must link the receipt it raised")
        return sale_return.receipt

    async def _wizard_payload(self, order):
        """The wizard defaults exactly as the client receives them (serialized)."""
        Wizard = get_model("SaleReturnWizard")
        instance = await Wizard.new({}, True, ctx={"active_id": order.id})
        return await serialize(instance)

    async def _submit(self, order, payload, quantities, use_toggle=False):
        """Post the grid back with `quantities` typed in, as the browser does.

        `use_toggle=True` flips the serial rows' Return checkbox WITHOUT touching the
        quantity cell — the shape the client posts when the user clicks the toggle and
        the UI effect hasn't been round-tripped, so the server has to resolve it.
        """
        Wizard = get_model("SaleReturnWizard")
        rows = []
        for index, row in enumerate(payload.get("lines") or []):
            row = dict(row)
            if use_toggle and row.get("is_serial"):
                row["returning"] = bool(quantities.get(index))
            else:
                row["quantity"] = quantities.get(index, 0.0)
            row["command"] = "E"
            rows.append(row)
        inputs = {**payload, "lines": rows}
        wizard = await Wizard.new(inputs, ctx={"active_id": order.id})
        return wizard


class TestSerialReturnWizard(SerialReturnTestBase):
    async def test_serial_grid_lists_one_row_per_delivered_serial(self):
        """The grid names the serials instead of showing one anonymous quantity."""
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        rows = payload["lines"]

        self.assertEqual(len(rows), 3, f"expected one row per delivered serial: {rows}")
        self.assertEqual({r["lot_name"] for r in rows}, set(self.serial_names))
        # Each serial is a single unit, so each row caps at 1.
        self.assertEqual({r["returnable"] for r in rows}, {1.0})
        # The row's lot must survive serialization: it is the only copy (the row is
        # in-memory and is posted straight back to run the action).
        self.assertTrue(all(isinstance(r.get("lot"), dict) and r["lot"].get("id") for r in rows), rows)

    async def test_return_records_the_serials_that_came_back(self):
        """Confirming records which serials returned — the return is the audit trail."""
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        returning = [r for r in payload["lines"] if r["lot_name"] in self.serial_names[:2]]
        indexes = {payload["lines"].index(r): 1.0 for r in returning}

        wizard = await self._submit(order, payload, indexes)
        sale_return = await wizard._create_return()

        SaleReturn = get_model("SaleReturn")
        sale_return = await SaleReturn.filter(id=sale_return.id).prefetch_related("lines").first()
        lines = [l for l in sale_return.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(lines), 1, "two serials of one order line = one return line")
        self.assertAlmostEqual(lines[0].quantity, 2.0, places=2)

        await lines[0].fetch_related("lots", "lots__lot")
        self.assertEqual(
            {rl.lot.name for rl in lines[0].lots}, set(self.serial_names[:2])
        )
        self.assertEqual({rl.quantity for rl in lines[0].lots}, {1.0})
        # And it reads back as text on the record itself.
        line = await get_model("SaleReturnLine").filter(id=lines[0].id).first()
        for name in self.serial_names[:2]:
            self.assertIn(name, line.lot_summary or "")

    async def test_receipt_is_raised_against_those_serials(self):
        """The restock receipt arrives pre-assigned to the returned serials — one unit
        per line, because that is how a serial receipt is received."""
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")

        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        indexes = {
            payload["lines"].index(r): 1.0
            for r in payload["lines"]
            if r["lot_name"] in self.serial_names[:2]
        }
        wizard = await self._submit(order, payload, indexes)
        await wizard.action_create_confirm()

        receipt = await self._receipt_for(order)

        plans = await TransferPlan.filter(transfer=receipt.id).prefetch_related("lot").all()
        self.assertEqual(len(plans), 2, "one demand line per returned serial")
        self.assertEqual({p.quantity for p in plans}, {1.0})
        self.assertEqual({p.lot.name for p in plans if p.lot}, set(self.serial_names[:2]))

        # The lot reaches the line the warehouse actually receives, so nobody re-keys it.
        lines = await TransferLine.filter(transfer=receipt.id).prefetch_related("lot").all()
        self.assertEqual({l.lot.name for l in lines if l.lot}, set(self.serial_names[:2]))

        # Receiving them puts those exact serials back on hand and nets delivered down.
        # (Which location they land in is the receipt type's business — putaway may route
        # them — so the claim under test is that the SERIAL is on hand again.)
        await self._validate_transfer(receipt)
        StockLevel = get_model("StockLevel")
        for lot in self.lots[:2]:
            levels = await StockLevel.filter(product_variant=self.variant.id, lot=lot.id).all()
            on_hand = sum(float(lv.quantity or 0) for lv in levels)
            self.assertAlmostEqual(on_hand, 1.0, places=2, msg=f"{lot.name} not back in stock")
        line = await get_model("SaleOrderLine").filter(order=order.id, display_type="Product").first()
        self.assertAlmostEqual(float(line.qty_delivered or 0), 1.0, places=2)

    async def test_serial_row_returns_on_the_toggle_alone(self):
        """Flipping a serial row's Return toggle is the whole input — the server resolves
        the quantity from it, so a return works even if the toggle's UI effect never
        round-tripped the 1 into the quantity cell."""
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        self.assertTrue(all(r["is_serial"] for r in payload["lines"]), "serial rows must be flagged")

        indexes = {
            payload["lines"].index(r): 1
            for r in payload["lines"]
            if r["lot_name"] in self.serial_names[:2]
        }
        wizard = await self._submit(order, payload, indexes, use_toggle=True)
        sale_return = await wizard._create_return()

        SaleReturn = get_model("SaleReturn")
        sale_return = await SaleReturn.filter(id=sale_return.id).prefetch_related("lines").first()
        lines = [l for l in sale_return.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(lines), 1)
        self.assertAlmostEqual(lines[0].quantity, 2.0, places=2)
        await lines[0].fetch_related("lots", "lots__lot")
        self.assertEqual({rl.lot.name for rl in lines[0].lots}, set(self.serial_names[:2]))

    async def test_nothing_left_says_it_was_already_returned(self):
        """Once every unit is back, the refusal must say so rather than claim the goods
        were never delivered — `qty_delivered` nets a received return out of itself, so
        the explanation can't be read off the current figure alone."""
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        indexes = {index: 1.0 for index in range(len(payload["lines"]))}
        wizard = await self._submit(order, payload, indexes)
        await wizard.action_create_confirm()
        receipt = await self._receipt_for(order)
        await self._validate_transfer(receipt)

        with self.assertRaises(Exception) as ctx:
            await order.action_return_items()
        self.assertIn("already been returned", str(ctx.exception))

    async def test_returned_serial_cannot_be_returned_twice(self):
        """A serial already returned drops out of the grid — the ledger is per lot."""
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        indexes = {
            payload["lines"].index(r): 1.0
            for r in payload["lines"]
            if r["lot_name"] == self.serial_names[0]
        }
        wizard = await self._submit(order, payload, indexes)
        await wizard.action_create_confirm()
        receipt = await self._receipt_for(order)
        await self._validate_transfer(receipt)

        payload = await self._wizard_payload(order)
        names = {r["lot_name"] for r in payload["lines"]}
        self.assertNotIn(self.serial_names[0], names, "a serial already back in stock is not returnable")
        self.assertEqual(names, set(self.serial_names[1:]))


class TestPlainRowCarriesGridFlags(SerialReturnTestBase):
    """A row that names no lot still has to SAY it is not a serial.

    The grid picks a row's input per row — the Return toggle for a serial, the Return Qty
    cell for everything else — with a Q() over `is_serial`. A flag the payload omits
    resolves to null on the client, which is not equal to False either, so the toggle came
    out live on untracked and kit rows it does nothing for: ticking it looked like it
    registered a return and then returned nothing.
    """

    async def test_untracked_row_says_it_is_not_a_serial(self):
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        StockLevel = get_model("StockLevel")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        Transfer = get_model("Transfer")

        product = await Product.create(name="SR Plain Product", track_inventory=True, tracking="None")
        variant = await ProductVariant.filter(product=product).first()
        await StockLevel.update_quantity(
            product_variant=variant, location=self.stock_location, quantity_change=5
        )
        order = await SaleOrder.create(
            contact=self.contact.id, pricelist=self.pricelist.id,
            company=self.company.id, warehouse=self.warehouse.id,
        )
        await SaleOrderLine.create(
            order=order.id, display_type="Product", description="SR Plain",
            product_variant=variant.id, quantity=2, unit_price=25.0,
        )
        await order.action_confirm()
        await self._validate_transfer(await Transfer.filter(origin=order.name).first())

        payload = await self._wizard_payload(await SaleOrder.filter(id=order.id).first())
        rows = payload["lines"]
        self.assertEqual(len(rows), 1, f"an untracked line is one plain row: {rows}")
        self.assertEqual(rows[0]["is_serial"], False, "the flag must be sent, not omitted")
        self.assertEqual(rows[0]["returning"], False, "the flag must be sent, not omitted")
        # ...and the grid says both columns are moot here, so neither is shown at all.
        self.assertEqual(payload["has_lot_rows"], False)
        self.assertEqual(payload["has_serial_rows"], False)

    async def test_serial_row_says_it_is_one(self):
        order = await self._delivered_order()
        payload = await self._wizard_payload(order)
        rows = payload["lines"]
        self.assertTrue(all(r["is_serial"] is True for r in rows), rows)
        self.assertTrue(all(r["returning"] is False for r in rows), rows)
        self.assertEqual(payload["has_lot_rows"], True)
        self.assertEqual(payload["has_serial_rows"], True)


class TestLotReturnWizard(SerialReturnTestBase):
    """Same flow for lot tracking: rows carry quantities per lot, not one per unit."""

    tracking = "Lot"
    serial_names = ["SRT-LOT-A"]

    async def test_lot_row_carries_full_quantity(self):
        order = await self._delivered_order(quantity=1)
        payload = await self._wizard_payload(order)
        rows = payload["lines"]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["lot_name"], "SRT-LOT-A")
        # A lot comes back by quantity, so the grid names its unit but shows no toggle.
        self.assertEqual(payload["has_lot_rows"], True)
        self.assertEqual(payload["has_serial_rows"], False)

        wizard = await self._submit(order, payload, {0: 1.0})
        await wizard.action_create_confirm()

        TransferPlan = get_model("TransferPlan")
        receipt = await self._receipt_for(order)
        plans = await TransferPlan.filter(transfer=receipt.id).prefetch_related("lot").all()
        self.assertEqual(len(plans), 1, "a lot comes back as one demand line, not one per unit")
        self.assertEqual(plans[0].lot.name, "SRT-LOT-A")
        self.assertAlmostEqual(plans[0].quantity, 1.0, places=2)
