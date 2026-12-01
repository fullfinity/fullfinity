# SPDX-License-Identifier: Apache-2.0
"""Returning tracked goods to a vendor keeps the lot/serial identity end to end.

The mirror of the customer-return case. A vendor return has no wizard — the draft return
IS the editable document — so the identity has to be in the draft's own lines: one line
per received lot/serial, each shipping back the exact unit it names.

Run with:
    ./fullfinity-server -c config.yaml test --module purchase_inventory -k test_vendor
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class VendorReturnLotTestBase(TestCase):
    """A confirmed purchase order for 3 serial-tracked units, received as 3 serials."""

    tracking = "Serial"
    serial_names = ["VRT-0001", "VRT-0002", "VRT-0003"]

    async def setUp(self):
        Location = get_model("Location")
        Warehouse = get_model("Warehouse")
        TransferType = get_model("TransferType")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        Lot = get_model("Lot")
        Company = get_model("Company")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        self.company = await Company.create(name="Vendor Return Co")
        self.stock_location = await Location.create(name="VR Stock", location_type="Storage")
        self.vendor_location = await Location.create(name="VR Vendor", location_type="Supplier")
        self.warehouse = await Warehouse.create(name="VR WH", code="VRW", company=self.company)
        self.receipt_type = await TransferType.create(
            name="VR Receipts", code="VRT-IN", direction="Inbound", move_type="Receipt",
            warehouse=self.warehouse, default_source_location=self.vendor_location,
            default_dest_location=self.stock_location,
        )
        self.return_type = await TransferType.create(
            name="VR Vendor Returns", code="VRT-OUT", direction="Outbound", move_type="Delivery",
            warehouse=self.warehouse, default_source_location=self.stock_location,
            default_dest_location=self.vendor_location, reservation_policy="Partial",
        )

        self.product = await Product.create(
            name="VR Tracked Product", track_inventory=True, tracking=self.tracking
        )
        self.variant = await ProductVariant.filter(product=self.product).first()
        self.lots = [
            await Lot.create(name=name, product=self.product, lot_type=self.tracking, company=self.company)
            for name in self.serial_names
        ]

        self.currency = await Currency.filter().first()
        self.vendor = await Contact.create(name="VR Vendor Co", is_vendor=True)

    async def _received_order(self, unit_price=50.0):
        """Confirm a PO for the 3 serials and receive them, naming each serial."""
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        order = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, currency=self.currency.id,
            operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=order.id, display_type="Product", description="VR Widget",
            product_variant=self.variant.id, quantity=len(self.lots), unit_price=unit_price,
        )
        await order.action_confirm()

        receipt = await Transfer.filter(origin=order.name).first()
        self.assertIsNotNone(receipt, "confirming the order must raise a receipt")
        lines = await TransferLine.filter(transfer=receipt.id).order_by("id ASC").all()
        self.assertEqual(len(lines), len(self.lots), "a serial receipt is one line per unit")
        for line, lot in zip(lines, self.lots):
            await line.update(lot=lot.id, done_qty=1)
        await receipt.action_validate()
        return await PurchaseOrder.filter(id=order.id).first()

    async def _ship(self, transfer):
        TransferLine = get_model("TransferLine")
        for line in await TransferLine.filter(transfer=transfer.id).all():
            await line.update(done_qty=line.planned_qty)
        await transfer.action_validate()

    async def _wizard_payload(self, order):
        """The wizard defaults exactly as the client receives them (serialized)."""
        from fullfinity.engine.utils import serialize

        Wizard = get_model("PurchaseReturnWizard")
        return await serialize(await Wizard.new({}, True, ctx={"active_id": order.id}))

    async def _submit(self, order, payload, marked_lots):
        """Post the grid back with the named lots marked for return, as the browser does
        when the user ticks a serial row's Return toggle."""
        Wizard = get_model("PurchaseReturnWizard")
        rows = []
        for row in payload.get("lines") or []:
            row = dict(row)
            if row.get("lot_name") in marked_lots:
                row["returning"] = True
            row["command"] = "E"
            rows.append(row)
        wizard = await Wizard.new({**payload, "lines": rows}, ctx={"active_id": order.id})
        return wizard


