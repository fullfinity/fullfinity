# Copyright (C) 2026 Fullfinity Inc. All rights reserved.
# SPDX-License-Identifier: LicenseRef-Fullfinity-Enterprise
"""Rental income is recognized over the rental term, not when it is invoiced.

A rental invoiced before its term has run keeps as income only the share of the term up to
the end of the invoice's month; the rest moves to deferred revenue (a liability) and is
released straight-line, day by day, as the term runs. A damage charge is earned when
incurred and is never spread. Cancelling the invoice cancels its deferral.

Run with:
    ./fullfinity-server -c config.yaml test --module rental_deferred
"""

from datetime import date, datetime

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase


class RentalDeferredBase(TestCase):
    async def setUp(self):
        self.RentalOrder = get_model("RentalOrder")
        self.RentalOrderLine = get_model("RentalOrderLine")
        self.DeferredEntry = get_model("DeferredEntry")
        self.FinancialDocument = get_model("FinancialDocument")
        Product = get_model("Product")
        RentalPricing = get_model("RentalPricing")
        Contact = get_model("Contact")
        Currency = get_model("Currency")

        # Past windows are the point of these tests (the schedule must be due), so a late
        # return must not get in the way of confirming them.
        await set_param("rental_allow_overbooking", "true")
        params_cache.invalidate(self.env.db_name)

        self.currency = await Currency.filter(name="USD").first() or await Currency.filter().first()
        self.contact = (await Contact.create(name="Deferred Rental Customer"))[0]
        product = (await Product.create(name="Deferred Excavator", is_rentable=True, sale_price=10.0))[0]
        await RentalPricing.create(product=product.id, period="Day", price=10.0)
        self.variant = await get_model("ProductVariant").filter(product=product.id).first()
        await self.variant.update(rental_quantity=5.0)

    async def _order(self, start, end, price, damage=0.0):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, rental_start=start, rental_end=end,
        ))[0]
        line = (await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=self.variant.id,
            quantity=1.0, description="Excavator hire",
        ))[0]
        # The window price is fixed here so the arithmetic below is the test's, not the
        # pricing engine's. No taxes: the deferral spreads the net, and a tax would only
        # obscure the figures.
        await line.update(unit_price=price, taxes=[["clear"]])
        await order.action_confirm()
        if damage:
            await line.update(damage_charge=damage)
        return await self.RentalOrder.filter(id=order.id).first()

    async def _invoice(self, order, invoice_date):
        Wizard = get_model("RentalInvoiceWizard")
        wizard = await Wizard.new(
            {"order": order.id, "invoice_date": invoice_date, "include_damage": True,
             "include_late_fees": False},
            ctx={"active_id": order.id},
        )
        action = await wizard.action_create_invoice()
        invoice = await self.FinancialDocument.filter(id=action.get("record_id")).first()
        await invoice.post()
        return await self.FinancialDocument.filter(id=invoice.id).first()

    async def _deferrals(self, invoice):
        return await self.DeferredEntry.filter(source_document=invoice.id).prefetch_related(
            "lines", "reclass_entry"
        ).all()

    async def _charge_line(self, invoice):
        lines = await get_model("FinancialDocumentLine").filter(
            financial_document=invoice.id, display_type="Product"
        ).all()
        return next(l for l in lines if l.product_id)


