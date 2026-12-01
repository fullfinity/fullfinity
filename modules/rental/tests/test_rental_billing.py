# SPDX-License-Identifier: Apache-2.0
"""What the customer is charged: rental revenue, damages, late fees, deposits.

Three amounts on a rental order are easy to conflate and expensive to get wrong:

  * **Rental + damage** are revenue and are taxed.
  * **Late fees** are a penalty — added to the total but deliberately NOT taxed.
  * **The deposit** is a refundable liability, not revenue at all, so it is
    excluded from `total` and posted to a liability account rather than income.

If the deposit ever leaks into `total` the business overstates its revenue and
overpays tax on money it is holding on the customer's behalf. These tests pin
each amount separately so a change to one cannot quietly move another.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_billing
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model, UserError
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase

from fullfinity.modules.rental.tests.test_rental_lifecycle import RentalTestBase
from fullfinity.engine.utils import utc_now


class TestOrderTotals(RentalTestBase):
    async def test_rental_subtotal_is_quantity_times_window_price(self):
        variant = await self._rentable(daily=50.0)
        order, _ = await self._order(variant=variant, qty=2.0)
        order = await self._reload(order)
        # 3-day window at $50/day = $150 per unit, two units.
        self.assertEqual(order.rental_subtotal, 300.0)
        self.assertEqual(order.total, 300.0)

    async def test_deposit_is_excluded_from_the_order_total(self):
        """The deposit is money held, not money earned. It must never inflate
        revenue or the tax base."""
        variant = await self._rentable(daily=50.0, deposit=200.0)
        order, _ = await self._order(variant=variant, qty=2.0)
        order = await self._reload(order)

        self.assertEqual(order.deposit_total, 400.0, "2 units x $200 held")
        self.assertEqual(order.rental_subtotal, 300.0)
        self.assertEqual(order.total, 300.0, "the deposit is not revenue")

    async def test_damage_charges_join_the_total(self):
        order, _ = await self._order(qty=1.0)
        line = await self._line(order)
        await line.update(damage_charge=75.0)

        order = await self._reload(order)
        self.assertEqual(order.damage_total, 75.0)
        self.assertEqual(order.total, 150.0 + 75.0)

    async def test_late_fee_joins_the_total_untaxed(self):
        order, _ = await self._order(qty=1.0)
        await order.update(late_fee_amount=40.0)

        order = await self._reload(order)
        self.assertEqual(order.total, 150.0 + 40.0)
        self.assertEqual(order.total_tax, 0.0, "a penalty is not a taxable supply")

    async def test_discount_reduces_the_subtotal(self):
        order, _ = await self._order(qty=1.0)
        line = await self._line(order)
        await line.update(discount=10.0)

        order = await self._reload(order)
        self.assertEqual(order.rental_subtotal, 135.0)

    async def test_section_and_note_lines_do_not_affect_totals(self):
        order, variant = await self._order(qty=1.0)
        await self.RentalOrderLine.create(
            order=order.id, display_type="Section", description="Accessories",
        )
        await self.RentalOrderLine.create(
            order=order.id, display_type="Note", description="Handle with care",
        )
        order = await self._reload(order)
        self.assertEqual(order.rental_subtotal, 150.0)

    async def test_deposit_total_tracks_quantity_changes(self):
        variant = await self._rentable(deposit=100.0)
        order, _ = await self._order(variant=variant, qty=1.0)
        self.assertEqual((await self._reload(order)).deposit_total, 100.0)

        line = await self._line(order)
        await line.update(quantity=3.0)
        self.assertEqual((await self._reload(order)).deposit_total, 300.0)

    async def test_an_empty_order_totals_zero(self):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        order = await self._reload(order)
        self.assertEqual(order.total, 0.0)
        self.assertEqual(order.deposit_total, 0.0)


class TestInvoiceStatus(RentalTestBase):
    async def _invoice(self, order, post=True, **wizard_vals):
        """Invoice the order through the real wizard, and post the result so the
        computed `qty_invoiced` actually moves."""
        Wizard = get_model("RentalInvoiceWizard")
        vals = {"order": order.id, "include_damage": True, "include_late_fees": True}
        vals.update(wizard_vals)
        wizard = await Wizard.new(vals, ctx={"active_id": order.id})
        action = await wizard.action_create_invoice()

        FinancialDocument = get_model("FinancialDocument")
        doc_id = action.get("record_id") or action.get("res_id")
        invoice = await FinancialDocument.filter(id=doc_id).first()
        if post and invoice and invoice.state == "Draft":
            await invoice.post()
        return await FinancialDocument.filter(id=doc_id).first()

    async def test_a_quote_has_nothing_to_invoice(self):
        order, _ = await self._order()
        self.assertEqual((await self._reload(order)).invoice_status, "Nothing to Invoice")

    async def test_a_confirmed_order_is_to_invoice(self):
        order, _ = await self._order()
        await order.action_confirm()
        self.assertEqual((await self._reload(order)).invoice_status, "To Invoice")

    async def test_invoicing_everything_settles_the_order(self):
        """Driven through the real wizard and a posted invoice — `qty_invoiced`
        is computed from posted invoice lines, so nothing short of the real path
        actually moves the status."""
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        await self._invoice(await self._reload(order))

        self.assertEqual((await self._reload(order)).invoice_status, "Fully Invoiced")

    async def test_a_draft_invoice_does_not_count_as_invoiced(self):
        """Only a posted document represents a real receivable. A draft must
        leave the order billable, or an abandoned draft silently closes it."""
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        await self._invoice(await self._reload(order), post=False)

        self.assertEqual((await self._reload(order)).invoice_status, "To Invoice")

    async def test_uninvoiced_damage_keeps_it_billable(self):
        """Even with every rented unit invoiced, an unbilled damage charge must
        keep the order in To Invoice — otherwise the damage is written off."""
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        await self._invoice(await self._reload(order))

        line = await self._line(order)
        await line.update(damage_charge=60.0, damage_invoiced=False)
        self.assertEqual((await self._reload(order)).invoice_status, "To Invoice")

    async def test_invoicing_the_damage_settles_it(self):
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        line = await self._line(order)
        await line.update(damage_charge=60.0)

        await self._invoice(await self._reload(order))

        line = await self._line(order)
        self.assertTrue(line.damage_invoiced, "the damage must be marked billed")
        self.assertEqual((await self._reload(order)).invoice_status, "Fully Invoiced")

    async def test_unbilled_late_fee_keeps_it_billable(self):
        order, _ = await self._order(qty=1.0)
        await order.action_confirm()
        await self._invoice(await self._reload(order))

        await (await self._reload(order)).update(late_fee_amount=30.0, late_fee_invoiced=0.0)
        self.assertEqual((await self._reload(order)).invoice_status, "To Invoice")

    async def test_invoicing_the_late_fee_settles_it(self):
        order, _ = await self._order(qty=1.0)
        await order.action_confirm()
        await (await self._reload(order)).update(late_fee_amount=30.0)

        await self._invoice(await self._reload(order))

        order = await self._reload(order)
        self.assertEqual(order.late_fee_invoiced, 30.0)
        self.assertEqual(order.invoice_status, "Fully Invoiced")

    async def test_a_second_invoice_run_finds_nothing_left(self):
        order, _ = await self._order(qty=2.0)
        await order.action_confirm()
        await self._invoice(await self._reload(order))

        with self.assertRaises(UserError):
            await self._invoice(await self._reload(order))

    async def test_cannot_invoice_an_unconfirmed_rental(self):
        order, _ = await self._order()
        with self.assertRaises(UserError):
            await order.action_create_invoice()

    async def test_invoice_action_opens_the_wizard(self):
        order, _ = await self._order()
        await order.action_confirm()
        action = await (await self._reload(order)).action_create_invoice()
        self.assertEqual(action["type"], "wizard")
        self.assertEqual(action["model"], "RentalInvoiceWizard")


class TestLateFeeAccrual(RentalTestBase):
    """Overdue days are charged whole — a rental one hour late owes one day."""

    async def _overdue_order(self, days_late, qty=1.0, late_fee=0.0, daily=50.0):
        # Overdue days are ceil()'d, so an end exactly N days ago would round to
        # N+1 the instant the clock moves. Back off an hour to land squarely
        # inside day N however long the test takes.
        end = utc_now() - timedelta(days=days_late) + timedelta(hours=1)
        start = end - timedelta(days=3)
        variant = await self._rentable(daily=daily, late_fee=late_fee)
        order, _ = await self._order(variant=variant, qty=qty, start=start, end=end)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        return await self._reload(order)

    async def test_nothing_accrues_before_the_end_date(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        order = await self._reload(order)
        self.assertEqual(await order._accrued_late_fee(), 0.0)

    async def test_explicit_per_day_late_fee_is_used(self):
        order = await self._overdue_order(days_late=2, late_fee=25.0)
        self.assertEqual(await order._accrued_late_fee(), 50.0)

    async def test_late_fee_scales_with_quantity_still_out(self):
        order = await self._overdue_order(days_late=2, qty=3.0, late_fee=25.0)
        self.assertEqual(await order._accrued_late_fee(), 150.0)

    async def test_returned_units_stop_accruing(self):
        """Only what is still in the customer's hands should keep charging."""
        order = await self._overdue_order(days_late=2, qty=4.0, late_fee=25.0)
        line = await self._line(order)
        # Recorded on the line's ledger, as a return does — without the return's own
        # banking, so what is asserted is the accrual over the units still out.
        await get_model("RentalMovement").create(rental_line=line.id, kind="Return", quantity=3.0)

        order = await self._reload(order)
        self.assertEqual(await order._accrued_late_fee(), 50.0, "1 unit x $25 x 2 days")

    async def test_fully_returned_order_accrues_nothing(self):
        order = await self._overdue_order(days_late=5, qty=2.0, late_fee=25.0)
        line = await self._line(order)
        # Recorded on the line's ledger, as a return does — without the return's own
        # banking, so what is asserted is the accrual over the units still out.
        await get_model("RentalMovement").create(rental_line=line.id, kind="Return", quantity=2.0)

        order = await self._reload(order)
        self.assertEqual(await order._accrued_late_fee(), 0.0)

    async def test_a_partial_day_late_counts_as_a_whole_day(self):
        end = utc_now() - timedelta(hours=2)
        start = end - timedelta(days=3)
        variant = await self._rentable(late_fee=25.0)
        order, _ = await self._order(variant=variant, start=start, end=end)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()

        order = await self._reload(order)
        self.assertEqual(await order._accrued_late_fee(), 25.0)

    async def test_policy_percentage_applies_when_the_product_has_no_late_fee(self):
        """With no per-product fee, the configured percentage of the daily rate
        is charged — the default policy is 100%."""
        order = await self._overdue_order(days_late=2, late_fee=0.0, daily=50.0)
        self.assertEqual(await order._accrued_late_fee(), 100.0)

    async def test_policy_percentage_is_configurable(self):
        await set_param("rental_late_fee_percent", "50")
        params_cache.invalidate(self.env.db_name)

        order = await self._overdue_order(days_late=2, late_fee=0.0, daily=50.0)
        self.assertEqual(await order._accrued_late_fee(), 50.0, "2 days at 50% of $50")

    async def test_overdue_flag_is_set_while_goods_are_out_past_the_end(self):
        order = await self._overdue_order(days_late=1)
        self.assertTrue(order.is_overdue)
        self.assertEqual(order.overdue_label, "Overdue")

    async def test_a_returned_order_is_not_overdue(self):
        order = await self._overdue_order(days_late=1)
        await self._return_all(order)
        order = await self._reload(order)
        self.assertFalse(order.is_overdue)
        self.assertEqual(order.overdue_label, "")

    async def test_cron_accrual_never_lowers_an_already_invoiced_fee(self):
        """Once a late fee has been billed it is a floor — a later recomputation
        must not credit the customer back by silently reducing it."""
        order = await self._overdue_order(days_late=2, late_fee=25.0)
        await order.update(late_fee_invoiced=200.0)

        await self.RentalOrder.cron_accrue_late_fees()

        order = await self._reload(order)
        self.assertEqual(order.late_fee_amount, 200.0)

    async def test_cron_accrual_writes_the_current_amount(self):
        order = await self._overdue_order(days_late=3, late_fee=10.0)
        await self.RentalOrder.cron_accrue_late_fees()

        order = await self._reload(order)
        self.assertEqual(order.late_fee_amount, 30.0)
        self.assertTrue(order.is_overdue)


