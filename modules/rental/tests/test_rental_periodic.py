# SPDX-License-Identifier: Apache-2.0
"""Long and open-ended hires: handovers in stages, billing by the period, swaps, rate changes.

A rental billed by the period is charged, period by period, for what actually happened in
it — the units the customer held (the line's movements), for as long as they held them, at
the rate in force, counting the days the charging calendar counts — against what each period
has been invoiced so far. These tests pin each of the cases that one comparison has to get
right: whole periods, the last period cut short by the return, a period billed in advance
and then cut short, a unit returned part-way through, a rate change inside a period, only
working days charged, a swap that must change nothing, and an invoice cancelled.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_periodic
"""

from datetime import timedelta

from dateutil.relativedelta import relativedelta

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.utils import utc_now

from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase


class PeriodicTestBase(RentalTestBase):
    async def setUp(self):
        await super().setUp()
        self.RentalMovement = get_model("RentalMovement")
        self.FinancialDocument = get_model("FinancialDocument")
        self.FinancialDocumentLine = get_model("FinancialDocumentLine")
        self.Link = get_model("FkRentalLineInvoiceLine")
        # Past windows are the point here (periods must have run), so a booking that reaches
        # back must not be refused for the units another test holds.
        await set_param("rental_allow_overbooking", "true")
        params_cache.invalidate(self.env.db_name)
        self.now = utc_now().replace(microsecond=0)

    async def _periodic(self, start, cycle="Monthly", timing="In Arrears", qty=1.0, rate=1000.0,
                        calendar="All Days", pick_up=True, interval=7, variant=None):
        """An open-ended rental billed by ``cycle``, its line at ``rate`` a period, untaxed so
        the figures are the test's — confirmed, and picked up at ``start`` unless told not to."""
        variant = variant or await self._rentable(quantity=50.0)
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=start, rental_end=None, is_open_ended=True,
            billing_cycle=cycle, billing_timing=timing, charging_calendar=calendar,
            billing_interval_days=interval,
        ))[0]
        line = (await self.RentalOrderLine.create(
            order=order.id, display_type="Product", product_variant=variant.id, quantity=qty,
        ))[0]
        await line.update(unit_price=rate, taxes=[["clear"]])
        await (await self._reload(order)).action_confirm()
        order = await self._reload(order)
        if pick_up:
            await order._complete_pickup(await order._remaining_to_pick_up(), at=start)
        return await self._reload(order), await self.RentalOrderLine.filter(id=line.id).first()

    async def _bill(self, order, as_of=None, post=True):
        invoice, credit = await (await self._reload(order))._bill_periods(post=post, as_of=as_of)
        return invoice, credit

    async def _doc_lines(self, doc):
        if not doc:
            return []
        return await self.FinancialDocumentLine.filter(
            financial_document=doc.id, display_type="Product"
        ).order_by("id ASC").all()


