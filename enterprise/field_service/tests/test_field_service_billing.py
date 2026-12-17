# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""What a field service job bills — each test pins a bug that raised nothing:

- A part or labor line added on the FORM to a job **under warranty** was billed: only the
  timer's labor line and parts captured on site looked at the flag.
- The invoice **dropped the line discount**, billing the full price.
- A second **Create Invoice** while the first invoice was a draft **billed everything again**.
- A job whose only invoice had been **cancelled** could still not be cancelled itself.
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import company_today, get_model, get_user_company, UserError


class TestFieldServiceBilling(TestCase):
    @classmethod
    async def setUpClass(cls):
        await super().setUpClass()
        cls.customer = await get_model("Contact").filter(is_customer=True, parent__isnull=True).first()
        if not cls.customer:
            cls.customer = (await get_model("Contact").create(name="FS Billing Customer", is_customer=True))[0]
        cls.tech = await cls.ensure_admin_user()

    async def setUp(self):
        await super().setUp()
        company = await get_user_company(self.tech)
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("field_service_require_signature", False, company.id)
        await CompanyConfig.set_value("field_service_require_photos", False, company.id)

    async def _order(self, **vals):
        return (await get_model("FieldServiceOrder").create(
            contact=self.customer, technician=self.tech, **vals))[0]

    async def _line(self, order, **vals):
        base = dict(order=order.id, display_type="Labor", description="Labor",
                    quantity=1.0, unit_price=100.0)
        base.update(vals)
        return (await get_model("FieldServiceOrderLine").create(**base))[0]

    async def _reload_line(self, line):
        return await get_model("FieldServiceOrderLine").filter(id=line.id).first()

    async def _done(self, order):
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()
        await order.action_done()
        return await get_model("FieldServiceOrder").filter(id=order.id).first()

    async def test_lines_on_a_warranty_job_are_not_billed(self):
        order = await self._order(under_warranty=True)
        line = await self._line(order)
        self.assertFalse((await self._reload_line(line)).billable)
        await order.update(under_warranty=False)
        self.assertTrue((await self._reload_line(line)).billable)

    async def test_a_line_marked_billable_on_a_warranty_job_stays_billable(self):
        order = await self._order(under_warranty=True)
        line = await self._line(order, billable=True)
        self.assertTrue((await self._reload_line(line)).billable)

    async def test_invoice_carries_the_line_discount(self):
        order = await self._order()
        await self._line(order, discount=25.0)
        order = await self._done(order)
        await order.action_create_invoice()
        ids = await order._invoice_ids()
        lines = await get_model("FinancialDocumentLine").filter(financial_document__id__in=list(ids)).all()
        product_lines = [l for l in lines if l.display_type in (None, "Product")]
        self.assertEqual(len(product_lines), 1)
        self.assertAlmostEqual(product_lines[0].discount, 25.0, places=2)
        self.assertAlmostEqual(product_lines[0].subtotal, 75.0, places=2)

    async def test_the_invoice_is_dated_the_companys_day(self):
        """The invoice carries the job's company's date, not the server's — `move_clock`
        moves only the company's clock, so a server-date read shows as a mismatch."""
        order = await self._order()
        await self._line(order)
        order = await self._done(order)
        with self.move_clock(days=40):
            expected = await company_today(order.company_id)
            await order.action_create_invoice()
        ids = await order._invoice_ids()
        invoice = await get_model("FinancialDocument").filter(id=list(ids)[0]).first()
        self.assertEqual(invoice.date, expected)

    async def test_second_create_invoice_does_not_bill_a_draft_again(self):
        order = await self._order()
        await self._line(order)
        order = await self._done(order)
        await order.action_create_invoice()
        with self.assertRaises(UserError):
            await order.action_create_invoice()
        order = await get_model("FieldServiceOrder").filter(id=order.id).first()
        self.assertEqual(order.invoices_count, 1)

    async def test_cancelled_invoice_no_longer_holds_the_job(self):
        order = await self._order()
        await self._line(order)
        order = await self._done(order)
        await order.action_create_invoice()
        with self.assertRaises(UserError):
            await order.action_cancel()
        ids = await order._invoice_ids()
        invoice = await get_model("FinancialDocument").filter(id=list(ids)[0]).first()
        await invoice.cancel()
        await order.action_cancel()
        order = await get_model("FieldServiceOrder").filter(id=order.id).first()
        self.assertEqual(order.state, "Cancelled")