class RentalDeferredTest(RentalDeferredBase):
    async def test_the_unearned_share_is_deferred_and_released_over_the_term(self):
        # Term 20 Jan – 9 Mar 2025 (back at midnight on the 10th): 12 + 28 + 9 = 49 days.
        # Invoiced 5 Jan: January's 12 days stay income of January; the 37 after it defer.
        order = await self._order(datetime(2025, 1, 20), datetime(2025, 3, 10), price=490.0, damage=60.0)
        invoice = await self._invoice(order, date(2025, 1, 5))

        deferrals = await self._deferrals(invoice)
        self.assertEqual(len(deferrals), 1, "one deferral: the rental charge, not the damage")
        entry = deferrals[0]
        charge = await self._charge_line(invoice)
        self.assertEqual(charge.subtotal, 490.0)
        self.assertEqual(entry.state, "Running")
        self.assertEqual(entry.rental_order_id, order.id)
        self.assertEqual(entry.method_period, "By Day")
        self.assertEqual((entry.start_date, entry.end_date), (date(2025, 2, 1), date(2025, 3, 9)))
        self.assertAlmostEqual(entry.total_amount, 370.0, places=2)  # 490 × 37 / 49

        lines = sorted(entry.lines, key=lambda l: l.sequence)
        self.assertEqual(
            [(l.recognition_date, round(l.amount, 2)) for l in lines],
            [(date(2025, 2, 28), 280.0), (date(2025, 3, 9), 90.0)],
            "each month's share by its days, recognized at the month end / term end",
        )

        # On the invoice date the unearned share sits in deferred revenue, a liability.
        reclass = await get_model("JournalEntry").filter(id=entry.reclass_entry_id).prefetch_related(
            "lines"
        ).first()
        self.assertEqual(reclass.state, "Posted")
        self.assertEqual(reclass.date, date(2025, 1, 5))
        deferred_account, income_account = await entry._accounts()
        by_account = {l.account_id: l for l in reclass.lines}
        self.assertAlmostEqual(by_account[income_account.id].debit, 370.0, places=2)
        self.assertAlmostEqual(by_account[deferred_account.id].credit, 370.0, places=2)
        self.assertEqual(deferred_account.type, "Current Liability")

        # As the term runs, it is released into income.
        await entry.action_recognize()
        entry = await self.DeferredEntry.filter(id=entry.id).first()
        self.assertEqual(entry.state, "Closed")
        self.assertAlmostEqual(entry.recognized_amount, 370.0, places=2)
        self.assertAlmostEqual(entry.deferred_balance, 0.0, places=2)

    async def test_a_term_inside_the_invoice_month_defers_nothing(self):
        order = await self._order(datetime(2025, 1, 5), datetime(2025, 1, 8), price=30.0)
        invoice = await self._invoice(order, date(2025, 1, 20))
        self.assertEqual(await self._deferrals(invoice), [])

    async def test_an_invoice_after_the_term_defers_nothing(self):
        order = await self._order(datetime(2025, 1, 20), datetime(2025, 3, 10), price=490.0)
        invoice = await self._invoice(order, date(2025, 3, 15))
        self.assertEqual(await self._deferrals(invoice), [])

    async def test_cancelling_the_invoice_cancels_its_deferral(self):
        order = await self._order(datetime(2025, 1, 20), datetime(2025, 3, 10), price=490.0)
        invoice = await self._invoice(order, date(2025, 1, 5))
        entry = (await self._deferrals(invoice))[0]
        await entry.action_recognize()

        await invoice.cancel()

        JournalEntry = get_model("JournalEntry")
        entry = (await self._deferrals(invoice))[0]
        self.assertEqual(entry.state, "Cancelled")
        self.assertEqual((await JournalEntry.filter(id=entry.reclass_entry_id).first()).state, "Cancelled")
        for line in entry.lines:
            self.assertEqual(
                (await JournalEntry.filter(id=line.journal_entry_id).first()).state, "Cancelled",
                "every recognition the cancelled invoice stood behind is cancelled",
            )
        self.assertEqual(entry.recognized_amount, 0.0)
        self.assertEqual(entry.deferred_balance, 0.0)


class RentalDeferredByPeriodTest(RentalDeferredBase):
    """A rental billed by the period earns each invoice line over the period it bills — not
    over a term (an open-ended rental has none)."""

    async def _periodic(self, start, timing):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, rental_start=start, rental_end=None,
            is_open_ended=True, billing_cycle="Monthly", billing_timing=timing,
        ))[0]
        line = (await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=self.variant.id,
            quantity=1.0, description="Excavator hire",
        ))[0]
        await line.update(unit_price=310.0, taxes=[["clear"]])
        await (await self.RentalOrder.filter(id=order.id).first()).action_confirm()
        order = await self.RentalOrder.filter(id=order.id).first()
        await order._complete_pickup({line.id: 1.0}, at=start)
        return await self.RentalOrder.filter(id=order.id).first()

    async def _bill(self, order, invoice_date, as_of):
        invoice, _credit = await order._bill_periods(invoice_date=invoice_date, post=True, as_of=as_of)
        return invoice

    async def test_a_month_billed_in_advance_defers_the_part_after_the_invoice_month(self):
        # Billed 25 Jan for 20 Jan – 19 Feb: the 19 February days (of 31) are not earned yet.
        order = await self._periodic(datetime(2025, 1, 20), "In Advance")
        invoice = await self._bill(order, date(2025, 1, 25), datetime(2025, 1, 25))
        deferrals = await self._deferrals(invoice)
        self.assertEqual(len(deferrals), 1)
        entry = deferrals[0]
        self.assertEqual((entry.start_date, entry.end_date), (date(2025, 2, 1), date(2025, 2, 19)))
        self.assertAlmostEqual(entry.total_amount, 190.0, places=2)  # 310 × 19 / 31

    async def test_months_billed_in_arrears_defer_nothing(self):
        order = await self._periodic(datetime(2025, 1, 1), "In Arrears")
        invoice = await self._bill(order, date(2025, 3, 5), datetime(2025, 3, 5))
        self.assertEqual(await self._deferrals(invoice), [])