class TestOpenEnded(PeriodicTestBase):
    async def test_a_rental_without_an_end_must_say_it_is_open_ended(self):
        variant = await self._rentable()
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, rental_start=self.start, rental_end=None,
        ))[0]
        await self.RentalOrderLine.create(order=order.id, display_type="Product",
                                          product_variant=variant.id, quantity=1.0)
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_confirm()

    async def test_an_open_ended_rental_is_billed_by_the_period(self):
        variant = await self._rentable()
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, rental_start=self.start,
            rental_end=None, is_open_ended=True,
        ))[0]
        self.assertEqual((await self._reload(order)).billing_cycle, "Monthly",
                         "monthly unless another cycle is chosen, on every path")
        await order.update(billing_cycle="Whole Rental")
        await self.RentalOrderLine.create(order=order.id, display_type="Product",
                                          product_variant=variant.id, quantity=1.0)
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_confirm()

    async def test_open_ended_holds_have_no_end_and_block_later_bookings(self):
        variant = await self._rentable(quantity=2.0)
        await set_param("rental_allow_overbooking", "false")
        params_cache.invalidate(self.env.db_name)
        order, _line = await self._periodic(self.start, qty=2.0, variant=variant, pick_up=False)
        self.assertIsNone(order.rental_end)
        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual([h.date_to for h in holds], [None])

        # A booking a year later still finds both units taken.
        later, _ = await self._order(variant=variant, qty=1.0, start=self.start + timedelta(days=365),
                                     end=self.start + timedelta(days=368))
        with self.assertRaises(UserError):
            await later.action_confirm()

        # Once the customer gives a return date, the units are free after it.
        await order._set_return_date(self.start + timedelta(days=30))
        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual([h.date_to for h in holds], [self.start + timedelta(days=30)])
        await (await self._reload(later)).action_confirm()

    async def test_an_open_ended_rental_is_not_overdue_until_it_has_a_return_date(self):
        order, _line = await self._periodic(self.now - timedelta(days=40))
        self.assertFalse(order.is_overdue)
        await order._set_return_date(self.now - timedelta(days=1))
        order = await self._reload(order)
        self.assertTrue(order.is_overdue)

    async def test_no_late_fee_on_a_rental_billed_by_the_period(self):
        """Its periods charge the overdue days already — a late fee would charge them twice."""
        order, _line = await self._periodic(self.now - timedelta(days=40))
        await order._set_return_date(self.now - timedelta(days=5))
        await self.RentalOrder.cron_accrue_late_fees()
        order = await self._reload(order)
        self.assertEqual(order.late_fee_amount, 0.0)