class TestDepositCollection(RentalTestBase):
    async def _confirmed_with_deposit(self, deposit=150.0, qty=1.0):
        variant = await self._rentable(deposit=deposit)
        order, _ = await self._order(variant=variant, qty=qty)
        await order.action_confirm()
        return await self._reload(order)

    async def test_collecting_raises_a_deposit_invoice_and_marks_it_held(self):
        order = await self._confirmed_with_deposit()
        await order.action_collect_deposit()

        order = await self._reload(order)
        self.assertEqual(order.deposit_status, "Held")

        RentalDeposit = get_model("RentalDeposit")
        deposits = await RentalDeposit.filter(rental_order=order.id).all()
        self.assertEqual(len(deposits), 1)
        self.assertEqual(deposits[0].amount, 150.0)
        self.assertEqual(deposits[0].state, "Held")

    async def test_the_deposit_invoice_does_not_post_to_revenue(self):
        """A deposit is the customer's money. Its invoice line must land on a
        liability account, or held cash is reported as earned income."""
        order = await self._confirmed_with_deposit()
        await order.action_collect_deposit()

        RentalDeposit = get_model("RentalDeposit")
        FinancialDocumentLine = get_model("FinancialDocumentLine")
        deposit = await RentalDeposit.filter(rental_order=order.id).first()
        lines = await FinancialDocumentLine.filter(
            financial_document=deposit.invoice_id
        ).prefetch_related("account").all()

        self.assertTrue(lines)
        account = lines[0].account
        self.assertIsNotNone(account, "the deposit line must be posted to an account")
        self.assertNotEqual(
            (account.type or ""), "Income",
            "a held deposit is a liability, never revenue",
        )

    async def test_collecting_twice_is_refused(self):
        order = await self._confirmed_with_deposit()
        await order.action_collect_deposit()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_collect_deposit()

    async def test_cannot_collect_on_an_order_with_no_deposit(self):
        variant = await self._rentable(deposit=0.0)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_collect_deposit()

    async def test_cannot_collect_before_confirmation(self):
        variant = await self._rentable(deposit=150.0)
        order, _ = await self._order(variant=variant)
        with self.assertRaises(UserError):
            await order.action_collect_deposit()

    async def test_deposit_notice_appears_only_while_uncollected(self):
        order = await self._confirmed_with_deposit()
        self.assertTrue(order.deposit_notice, "an uncollected deposit should warn")

        await order.action_collect_deposit()
        self.assertFalse(
            (await self._reload(order)).deposit_notice,
            "the alert must self-hide once collected",
        )

    async def test_no_notice_on_a_draft_quote(self):
        """A deposit isn't collectible on a quotation, so nagging about it there
        is noise."""
        variant = await self._rentable(deposit=150.0)
        order, _ = await self._order(variant=variant)
        self.assertFalse((await self._reload(order)).deposit_notice)