class TestVendorReturnWizard(VendorReturnLotTestBase):
    """The Return Items wizard is the door: it creates nothing until the user commits,
    lists the received serials, and returns the ones ticked."""

    async def test_door_opens_the_wizard_without_creating_anything(self):
        PurchaseReturn = get_model("PurchaseReturn")
        order = await self._received_order()

        action = await order.action_return_items()
        self.assertEqual(action.get("type"), "wizard")
        self.assertEqual(action.get("model"), "PurchaseReturnWizard")
        self.assertIsNone(
            await PurchaseReturn.filter(purchase_order=order.id).first(),
            "opening the wizard must not mint a numbered return",
        )

    async def test_grid_lists_one_row_per_received_serial(self):
        order = await self._received_order()
        rows = (await self._wizard_payload(order))["lines"]

        self.assertEqual(len(rows), 3, f"expected one row per received serial: {rows}")
        self.assertEqual({r["lot_name"] for r in rows}, set(self.serial_names))
        self.assertEqual({r["returnable"] for r in rows}, {1.0})
        self.assertTrue(all(r["is_serial"] for r in rows), "serial rows must be flagged for the toggle")
        # The row's lot must survive serialization: it is the only copy (the row is
        # in-memory and is posted straight back to run the action).
        self.assertTrue(all(isinstance(r.get("lot"), dict) and r["lot"].get("id") for r in rows), rows)

    async def test_ticked_serials_become_the_return_lines(self):
        """Only the ticked rows go back, and each return line names its own serial."""
        PurchaseReturn = get_model("PurchaseReturn")
        order = await self._received_order()
        payload = await self._wizard_payload(order)

        wizard = await self._submit(order, payload, set(self.serial_names[:2]))
        purchase_return = await wizard._create_return()

        purchase_return = await PurchaseReturn.filter(id=purchase_return.id).prefetch_related(
            "lines", "lines__lot"
        ).first()
        lines = [l for l in purchase_return.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(lines), 2, "one line per ticked serial")
        self.assertEqual({l.lot.name for l in lines if l.lot}, set(self.serial_names[:2]))
        self.assertEqual({l.quantity for l in lines}, {1.0})

    async def test_confirming_from_the_wizard_ships_those_serials(self):
        TransferPlan = get_model("TransferPlan")
        PurchaseReturn = get_model("PurchaseReturn")
        order = await self._received_order()
        payload = await self._wizard_payload(order)

        wizard = await self._submit(order, payload, {self.serial_names[0]})
        await wizard.action_create_confirm()

        purchase_return = await PurchaseReturn.filter(purchase_order=order.id).prefetch_related(
            "shipment"
        ).first()
        self.assertIsNotNone(purchase_return.shipment)
        plans = await TransferPlan.filter(transfer=purchase_return.shipment.id).prefetch_related("lot").all()
        self.assertEqual([p.lot.name for p in plans if p.lot], [self.serial_names[0]])

    async def test_wizard_refuses_an_empty_grid(self):
        order = await self._received_order()
        payload = await self._wizard_payload(order)
        wizard = await self._submit(order, payload, set())  # nothing ticked
        with self.assertRaises(Exception) as ctx:
            await wizard._create_return()
        self.assertIn("at least one line", str(ctx.exception))


class TestPlainRowCarriesGridFlags(VendorReturnLotTestBase):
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
        PurchaseOrder = get_model("PurchaseOrder")
        PurchaseOrderLine = get_model("PurchaseOrderLine")
        Transfer = get_model("Transfer")
        TransferLine = get_model("TransferLine")

        product = await Product.create(name="VR Plain Product", track_inventory=True, tracking="None")
        variant = await ProductVariant.filter(product=product).first()
        order = await PurchaseOrder.create(
            vendor=self.vendor.id, company=self.company.id, currency=self.currency.id,
            operation_type=self.receipt_type.id,
        )
        await PurchaseOrderLine.create(
            order=order.id, display_type="Product", description="VR Plain",
            product_variant=variant.id, quantity=2, unit_price=10.0,
        )
        await order.action_confirm()
        receipt = await Transfer.filter(origin=order.name).first()
        for line in await TransferLine.filter(transfer=receipt.id).all():
            await line.update(done_qty=line.planned_qty)
        await receipt.action_validate()

        payload = await self._wizard_payload(await PurchaseOrder.filter(id=order.id).first())
        rows = payload["lines"]
        self.assertEqual(len(rows), 1, f"an untracked line is one plain row: {rows}")
        self.assertEqual(rows[0]["is_serial"], False, "the flag must be sent, not omitted")
        self.assertEqual(rows[0]["returning"], False, "the flag must be sent, not omitted")
        # ...and the grid says both columns are moot here, so neither is shown at all.
        self.assertEqual(payload["has_lot_rows"], False)
        self.assertEqual(payload["has_serial_rows"], False)

    async def test_serial_row_says_it_is_one(self):
        order = await self._received_order()
        payload = await self._wizard_payload(order)
        rows = payload["lines"]
        self.assertTrue(all(r["is_serial"] is True for r in rows), rows)
        self.assertTrue(all(r["returning"] is False for r in rows), rows)
        self.assertEqual(payload["has_lot_rows"], True)
        self.assertEqual(payload["has_serial_rows"], True)