class TestHandoversInStages(PeriodicTestBase):
    async def test_a_line_goes_out_in_stages(self):
        order, _ = await self._order(qty=5.0)
        await order.action_confirm()
        order = await self._reload(order)
        line = await self._line(order)
        await order._pick_up({line.id: 2.0})

        order = await self._reload(order)
        line = await self._line(order)
        self.assertEqual(order.state, "Picked Up")
        self.assertTrue(order.pickup_pending)
        self.assertEqual((line.qty_picked_up, line.qty_out), (2.0, 2.0))

        await order.action_pickup()
        order = await self._reload(order)
        line = await self._line(order)
        self.assertFalse(order.pickup_pending)
        self.assertEqual((line.qty_picked_up, line.qty_out), (5.0, 5.0))
        with self.assertRaises(UserError):
            await order.action_pickup()

    async def test_the_pickup_wizard_hands_over_what_it_is_given(self):
        order, _ = await self._order(qty=4.0)
        await order.action_confirm()
        Wizard = get_model("RentalPickupWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        defaults = await Wizard._default_get({"active_id": order.id})
        wizard.lines = defaults["lines"]
        self.assertEqual(wizard.lines[0].quantity, 4.0)
        wizard.lines[0].quantity = 1.0
        await wizard.action_confirm_pickup()
        line = await self._line(order)
        self.assertEqual(line.qty_out, 1.0)

    async def test_a_partial_return_frees_the_units_that_came_back(self):
        """A unit returned early is available again from that moment — not held to the end."""
        variant = await self._rentable(quantity=2.0)
        await set_param("rental_allow_overbooking", "false")
        params_cache.invalidate(self.env.db_name)
        order, _ = await self._order(variant=variant, qty=2.0, start=self.now - timedelta(days=1),
                                     end=self.now + timedelta(days=10))
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        await self._return_all(await self._reload(order), qty=1.0)
        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up")
        free = await self.RentalReservation.available_quantity(
            variant, self.now + timedelta(days=2), self.now + timedelta(days=4))
        self.assertEqual(free, 1.0)

    async def test_returning_what_went_out_can_close_a_rental_with_units_never_collected(self):
        order, _ = await self._order(qty=3.0)
        await order.action_confirm()
        order = await self._reload(order)
        line = await self._line(order)
        await order._pick_up({line.id: 1.0})
        order = await self._reload(order)
        # Everything that went out is back — but two units were never collected.
        await order._complete_return(None)
        self.assertEqual((await self._reload(order)).state, "Picked Up")
        await (await self._reload(order))._complete_return({}, release_remaining=True)
        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        holds = await self.RentalReservation.filter(rental_order=order.id, state__in=["Reserved", "Picked Up"]).all()
        self.assertEqual(holds, [])

    async def test_movements_are_the_record_of_every_handover(self):
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        await self._return_all(await self._reload(order), qty=2.0)
        line = await self._line(order)
        kinds = [(m.kind, m.quantity) for m in await self.RentalMovement.filter(rental_line=line.id).all()]
        self.assertEqual(kinds, [("Pickup", 2.0), ("Return", 2.0)])
        self.assertEqual((line.qty_picked_up, line.qty_returned, line.qty_out), (2.0, 2.0, 0.0))


class TestBillingInArrears(PeriodicTestBase):
    async def test_each_month_that_has_run_is_invoiced_once(self):
        start = self.now - timedelta(days=65)
        order, line = await self._periodic(start, qty=2.0, rate=1000.0)
        self.assertEqual(order.invoice_status, "To Invoice")
        invoice, credit = await self._bill(order)
        self.assertIsNone(credit)
        rows = await self._doc_lines(invoice)
        self.assertEqual([(r.quantity, r.unit_price) for r in rows], [(2.0, 1000.0), (2.0, 1000.0)])

        # A second run finds nothing more to bill until the third month has run.
        again, _ = await self._bill(order)
        self.assertIsNone(again)
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "Invoiced to Date")
        self.assertEqual(order.next_billing_date, start + relativedelta(months=3))

    async def test_the_last_month_is_charged_for_the_part_that_ran(self):
        start = self.now - timedelta(days=70)
        order, line = await self._periodic(start, rate=1000.0)
        await self._bill(order)
        # Back 10 days into the third month.
        back = start + relativedelta(months=2) + timedelta(days=10)
        month = (start + relativedelta(months=3)) - (start + relativedelta(months=2))
        await (await self._reload(order))._complete_return(None, at=back)
        invoice, _ = await self._bill(order)
        rows = await self._doc_lines(invoice)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].quantity, round(timedelta(days=10) / month, 6), places=6)

        order = await self._reload(order)
        self.assertTrue(order.billing_settled)
        self.assertEqual(order.invoice_status, "Fully Invoiced")
        await order.action_mark_done()

    async def test_a_unit_returned_part_way_through_a_period_is_charged_for_its_share(self):
        start = self.now - timedelta(days=20)
        order, line = await self._periodic(start, cycle="Weekly", qty=2.0, rate=100.0)
        await self._bill(order)  # two whole weeks: 2 units each
        # One unit comes back half-way through the third week.
        await (await self._reload(order))._complete_return(
            {line.id: 1.0}, at=start + timedelta(days=14, hours=84))
        invoice, _ = await self._bill(order, as_of=start + timedelta(days=21))
        rows = await self._doc_lines(invoice)
        self.assertEqual([r.quantity for r in rows], [1.5])

    async def test_a_cancelled_invoice_leaves_its_period_to_be_billed_again(self):
        order, _line = await self._periodic(self.now - timedelta(days=35))
        invoice, _ = await self._bill(order)
        await invoice.cancel()
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "To Invoice")
        again, _ = await self._bill(order)
        self.assertEqual([r.quantity for r in await self._doc_lines(again)], [1.0])

    async def test_a_damage_charge_on_a_periodic_rental_is_billed_with_its_periods(self):
        order, line = await self._periodic(self.now - timedelta(days=35))
        await line.update(damage_charge=80.0)
        invoice, _ = await self._bill(order)
        rows = await self.FinancialDocumentLine.filter(financial_document=invoice.id).all()
        self.assertIn(80.0, [r.unit_price for r in rows])
        self.assertTrue((await self.RentalOrderLine.filter(id=line.id).first()).damage_invoiced)

    async def test_a_period_on_a_draft_invoice_counts_as_invoiced(self):
        order, _line = await self._periodic(self.now - timedelta(days=35))
        await self._bill(order, post=False)
        self.assertEqual((await self._reload(order)).invoice_status, "Invoiced to Date")

    async def test_the_daily_run_bills_what_is_due(self):
        order, _line = await self._periodic(self.now - timedelta(days=35))
        await self.RentalOrder.cron_bill_rentals()
        links = await self.Link.filter(rental_line__order=order.id, period_start__isnull=False).all()
        self.assertEqual(len(links), 1)
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "Invoiced to Date")


