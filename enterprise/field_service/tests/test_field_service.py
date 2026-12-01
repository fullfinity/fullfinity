# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""
Field service order tests.

Covers the dispatch lifecycle (schedule → en route → on site → done), the on-site
timer booking labor hours, spare-part consumption/return through stock, warranty-aware
billing and invoicing, the offline visit-sync idempotency, the signature gate, and the
cheap coordinate seed from a geocoded contact.
"""

import inspect

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, get_user_company, UserError, MissingError


class TestFieldServiceOrder(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.warehouse = await get_model("Warehouse").filter().first()
        cls.stock_loc = None
        if cls.warehouse:
            await cls.warehouse.fetch_related("location_stock")
            cls.stock_loc = cls.warehouse.location_stock
        cls.variant = await get_model("ProductVariant").filter().first()
        cls.customer = await cls._ensure_customer()
        cls.tech = await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        # Both completion gates SHIP ON — a job is not done until the customer signed and the
        # technician photographed the work. Every test below that completes a job is about
        # something else (the timer, stock consumption, billing), so they open with the gates
        # off and the two tests that are ABOUT a gate turn their own back on. Declaring it
        # here rather than relying on an unset value: a setting left unwritten resolves to its
        # declared default, so "nobody configured it" means ON, not off.
        await self._set_completion_gates(signature=False, photos=False)

    async def _set_completion_gates(self, signature, photos):
        CompanyConfig = get_model("CompanyConfig")
        company = await get_user_company(self.tech)
        company_id = company.id if company else None
        await CompanyConfig.set_value("field_service_require_signature", signature, company_id)
        await CompanyConfig.set_value("field_service_require_photos", photos, company_id)

    @classmethod
    async def _ensure_customer(cls):
        Contact = get_model("Contact")
        c = await Contact.filter(is_customer=True).first()
        if not c:
            c = await Contact.create(name="Field Service Test Customer", is_customer=True)
        return c

    async def _seed_stock(self, variant, qty):
        TransferMove = get_model("TransferMove")
        await TransferMove.record(
            product_variant=variant,
            quantity=qty,
            dest_location=self.stock_loc,
            move_type="Receipt",
            origin="field-service-test-seed",
        )

    async def _on_hand(self, variant):
        StockLevel = get_model("StockLevel")
        level = await StockLevel.filter(product_variant=variant, location=self.stock_loc).first()
        return level.quantity if level else 0.0

    async def _reload(self, order):
        return await get_model("FieldServiceOrder").filter(id=order.id).first()

    async def _order(self, **extra):
        vals = dict(contact=self.customer, technician=self.tech)
        vals.update(extra)
        return await get_model("FieldServiceOrder").create(**vals)

    # ------------------------------------------------------------------ basics
    async def test_sequence_reference(self):
        if not self.customer:
            self.skipTest("no customer fixture")
        order = await self._order()
        self.assertTrue(order.name.startswith("FS-"), f"unexpected reference {order.name!r}")

    async def test_schedule_requires_technician(self):
        if not self.customer:
            self.skipTest("no customer fixture")
        order = await get_model("FieldServiceOrder").create(contact=self.customer)
        with self.assertRaises(UserError):
            await order.action_schedule()

    # -------------------------------------------------------------- timer
    async def test_timer_books_labor_hours(self):
        if not (self.customer and self.tech):
            self.skipTest("no customer/user fixture")
        from datetime import datetime, timedelta, timezone

        order = await self._order()
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_start_work()
        # Simulate an hour on site by back-dating the start.
        started = datetime.now(timezone.utc).replace(tzinfo=None) - timedelta(hours=1)
        await order.update(work_started=started)
        await order.action_stop_work()

        order = await self._reload(order)
        self.assertAlmostEqual(order.worked_hours, 1.0, places=1)
        await order.fetch_related("lines")
        labor = [l for l in order.lines if l.from_timer]
        self.assertEqual(len(labor), 1, "one timer labor line expected")
        self.assertAlmostEqual(labor[0].quantity, order.worked_hours, places=2)

    async def test_double_start_timer_blocked(self):
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        order = await self._order()
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_start_work()
        with self.assertRaises(UserError):
            await order.action_start_work()

    # ------------------------------------------------------- stock consumption
    async def test_done_consumes_part(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer and self.tech):
            self.skipTest("missing fixtures")
        Line = get_model("FieldServiceOrderLine")
        await self._seed_stock(self.variant, 5.0)
        before = await self._on_hand(self.variant)

        order = await self._order(warehouse=self.warehouse, source_location=self.stock_loc)
        line = await Line.create(
            order=order, display_type="Part", operation="Add",
            product_variant=self.variant, description="Spare", quantity=2.0,
        )
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_done()

        order = await self._reload(order)
        self.assertEqual(order.state, "Done")
        line = await Line.filter(id=line.id).first()
        self.assertTrue(line.move_done, "part line should be marked moved")
        self.assertIsNotNone(line.transfer_move_id)
        self.assertAlmostEqual(await self._on_hand(self.variant), before - 2.0, places=2)

    async def test_cancel_reverses_consumption(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer and self.tech):
            self.skipTest("missing fixtures")
        Line = get_model("FieldServiceOrderLine")
        await self._seed_stock(self.variant, 5.0)
        before = await self._on_hand(self.variant)

        order = await self._order(warehouse=self.warehouse, source_location=self.stock_loc)
        await Line.create(
            order=order, display_type="Part", operation="Add",
            product_variant=self.variant, description="Spare", quantity=2.0,
        )
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_done()
        self.assertAlmostEqual(await self._on_hand(self.variant), before - 2.0, places=2)

        await order.action_cancel()
        order = await self._reload(order)
        self.assertEqual(order.state, "Cancelled")
        self.assertAlmostEqual(await self._on_hand(self.variant), before, places=2)

    # -------------------------------------------------------------- signature gate
    async def test_signature_required_blocks_done(self):
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        order = await self._order()
        # Signature gate on, photo gate off — so what blocks and then releases the job is the
        # signature alone. Leaving photos on would make the second action_done fail on the
        # OTHER gate and the test would pass or fail for a reason it isn't about.
        await self._set_completion_gates(signature=True, photos=False)

        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        with self.assertRaises(UserError):
            await order.action_done()
        # Sign, then it completes.
        await order.update(signature="data:image/png;base64,AAAA", signed_by="Client")
        await order.action_done()
        order = await self._reload(order)
        self.assertEqual(order.state, "Done")

    async def test_photos_required_blocks_done(self):
        """The photo gate is the other half of proof-of-completion, and it ships ON.

        It went untested while an unwritten setting read as false, so nothing noticed that
        every completion path in this file was running with both gates silently off.
        """
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        order = await self._order()
        await self._set_completion_gates(signature=False, photos=True)

        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        with self.assertRaises(UserError):
            await order.action_done()
        # Attach proof, then it completes.
        await order.update(photos=["data:image/png;base64,AAAA"])
        await order.action_done()
        order = await self._reload(order)
        self.assertEqual(order.state, "Done")

    # -------------------------------------------------------------- offline sync
    async def test_submit_visit_is_idempotent(self):
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        Order = get_model("FieldServiceOrder")
        order = await self._order()
        await order.action_schedule()

        patch = {
            "state": "On Site",
            "geo": {"lat": 40.0, "lng": -73.0},
            "parts": [{"description": "Consumable", "quantity": 1.0}],
        }
        await Order.kiosk_sync(order.id, "visit-abc", patch)
        order = await self._reload(order)
        self.assertEqual(order.state, "On Site")
        await order.fetch_related("lines")
        self.assertEqual(len([l for l in order.lines if l.display_type == "Part"]), 1)

        # Re-syncing the same visit_uuid must not add the part again.
        await Order.kiosk_sync(order.id, "visit-abc", patch)
        order = await self._reload(order)
        await order.fetch_related("lines")
        self.assertEqual(len([l for l in order.lines if l.display_type == "Part"]), 1)

    async def test_kiosk_sync_missing_order_raises(self):
        # Contract the offline client relies on: a HARD-deleted record makes kiosk_sync raise
        # MissingError (→404). The FieldDeck client treats that as a terminal "job removed" —
        # it discards the record's queued patches instead of retrying a sync that can't succeed.
        # (A cancelled order still exists, so its sync lands normally — only a true delete 404s.)
        Order = get_model("FieldServiceOrder")
        with self.assertRaises(MissingError):
            await Order.kiosk_sync(999999, "visit-gone", {"work_performed": "orphaned"})

    async def test_kiosk_removes_part_line(self):
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        Order = get_model("FieldServiceOrder")
        order = await self._order()
        await order.action_schedule()

        # Add two parts, then remove one by id via the `parts__removed` verb.
        await Order.kiosk_sync(order.id, "visit-add", {
            "state": "On Site",
            "parts": [{"quantity": 1.0}, {"quantity": 2.0}],
        })
        order = await self._reload(order)
        await order.fetch_related("lines")
        parts = [l for l in order.lines if l.display_type == "Part"]
        self.assertEqual(len(parts), 2)
        drop = next(l for l in parts if l.quantity == 2.0)

        await Order.kiosk_sync(order.id, "visit-remove", {"parts__removed": [drop.id]})
        order = await self._reload(order)
        await order.fetch_related("lines")
        parts = [l for l in order.lines if l.display_type == "Part"]
        self.assertEqual(len(parts), 1)
        self.assertNotIn(drop.id, [l.id for l in parts])

    async def test_kiosk_cannot_remove_consumed_part(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer and self.tech):
            self.skipTest("missing fixtures")
        Order = get_model("FieldServiceOrder")
        Line = get_model("FieldServiceOrderLine")
        await self._seed_stock(self.variant, 5.0)
        order = await self._order(warehouse=self.warehouse, source_location=self.stock_loc)
        line = await Line.create(
            order=order, display_type="Part", operation="Add",
            product_variant=self.variant, description="Spare", quantity=1.0,
        )
        # Drive completion so the part's stock move posts (move_done=True).
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_done()
        line = await Line.filter(id=line.id).first()
        self.assertTrue(line.move_done)

        # Removing a consumed part must be refused loudly (not a silent delete).
        with self.assertRaises(UserError):
            await Order.kiosk_sync(order.id, "visit-rm-consumed", {"parts__removed": [line.id]})

    # -------------------------------------------------------------- geocoding seed
    async def test_create_seeds_coords_from_contact(self):
        if not self.tech:
            self.skipTest("no user fixture")
        Contact = get_model("Contact")
        site = await Contact.create(
            name="Geocoded Site", is_customer=True, latitude=51.5, longitude=-0.12
        )
        order = await self._order(contact=site, service_address=site)
        order = await self._reload(order)
        self.assertAlmostEqual(order.service_latitude, 51.5, places=3)
        self.assertAlmostEqual(order.service_longitude, -0.12, places=3)

    # -------------------------------------------------------------- map chrome
    async def test_map_chrome_resolves_without_a_selection(self):
        """The Map view fetches its chrome for the whole view, before any pin is picked, so
        the endpoint dispatches `map_chrome` with an empty id list. Declared with `self` it
        answered that with "Select at least one record to run this action." and the map never
        loaded — so it must stay model-level (`cls`) and callable off the class."""
        Order = get_model("FieldServiceOrder")
        # What the execute endpoint itself asks before deciding whether it needs records.
        self.assertTrue(
            inspect.ismethod(Order.map_chrome) and Order.map_chrome.__self__ is Order,
            "map_chrome must be model-level (declared with `cls`), not per-record",
        )
        chrome = await Order.map_chrome()
        self.assertEqual(
            set(chrome),
            {"tile_url", "leaflet_js", "leaflet_css", "cluster_js", "cluster_css"},
        )

    # -------------------------------------------------------------- totals + invoice
    async def test_totals_and_invoice_status(self):
        if not (self.customer and self.tech):
            self.skipTest("no fixture")
        Line = get_model("FieldServiceOrderLine")
        order = await self._order()
        await Line.create(
            order=order, display_type="Labor", description="Labor",
            quantity=2.0, unit_price=30.0, billable=True,
        )
        order = await self._reload(order)
        self.assertAlmostEqual(order.untaxed_amount, 60.0, places=2)
        self.assertEqual(order.invoice_status, "Nothing to Invoice")

    async def test_invoice_bills_only_billable_lines(self):
        if not (self.warehouse and self.stock_loc and self.variant and self.customer and self.tech):
            self.skipTest("missing fixtures")
        Journal = get_model("Journal")
        if not await Journal.filter(type="Sale").first():
            self.skipTest("no sales journal in this DB")
        Order = get_model("FieldServiceOrder")
        Line = get_model("FieldServiceOrderLine")
        await self._seed_stock(self.variant, 5.0)

        order = await self._order(warehouse=self.warehouse, source_location=self.stock_loc)
        await Line.create(
            order=order, display_type="Part", operation="Add",
            product_variant=self.variant, description="Billable part",
            quantity=1.0, unit_price=100.0, billable=True,
        )
        await Line.create(
            order=order, display_type="Labor", description="Warranty labor",
            quantity=1.0, unit_price=40.0, billable=False,
        )
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_done()

        try:
            await order.action_create_invoice()
        except UserError as e:
            self.skipTest(f"invoicing prerequisites missing: {e}")

        order = await self._reload(order)
        self.assertEqual(order.invoices_count, 1)
        invoice_ids = await order._invoice_ids()
        FinancialDocument = get_model("FinancialDocument")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        inv_lines = await FinancialDocumentLine.filter(
            financial_document__id__in=list(invoice_ids)
        ).all()
        product_lines = [l for l in inv_lines if l.display_type in (None, "Product")]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].unit_price, 100.0, places=2)

        invoice = await FinancialDocument.filter(id=list(invoice_ids)[0]).first()
        try:
            await invoice.post()
        except Exception as e:
            self.skipTest(f"cannot post invoice in this DB: {e}")
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "Fully Invoiced")

    # --------------------------------------------------------------- warranty
    async def test_visit_for_a_covered_serial_is_under_warranty(self):
        """A visit for a serial this customer received within its warranty is marked Under
        Warranty by itself — the same answer the lot gives a repair (`Lot.covers`)."""
        if not (self.warehouse and self.stock_loc and self.customer):
            self.skipTest("missing warehouse/customer fixtures")
        product = await get_model("Product").create(
            name="Warranty Boiler", track_inventory=True, tracking="Serial", warranty_months=12
        )
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        serial = await get_model("Lot").create(name="BOILER-0001", product=product.id, lot_type="Serial")
        await get_model("StockLevel").update_quantity(
            product_variant=variant, location=self.stock_loc, quantity_change=1, lot=serial
        )
        delivery_type = await get_model("TransferType").filter(
            warehouse=self.warehouse.id, move_type="Delivery"
        ).first()
        customers = await get_model("Location").filter(location_type="Customer").first()
        transfer = await get_model("Transfer").create(
            transfer_type=delivery_type, warehouse=self.warehouse, source_location=self.stock_loc,
            dest_location=customers, contact=self.customer,
        )
        await get_model("TransferMove").record(
            product_variant=variant, quantity=1, lot=serial, source_location=self.stock_loc,
            dest_location=customers, move_type="Delivery", transfer=transfer, origin="FS-TEST",
        )

        visit = await get_model("FieldServiceOrder").create(
            contact=self.customer, product_variant=variant, lot=serial,
        )
        self.assertTrue(visit.under_warranty)