class TestFieldServiceDemoTimes(TestCase):
    """The demo's on-site job is mid-visit NOW. Its times were written as '@now-80m' (old grammar) meaning
    minutes, but the seed token's 'm' is months — so the On-Site timer showed 58,000 hours."""

    async def test_demo_visit_times_are_recent(self):
        from datetime import timedelta
        from fullfinity.engine.base import utc_now

        order = await get_model("FieldServiceOrder").filter(identifier="demo_fs_order_northwind_onsite").first()
        if not order:
            self.skipTest("demo data not loaded")
        for value in (order.en_route_at, order.on_site_at, order.work_started):
            self.assertIsNotNone(value)
            self.assertLess(abs(utc_now() - value), timedelta(days=1))
        enroute = await get_model("FieldServiceOrder").filter(identifier="demo_fs_order_novatech_enroute").first()
        self.assertLess(abs(utc_now() - enroute.en_route_at), timedelta(days=1))


class TestOnSiteQueue(TestCase):
    """A field technician's On-Site list is THEIR jobs. Nothing narrowed it, so every
    technician saw the whole company's open work — other people's customers and sites."""

    async def test_technician_sees_only_their_jobs(self):
        tech = await self.role_user("field_service_onsite_group")
        other = await self.ensure_admin_user()
        customer = await get_model("Contact").filter(is_customer=True, parent__isnull=True).first()
        Order = get_model("FieldServiceOrder")
        mine = (await Order.create(contact=customer.id, technician=tech.id))[0]
        theirs = (await Order.create(contact=customer.id, technician=other.id))[0]
        for order in (mine, theirs):
            await order.action_schedule()

        async with self.act_as_role("field_service_onsite_group"):
            ids = {job["id"] for job in (await Order.kiosk_bootstrap())["jobs"]}
        self.assertIn(mine.id, ids)
        self.assertNotIn(theirs.id, ids)

        async with self.act_as_role("field_service_user_group"):
            ids = {job["id"] for job in (await Order.kiosk_bootstrap())["jobs"]}
        self.assertIn(theirs.id, ids)

    async def test_technician_completes_a_job_that_used_a_part(self):
        tech = await self.role_user("field_service_onsite_group")
        company = await get_user_company(tech)
        CompanyConfig = get_model("CompanyConfig")
        await CompanyConfig.set_value("field_service_require_signature", False, company.id)
        await CompanyConfig.set_value("field_service_require_photos", False, company.id)
        customer = await get_model("Contact").filter(is_customer=True, parent__isnull=True).first()
        product = (await get_model("Product").create(name="On-Site Fuse", track_inventory=True))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        Order = get_model("FieldServiceOrder")
        order = (await Order.create(contact=customer.id, technician=tech.id))[0]
        await get_model("FieldServiceOrderLine").create(
            order=order.id, display_type="Part", product_variant=variant.id, description="Fuse")
        await order.action_schedule()
        await order.action_en_route()
        await order.action_arrive()

        async with self.act_as_role("field_service_onsite_group"):
            await Order.kiosk_sync(order.id, "visit-tech-complete", {"state": "Done"})
        order = await Order.filter(id=order.id).first()
        self.assertEqual(order.state, "Done")

    async def test_on_site_times_say_they_are_utc(self):
        """Stored times are UTC; sent without a marker, a browser outside UTC read them as
        its own local time — cards at the wrong hour, a fresh timer hours long."""
        from fullfinity.engine.base import utc_now

        customer = await get_model("Contact").filter(is_customer=True, parent__isnull=True).first()
        order = (await get_model("FieldServiceOrder").create(
            contact=customer.id, technician=(await self.ensure_admin_user()).id))[0]
        await order.update(work_started=utc_now().replace(tzinfo=None))
        order = await get_model("FieldServiceOrder").filter(id=order.id).first()
        payload = await order._kiosk_payload()
        for key in ("scheduled_date", "work_started"):
            self.assertTrue(payload[key].endswith("+00:00"), payload[key])