class TestBillingInAdvance(PeriodicTestBase):
    async def test_the_running_period_is_billed_as_it_starts_and_credited_if_cut_short(self):
        start = self.now - timedelta(days=10)
        order, _line = await self._periodic(start, cycle="Weekly", timing="In Advance", rate=70.0)
        invoice, _ = await self._bill(order)
        # Week one has run, week two has started: both billed whole.
        self.assertEqual([r.quantity for r in await self._doc_lines(invoice)], [1.0, 1.0])

        # Back a day into... the second week ends 4 days from now; returned now (3 of 7 days).
        await (await self._reload(order))._complete_return(None)
        order = await self._reload(order)
        self.assertEqual(order.invoice_status, "To Invoice")
        _none, credit = await self._bill(order)
        rows = await self._doc_lines(credit)
        self.assertEqual(len(rows), 1)
        self.assertAlmostEqual(rows[0].quantity, 4.0 / 7.0, places=4)
        self.assertEqual(credit.type, "Credit Note")
        self.assertTrue((await self._reload(order)).billing_settled)


class TestRatesAndCalendars(PeriodicTestBase):
    async def test_a_rate_change_splits_the_period_it_falls_in(self):
        start = self.now - timedelta(days=9)
        order, line = await self._periodic(start, cycle="Weekly", rate=70.0)
        await self._bill(order)  # week one at 70
        Wizard = get_model("RentalRateWizard")
        wizard = await Wizard.new({"rental_line": line.id, "unit_price": 140.0,
                                   "effective_from": start + timedelta(days=10)},
                                  ctx={"active_id": line.id})
        await wizard.action_confirm_rate()
        # Week two runs to day 14: 3 days at 70, 4 days at 140.
        invoice, _ = await self._bill(order, as_of=start + timedelta(days=14))
        rows = sorted((r.unit_price, round(r.quantity, 4)) for r in await self._doc_lines(invoice))
        self.assertEqual(rows, [(70.0, round(3 / 7, 4)), (140.0, round(4 / 7, 4))])
        self.assertEqual((await self.RentalOrderLine.filter(id=line.id).first()).unit_price, 140.0)

    async def test_a_rate_change_cannot_reach_back_into_what_was_invoiced(self):
        start = self.now - timedelta(days=9)
        order, line = await self._periodic(start, cycle="Weekly", rate=70.0)
        await self._bill(order)
        Wizard = get_model("RentalRateWizard")
        wizard = await Wizard.new({"rental_line": line.id, "unit_price": 140.0,
                                   "effective_from": start + timedelta(days=2)},
                                  ctx={"active_id": line.id})
        with self.assertRaises(UserError):
            await wizard.action_confirm_rate()

    async def test_only_working_days_are_charged(self):
        # A Monday, so the first week is Mon–Sun and holds five working days.
        monday = (self.now - timedelta(days=self.now.weekday() + 14)).replace(hour=0, minute=0, second=0)
        order, line = await self._periodic(monday, cycle="Weekly", rate=500.0, calendar="Working Days")
        self.assertTrue(order.work_schedule_id, "the shipped working week is resolved")
        # Back on Wednesday evening of the second week: Mon + Tue + Wed of five working days.
        await (await self._reload(order))._complete_return(None, at=monday + timedelta(days=9, hours=20))
        invoice, _ = await self._bill(order)
        rows = [round(r.quantity, 4) for r in await self._doc_lines(invoice)]
        self.assertEqual(rows, [1.0, 0.6])

    async def test_a_working_day_week_is_priced_from_its_working_days(self):
        variant = await self._rentable(daily=50.0, weekly=400.0, quantity=5.0)
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id, rental_start=self.start,
            rental_end=None, is_open_ended=True, billing_cycle="Weekly",
            charging_calendar="Working Days",
        ))[0]
        line = (await self.RentalOrderLine.create(order=order.id, display_type="Product",
                                                  product_variant=variant.id, quantity=1.0))[0]
        # Five working days at $50 beat a $400 week.
        self.assertEqual((await self.RentalOrderLine.filter(id=line.id).first()).unit_price, 250.0)