class TestDepositRefund(RentalTestBase):
    """A collected deposit is the customer's money and must be given back. It used to have no
    way back at all: Collect Deposit raised the invoice, and nothing ever refunded it — the
    rental sat at "Held" forever and the liability never cleared."""

    async def _returned_with_deposit(self, deposit=150.0, post=True):
        variant = await self._rentable(deposit=deposit)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        order = await self._reload(order)
        await order.action_collect_deposit()
        dep = await get_model("RentalDeposit").filter(rental_order=order.id).prefetch_related("invoice").first()
        if post:
            await dep.invoice.post()
        order = await self._reload(order)
        await order.action_pickup()
        await self._return_all(await self._reload(order))
        return await self._reload(order), dep

    async def test_refund_raises_a_credit_note_on_the_deposit_account(self):
        order, dep = await self._returned_with_deposit()
        await order.action_refund_deposit()

        order = await self._reload(order)
        self.assertEqual(order.deposit_status, "Refunded")
        dep = await get_model("RentalDeposit").filter(id=dep.id).prefetch_related("refund", "invoice").first()
        self.assertEqual(dep.state, "Refunded")
        self.assertEqual(dep.refunded_amount, 150.0)
        self.assertEqual(dep.refund.type, "Credit Note")
        self.assertEqual(dep.refund.source_document, dep.invoice.number)

        Line = get_model("FinancialDocumentLine")
        charged = await Line.filter(financial_document=dep.invoice_id).first()
        refunded = await Line.filter(financial_document=dep.refund_id).first()
        self.assertEqual(refunded.unit_price, 150.0)
        self.assertEqual(refunded.account_id, charged.account_id,
                         "the refund clears the liability the deposit was collected on")

    async def test_refund_is_refused_while_the_goods_are_out(self):
        variant = await self._rentable(deposit=150.0)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        order = await self._reload(order)
        await order.action_collect_deposit()
        await (await self._reload(order)).action_pickup()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_refund_deposit()

    async def test_refund_is_refused_while_the_deposit_invoice_is_a_draft(self):
        order, _ = await self._returned_with_deposit(post=False)
        with self.assertRaises(UserError):
            await order.action_refund_deposit()
        self.assertEqual((await self._reload(order)).deposit_status, "Held")

    async def test_refunding_twice_is_refused(self):
        order, _ = await self._returned_with_deposit()
        await order.action_refund_deposit()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_refund_deposit()

    async def test_a_cancelled_rental_refunds_its_deposit(self):
        variant = await self._rentable(deposit=80.0)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        order = await self._reload(order)
        await order.action_collect_deposit()
        dep = await get_model("RentalDeposit").filter(rental_order=order.id).prefetch_related("invoice").first()
        await dep.invoice.post()
        await (await self._reload(order)).action_cancel()
        await (await self._reload(order)).action_refund_deposit()
        self.assertEqual((await self._reload(order)).deposit_status, "Refunded")

    async def test_a_deleted_deposit_invoice_held_nothing(self):
        order, dep = await self._returned_with_deposit(post=False)
        await dep.invoice.delete()
        result = await order.action_refund_deposit()
        self.assertEqual(result["type"], "notify")
        self.assertEqual((await self._reload(order)).deposit_status, "Not Collected")
        self.assertFalse(await get_model("RentalDeposit").filter(rental_order=order.id).exists())