class TestVendorReturnLots(VendorReturnLotTestBase):
    async def test_draft_return_has_one_line_per_received_serial(self):
        """The draft names the serials instead of one anonymous quantity."""
        order = await self._received_order()
        purchase_return = await order._create_return_draft()

        PurchaseReturn = get_model("PurchaseReturn")
        purchase_return = await PurchaseReturn.filter(id=purchase_return.id).prefetch_related(
            "lines", "lines__lot"
        ).first()
        lines = [l for l in purchase_return.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(lines), 3, "expected one line per received serial")
        self.assertEqual({l.lot.name for l in lines if l.lot}, set(self.serial_names))
        self.assertEqual({l.quantity for l in lines}, {1.0})

    async def test_shipment_reserves_the_named_serials(self):
        """Confirming ships those exact serials back — the outbound is raised per lot."""
        Transfer = get_model("Transfer")
        TransferPlan = get_model("TransferPlan")
        TransferLine = get_model("TransferLine")
        PurchaseReturn = get_model("PurchaseReturn")

        order = await self._received_order()
        purchase_return = await order._create_return_draft()
        purchase_return = await PurchaseReturn.filter(id=purchase_return.id).prefetch_related(
            "lines", "lines__lot"
        ).first()
        # Keep one serial: zero its line so only two go back.
        keeper = [l for l in purchase_return.lines if l.lot and l.lot.name == self.serial_names[2]][0]
        await keeper.update(quantity=0)
        await purchase_return.action_confirm()

        purchase_return = await PurchaseReturn.filter(id=purchase_return.id).prefetch_related("shipment").first()
        self.assertIsNotNone(purchase_return.shipment, "the return must link its shipment")
        shipment = purchase_return.shipment

        plans = await TransferPlan.filter(transfer=shipment.id).prefetch_related("lot").all()
        self.assertEqual(len(plans), 2, "one demand line per returned serial")
        self.assertEqual({p.lot.name for p in plans if p.lot}, set(self.serial_names[:2]))

        lines = await TransferLine.filter(transfer=shipment.id).prefetch_related("lot").all()
        self.assertEqual(
            {l.lot.name for l in lines if l.lot},
            set(self.serial_names[:2]),
            "the outbound must reserve the serials the return names, not any two units",
        )

        # Shipping them nets received down to the one unit we kept.
        await self._ship(shipment)
        line = await get_model("PurchaseOrderLine").filter(order=order.id, display_type="Product").first()
        self.assertAlmostEqual(float(line.qty_received or 0), 1.0, places=2)
        self.assertIsInstance(shipment.id, int)

    async def test_shipped_serial_is_not_returnable_again(self):
        """A serial already sent back drops out — and the remaining units stay returnable
        (the shipped return nets `qty_received` itself, so it must not ALSO be subtracted
        as a pending return)."""
        PurchaseReturn = get_model("PurchaseReturn")

        order = await self._received_order()
        first = await order._create_return_draft()
        first = await PurchaseReturn.filter(id=first.id).prefetch_related("lines", "lines__lot").first()
        for line in first.lines:
            if not (line.lot and line.lot.name == self.serial_names[0]):
                await line.update(quantity=0)
        await first.action_confirm()
        first = await PurchaseReturn.filter(id=first.id).prefetch_related("shipment").first()
        await self._ship(first.shipment)

        second = await order._create_return_draft()
        second = await PurchaseReturn.filter(id=second.id).prefetch_related("lines", "lines__lot").first()
        names = {l.lot.name for l in second.lines if l.lot and (l.quantity or 0) > 0}
        self.assertNotIn(self.serial_names[0], names, "a serial already sent back is not returnable")
        self.assertEqual(
            names,
            set(self.serial_names[1:]),
            "the units still in the warehouse must stay returnable (no double-counting)",
        )


    async def test_nothing_left_says_it_was_already_returned(self):
        """Once everything has gone back, the refusal must say so — not claim the goods
        were never received. `qty_received` nets a shipped return out of itself, so the
        explanation can't be read off the current figure alone."""
        PurchaseReturn = get_model("PurchaseReturn")

        order = await self._received_order()
        first = await order._create_return_draft()
        first = await PurchaseReturn.filter(id=first.id).prefetch_related("lines").first()
        await first.action_confirm()
        first = await PurchaseReturn.filter(id=first.id).prefetch_related("shipment").first()
        await self._ship(first.shipment)

        with self.assertRaises(Exception) as ctx:
            await order._create_return_draft()
        self.assertIn("already been returned", str(ctx.exception))


class TestVendorLotReturn(VendorReturnLotTestBase):
    """Lot tracking: one line per lot carrying its quantity, not one per unit."""

    tracking = "Lot"
    serial_names = ["VRT-LOT-A"]

    async def test_lot_line_carries_full_quantity(self):
        order = await self._received_order()
        purchase_return = await order._create_return_draft()

        PurchaseReturn = get_model("PurchaseReturn")
        purchase_return = await PurchaseReturn.filter(id=purchase_return.id).prefetch_related(
            "lines", "lines__lot"
        ).first()
        lines = [l for l in purchase_return.lines if (l.quantity or 0) > 0]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].lot.name, "VRT-LOT-A")
        self.assertAlmostEqual(lines[0].quantity, 1.0, places=2)