class TestSwap(PeriodicTestBase):
    async def test_a_swap_changes_nothing_the_customer_is_billed_for(self):
        start = self.now - timedelta(days=20)
        order, line = await self._periodic(start, cycle="Weekly", qty=2.0, rate=100.0)
        Wizard = get_model("RentalSwapWizard")
        wizard = await Wizard.new({"rental_line": line.id, "quantity_out": 2.0, "quantity": 1.0,
                                   "return_condition": "Damaged", "damage_charge": 30.0,
                                   "note": "Cracked guard"}, ctx={"active_id": line.id})
        await wizard.action_confirm_swap()

        line = await self.RentalOrderLine.filter(id=line.id).first()
        self.assertEqual(line.qty_out, 2.0)
        self.assertEqual(line.damage_charge, 30.0)
        moves = await self.RentalMovement.filter(rental_line=line.id, swap=True).all()
        self.assertEqual(sorted(m.kind for m in moves), ["Pickup", "Return"])

        invoice, _ = await self._bill(order)
        rows = await self.FinancialDocumentLine.filter(financial_document=invoice.id).order_by("id ASC").all()
        charges = [r.quantity for r in rows if r.unit_price == 100.0]
        self.assertEqual(charges, [2.0, 2.0], "both weeks charged for both units, swap or not")
        self.assertIn(30.0, [r.unit_price for r in rows])

    async def test_only_units_the_customer_has_can_be_swapped(self):
        order, line = await self._periodic(self.now - timedelta(days=3), qty=1.0)
        with self.assertRaises(UserError):
            await order._swap_units(line, 2.0)


class TestWholeRentalInvoice(PeriodicTestBase):
    async def test_the_invoice_carries_the_line_discount(self):
        """The order's subtotal is net of the discount, so its invoice must be too."""
        order, _ = await self._order(qty=1.0)
        line = await self._line(order)
        await line.update(discount=10.0, taxes=[["clear"]])
        await (await self._reload(order)).action_confirm()
        Wizard = get_model("RentalInvoiceWizard")
        wizard = await Wizard.new({"order": order.id, "include_damage": True, "include_late_fees": True},
                                  ctx={"active_id": order.id})
        action = await wizard.action_create_invoice()
        doc_line = await self.FinancialDocumentLine.filter(
            financial_document=action["record_id"], display_type="Product").first()
        self.assertEqual(doc_line.discount, 10.0)
        self.assertEqual(doc_line.subtotal, 135.0)


class TestAsARentalAgent(PeriodicTestBase):
    """The agent running the rental is not an accountant and holds no inventory rights: every
    new action must work on the rental's own authority."""

    async def test_an_agent_picks_up_in_stages_swaps_changes_the_rate_and_bills(self):
        start = self.now - timedelta(days=20)
        order, line = await self._periodic(start, cycle="Weekly", qty=3.0, rate=100.0, pick_up=False,
                                           calendar="Working Days")
        # Two of the three went out three weeks ago (dated as the fixture, not the agent).
        await order._complete_pickup({line.id: 2.0}, at=start)
        # A manager: the order is someone else's, and an agent sees only their own.
        async with self.act_as_role("rental_manager_group"):
            await (await self._reload(order)).action_pickup()
            swap = await get_model("RentalSwapWizard").new(
                {"rental_line": line.id, "quantity_out": 3.0, "quantity": 1.0}, ctx={"active_id": line.id})
            await swap.action_confirm_swap()
            rate = await get_model("RentalRateWizard").new(
                {"rental_line": line.id, "unit_price": 120.0, "effective_from": self.now + timedelta(days=1)},
                ctx={"active_id": line.id})
            await rate.action_confirm_rate()
            wizard = await get_model("RentalInvoiceWizard").new(
                {"order": order.id, "include_damage": True}, ctx={"active_id": order.id})
            await wizard.action_create_invoice()
        line = await self.RentalOrderLine.filter(id=line.id).first()
        self.assertEqual((line.qty_out, line.unit_price), (3.0, 120.0))
        self.assertTrue(await self.Link.filter(rental_line=line.id, period_start__isnull=False).exists())