class TestDepositRefundUnderACitingRegime(TestDepositRefund):
    """Where the law requires a credit note to cite its invoice and say why, the deposit refund
    still posts: it names the deposit invoice and the rental."""

    async def test_the_refund_cites_the_deposit_invoice_and_says_why(self):
        from fullfinity.modules.invoicing.tests._citing_regime import require_credit_notes_to_cite_and_explain

        order, dep = await self._returned_with_deposit()
        await require_credit_notes_to_cite_and_explain(order.company_id)
        await order.action_refund_deposit()
        dep = await get_model("RentalDeposit").filter(id=dep.id).prefetch_related("refund", "invoice").first()
        await dep.refund.post()  # refused before: no invoice cited, no reason given
        dep = await get_model("RentalDeposit").filter(id=dep.id).prefetch_related("refund", "invoice").first()
        self.assertEqual(dep.refund.state, "Posted")
        self.assertEqual(dep.refund.source_document, dep.invoice.number)
        self.assertIn(order.name, dep.refund.credit_reason)

    # The inherited cases need not run again.
    test_refund_raises_a_credit_note_on_the_deposit_account = None
    test_refund_is_refused_while_the_goods_are_out = None
    test_refund_is_refused_while_the_deposit_invoice_is_a_draft = None
    test_refunding_twice_is_refused = None
    test_a_cancelled_rental_refunds_its_deposit = None
    test_a_deleted_deposit_invoice_held_nothing = None


class TestLateReturnIsCharged(RentalTestBase):
    """Late fees used to accrue only through the daily run, and only for units still out. A
    rental returned late before the next run was never charged, and a partial return made the
    next run lower the fee already accrued for the units that came back."""

    async def _overdue(self, days_late, qty=1.0, late_fee=25.0):
        end = utc_now() - timedelta(days=days_late) + timedelta(hours=1)
        variant = await self._rentable(late_fee=late_fee)
        order, _ = await self._order(variant=variant, qty=qty, start=end - timedelta(days=3), end=end)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        return await self._reload(order)

    async def test_a_late_return_is_charged_without_waiting_for_the_daily_run(self):
        order = await self._overdue(days_late=2)
        await self._return_all(order)
        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertEqual(order.late_fee_amount, 50.0, "1 unit x $25 x 2 days")

    async def test_a_partial_return_keeps_what_the_returned_units_owe(self):
        order = await self._overdue(days_late=2, qty=4.0)
        await self._return_all(order, qty=3.0)
        await self.RentalOrder.cron_accrue_late_fees()
        order = await self._reload(order)
        # 3 returned units banked 3 x 25 x 2, and the one still out accrues 1 x 25 x 2.
        self.assertEqual(order.late_fee_amount, 200.0)

    async def test_an_on_time_return_owes_nothing(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        await self._return_all(await self._reload(order))
        self.assertEqual((await self._reload(order)).late_fee_amount, 0.0)


class TestDepositRefundRoleCrawlPaths(RentalTestBase):
    """Paths the role crawl takes: the deposit collected but its invoice never posted, then the
    rental cancelled (or sent, confirmed and cancelled) and Refund Deposit pressed."""

    async def _cancelled_with_unposted_deposit(self, send=False):
        variant = await self._rentable(deposit=120.0)
        order, _ = await self._order(variant=variant)
        if send:
            await order.action_send()
            order = await self._reload(order)
        await order.action_confirm()
        await (await self._reload(order)).action_collect_deposit()
        await (await self._reload(order)).action_cancel()
        return await self._reload(order)

    async def test_refund_after_cancel_with_a_draft_deposit_invoice_is_refused_clearly(self):
        order = await self._cancelled_with_unposted_deposit()
        async with self.act_as_role("rental_manager_group"):
            # A UserError naming the draft — it used to be a RelationshipError: the agent's
            # rights could not load the deposit's invoice.
            with self.assertRaises(UserError) as caught:
                await order.action_refund_deposit()
        self.assertIn("still a draft", str(caught.exception))
        self.assertEqual((await self._reload(order)).deposit_status, "Held")

    async def test_refund_after_send_confirm_cancel_is_refused_clearly(self):
        order = await self._cancelled_with_unposted_deposit(send=True)
        async with self.act_as_role("rental_manager_group"):
            with self.assertRaises(UserError):
                await order.action_refund_deposit()

    async def test_refund_as_the_rental_manager_after_posting(self):
        order = await self._cancelled_with_unposted_deposit()
        dep = await get_model("RentalDeposit").filter(rental_order=order.id).prefetch_related("invoice").first()
        await dep.invoice.post()
        async with self.act_as_role("rental_manager_group"):
            await (await self._reload(order)).action_refund_deposit()
        self.assertEqual((await self._reload(order)).deposit_status, "Refunded")


class TestRentalAgentDrivesTheLifecycle(RentalTestBase):
    """The actions a rental agent presses write fields the order locks once it is out (the
    late fee, the deposit status, the return stamp). They are consequences of the action, not
    edits — the lock must not refuse them, which only shows under a real role (tests otherwise
    run elevated)."""

    async def test_an_agent_records_a_late_return(self):
        end = utc_now() - timedelta(days=2) + timedelta(hours=1)
        variant = await self._rentable(late_fee=25.0, deposit=50.0)
        async with self.act_as_role("rental_user_group"):
            order, _ = await self._order(variant=variant, start=end - timedelta(days=3), end=end)
            await order.action_confirm()
            await (await self._reload(order)).action_collect_deposit()
            await (await self._reload(order)).action_pickup()
            await self._return_all(await self._reload(order))
        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertEqual(order.late_fee_amount, 50.0)

    async def test_an_agent_collects_a_deposit_after_pickup(self):
        variant = await self._rentable(deposit=50.0)
        async with self.act_as_role("rental_user_group"):
            order, _ = await self._order(variant=variant)
            await order.action_confirm()
            await (await self._reload(order)).action_pickup()
            await (await self._reload(order)).action_collect_deposit()
        self.assertEqual((await self._reload(order)).deposit_status, "Held")
