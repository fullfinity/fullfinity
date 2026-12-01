# SPDX-License-Identifier: Apache-2.0
"""The rental state machine and its guards.

Quote → Sent → Confirmed (units held) → Picked Up (goods out) → Returned → Done,
with Cancelled hanging off the early states. Every transition here has a guard,
and the guards are the product: confirming an over-booked window, handing goods
over without the deposit, cancelling an order that has already been invoiced, or
completing one whose goods are still out are all things that cost real money if
they slip through.

`RentalTestBase` is shared with the billing tests.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_lifecycle
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model, UserError, ValidationError
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class RentalTestBase(TestCase):
    async def setUp(self):
        self.RentalOrder = get_model("RentalOrder")
        self.RentalOrderLine = get_model("RentalOrderLine")
        self.RentalReservation = get_model("RentalReservation")
        self.RentalPricing = get_model("RentalPricing")
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")
        self.Contact = get_model("Contact")
        self.Currency = get_model("Currency")

        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.contact = (await self.Contact.create(name="Rental Test Customer"))[0]
        # A future window, so the default fixture is never accidentally overdue —
        # late-fee accrual keys on "now", and a hardcoded past date would make
        # every unrelated order silently accrue penalties.
        self.start = utc_now().replace(microsecond=0) + timedelta(days=7)
        self.end = self.start + timedelta(days=3)

    async def _rentable(self, name="Test Excavator", daily=50.0, deposit=0.0,
                        late_fee=0.0, quantity=10.0, weekly=None):
        product = (await self.Product.create(
            name=name, is_rentable=True, sale_price=daily,
            rental_deposit=deposit, rental_late_fee=late_fee,
        ))[0]
        await self.RentalPricing.create(product=product.id, period="Day", price=daily)
        if weekly is not None:
            await self.RentalPricing.create(product=product.id, period="Week", price=weekly)
        variant = await self.ProductVariant.filter(product=product.id).first()
        await variant.update(rental_quantity=quantity)
        return await self.ProductVariant.filter(id=variant.id).first()

    async def _order(self, variant=None, qty=1.0, start=None, end=None, **vals):
        variant = variant or await self._rentable()
        order = (await self.RentalOrder.create(
            contact=self.contact.id,
            currency=self.currency.id,
            rental_start=start or self.start,
            rental_end=end or self.end,
            **vals,
        ))[0]
        await self.RentalOrderLine.create(
            order=order.id, display_type="Product",
            product_variant=variant.id, quantity=qty,
        )
        return await self.RentalOrder.filter(id=order.id).first(), variant

    async def _reload(self, order):
        return await self.RentalOrder.filter(id=order.id).first()

    async def _line(self, order):
        return await self.RentalOrderLine.filter(
            order=order.id, display_type="Product"
        ).first()

    async def _return_all(self, order, condition="Good", damage=0.0, qty=None):
        """Drive the real return wizard rather than writing qty_returned directly —
        the wizard is where the return is validated and the order transitioned."""
        Wizard = get_model("RentalReturnWizard")
        wizard = await Wizard.new({"order": order.id}, ctx={"active_id": order.id})
        defaults = await Wizard._default_get({"active_id": order.id})
        wizard.lines = defaults.get("lines") or []
        for wl in wizard.lines:
            if qty is not None:
                wl.qty_returned = qty
            wl.return_condition = condition
            wl.damage_charge = damage
        return await wizard.action_confirm_return()


class TestOrderNumbering(RentalTestBase):
    async def test_a_confirmed_order_gets_a_real_number(self):
        """The `Draft` placeholder must never survive into the unique column."""
        order, _ = await self._order()
        self.assertNotEqual(order.name, "Draft")
        self.assertTrue(order.name)

    async def test_order_numbers_are_unique(self):
        first, variant = await self._order()
        second, _ = await self._order(variant=variant)
        self.assertNotEqual(first.name, second.name)


class TestConfirmGuards(RentalTestBase):
    async def test_confirm_moves_to_confirmed(self):
        order, _ = await self._order()
        await order.action_confirm()
        self.assertEqual((await self._reload(order)).state, "Confirmed")

    async def test_cannot_confirm_without_lines(self):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_cannot_confirm_with_an_end_before_the_start(self):
        order, _ = await self._order(start=self.start, end=self.start - timedelta(hours=1))
        with self.assertRaises(UserError):
            await order.action_confirm()

    async def test_cannot_confirm_twice(self):
        order, _ = await self._order()
        await order.action_confirm()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_confirm()

    async def test_confirming_places_a_dated_hold_per_product_line(self):
        order, variant = await self._order(qty=2.0)
        await order.action_confirm()

        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual(len(holds), 1)
        self.assertEqual(holds[0].state, "Reserved")
        self.assertEqual(holds[0].quantity, 2.0)
        self.assertEqual(holds[0].product_variant_id, variant.id)
        self.assertEqual(holds[0].date_from, self.start)
        self.assertEqual(holds[0].date_to, self.end)

    async def test_overbooking_is_refused(self):
        """Two units owned, three asked for — the confirm must fail rather than
        promise a customer equipment that isn't there."""
        variant = await self._rentable(quantity=2.0)
        order, _ = await self._order(variant=variant, qty=3.0)
        with self.assertRaises(UserError):
            await order.action_confirm()
        self.assertEqual((await self._reload(order)).state, "Quote")

    async def test_a_second_order_over_the_same_window_is_refused(self):
        variant = await self._rentable(quantity=2.0)
        first, _ = await self._order(variant=variant, qty=2.0)
        await first.action_confirm()

        second, _ = await self._order(variant=variant, qty=1.0)
        with self.assertRaises(UserError):
            await second.action_confirm()

    async def test_a_non_overlapping_window_is_allowed(self):
        """The whole reason rental holds carry dates: the same unit can be booked
        back to back."""
        variant = await self._rentable(quantity=1.0)
        first, _ = await self._order(variant=variant, qty=1.0)
        await first.action_confirm()

        later = self.end + timedelta(days=1)
        second, _ = await self._order(
            variant=variant, qty=1.0, start=later, end=later + timedelta(days=2)
        )
        await second.action_confirm()
        self.assertEqual((await self._reload(second)).state, "Confirmed")


class TestPickupGuards(RentalTestBase):
    async def test_pickup_stamps_the_time_and_flips_the_holds(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()

        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up")
        self.assertIsNotNone(order.picked_up_at)
        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual({h.state for h in holds}, {"Picked Up"})

    async def test_cannot_pick_up_an_unconfirmed_order(self):
        order, _ = await self._order()
        with self.assertRaises(UserError):
            await order.action_pickup()

    async def test_deposit_may_be_required_before_handover(self):
        """With the setting on, uncollected deposit blocks the goods leaving."""
        # The rental toggles are global Params; the read goes through a
        # process-level cache, so drop it after writing.
        await set_param("rental_require_deposit", "true")
        params_cache.invalidate(self.env.db_name)

        variant = await self._rentable(deposit=100.0)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        order = await self._reload(order)
        self.assertGreater(order.deposit_total, 0)

        with self.assertRaises(UserError):
            await order.action_pickup()

    async def test_deposit_is_not_required_by_default(self):
        """Out of the box the setting is off — an uncollected deposit warns
        (via deposit_notice) but must not block operations."""
        variant = await self._rentable(deposit=100.0)
        order, _ = await self._order(variant=variant)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        self.assertEqual((await self._reload(order)).state, "Picked Up")


class TestReturnFlow(RentalTestBase):
    async def _picked_up(self, **kw):
        order, variant = await self._order(**kw)
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        return await self._reload(order), variant

    async def test_full_return_moves_to_returned_and_releases_holds(self):
        order, _ = await self._picked_up(qty=2.0)
        await self._return_all(order)

        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertIsNotNone(order.returned_at)
        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual({h.state for h in holds}, {"Returned"})

    async def test_partial_return_keeps_the_order_out(self):
        """Half the units back means the rental is still running — the state must
        not advance, or late-fee accrual stops on goods still in the field."""
        order, _ = await self._picked_up(qty=4.0)
        await self._return_all(order, qty=2.0)

        order = await self._reload(order)
        self.assertEqual(order.state, "Picked Up")
        line = await self._line(order)
        self.assertEqual(line.qty_returned, 2.0)

    async def test_returning_the_remainder_completes_it(self):
        order, _ = await self._picked_up(qty=4.0)
        await self._return_all(order, qty=2.0)
        await self._return_all(await self._reload(order), qty=2.0)

        order = await self._reload(order)
        self.assertEqual(order.state, "Returned")
        self.assertEqual((await self._line(order)).qty_returned, 4.0)

    async def test_cannot_return_more_than_is_out(self):
        order, _ = await self._picked_up(qty=2.0)
        with self.assertRaises(ValidationError):
            await self._return_all(order, qty=5.0)

    async def test_negative_return_is_refused(self):
        order, _ = await self._picked_up(qty=2.0)
        with self.assertRaises(ValidationError):
            await self._return_all(order, qty=-1.0)

    async def test_return_records_condition_and_damage(self):
        order, _ = await self._picked_up(qty=1.0)
        await self._return_all(order, condition="Damaged", damage=75.0)

        line = await self._line(order)
        self.assertEqual(line.return_condition, "Damaged")
        self.assertEqual(line.damage_charge, 75.0)

    async def test_cannot_return_an_order_that_is_not_out(self):
        order, _ = await self._order()
        await order.action_confirm()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_return()


class TestCancelAndReset(RentalTestBase):
    async def test_cancel_releases_the_holds(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_cancel()

        order = await self._reload(order)
        self.assertEqual(order.state, "Cancelled")
        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        self.assertEqual({h.state for h in holds}, {"Cancelled"})

    async def test_cancelled_units_become_available_again(self):
        variant = await self._rentable(quantity=1.0)
        first, _ = await self._order(variant=variant, qty=1.0)
        await first.action_confirm()
        await (await self._reload(first)).action_cancel()

        second, _ = await self._order(variant=variant, qty=1.0)
        await second.action_confirm()
        self.assertEqual((await self._reload(second)).state, "Confirmed")

    async def test_cannot_cancel_while_goods_are_out(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_cancel()

    async def test_cannot_cancel_a_returned_order(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        await self._return_all(await self._reload(order))
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_cancel()

    async def test_reset_to_draft_only_from_cancelled(self):
        order, _ = await self._order()
        await order.action_confirm()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_reset_draft()

        await (await self._reload(order)).action_cancel()
        await (await self._reload(order)).action_reset_draft()
        self.assertEqual((await self._reload(order)).state, "Quote")


class TestCompletionGuards(RentalTestBase):
    async def test_cannot_complete_before_invoicing(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        await self._return_all(await self._reload(order))

        order = await self._reload(order)
        self.assertNotEqual(order.invoice_status, "Fully Invoiced")
        with self.assertRaises(UserError):
            await order.action_mark_done()

    async def test_cannot_complete_while_goods_are_out(self):
        order, _ = await self._order()
        await order.action_confirm()
        await (await self._reload(order)).action_pickup()
        with self.assertRaises(UserError):
            await (await self._reload(order)).action_mark_done()


class TestLineValidation(RentalTestBase):
    async def test_a_non_rentable_product_cannot_be_rented(self):
        product = (await self.Product.create(name="Not For Hire", is_rentable=False))[0]
        variant = await self.ProductVariant.filter(product=product.id).first()
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        with self.assertRaises(ValidationError):
            await self.RentalOrderLine.create(
                order=order.id, display_type="Product",
                product_variant=variant.id, quantity=1.0, description="Not For Hire",
            )

    async def test_zero_quantity_is_refused(self):
        variant = await self._rentable()
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        with self.assertRaises(ValidationError):
            await self.RentalOrderLine.create(
                order=order.id, display_type="Product",
                product_variant=variant.id, quantity=0.0, description="Zero qty",
            )

    async def test_line_description_is_derived_on_the_programmatic_path(self):
        """An import/API caller that omits the description gets the product's name, as
        the form gives — it used to be refused, `description` being required and only
        the form's effect filling it."""
        variant = await self._rentable()
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        line = (await self.RentalOrderLine.create(
            order=order.id, display_type="Product",
            product_variant=variant.id, quantity=1.0,
        ))[0]
        line = await self.RentalOrderLine.filter(id=line.id).first()
        self.assertEqual(line.description, variant.display_name)

    async def test_line_is_priced_and_deposited_from_the_product_on_create(self):
        """The programmatic path (import/API/bridge) must snapshot the same
        figures the interactive form would."""
        variant = await self._rentable(daily=50.0, deposit=120.0)
        order, _ = await self._order(variant=variant, qty=2.0)
        line = await self._line(order)
        self.assertEqual(line.deposit_unit, 120.0)
        self.assertEqual(line.unit_price, 150.0, "3-day window at $50/day")


class TestDurationDisplay(RentalTestBase):
    async def test_duration_is_computed_from_the_window(self):
        order, _ = await self._order()
        order = await self._reload(order)
        self.assertEqual(order.duration_hours, 72.0)
        self.assertEqual(order.duration_display, "3 days")

    async def test_singular_day(self):
        order, _ = await self._order(start=self.start, end=self.start + timedelta(days=1))
        self.assertEqual((await self._reload(order)).duration_display, "1 day")

    async def test_mixed_days_and_hours(self):
        order, _ = await self._order(start=self.start, end=self.start + timedelta(days=2, hours=5))
        self.assertEqual((await self._reload(order)).duration_display, "2d 5h")

    async def test_sub_day_window_shows_hours(self):
        order, _ = await self._order(start=self.start, end=self.start + timedelta(hours=6))
        self.assertEqual((await self._reload(order)).duration_display, "6 hours")

    async def test_backwards_window_has_no_duration(self):
        order, _ = await self._order(start=self.start, end=self.start - timedelta(hours=2))
        order = await self._reload(order)
        self.assertEqual(order.duration_hours, 0.0)
        self.assertEqual(order.duration_display, "")


class TestDefaultRentalLength(RentalTestBase):
    """Default Rental Days was read by nothing: every new order ran one day."""

    async def test_a_new_rental_runs_for_the_default_rental_days(self):
        await set_param("rental_default_days", "5")
        params_cache.invalidate(self.env.db_name)
        order = (await self.RentalOrder.create(contact=self.contact.id, currency=self.currency.id))[0]
        self.assertEqual(order.rental_end - order.rental_start, timedelta(days=5))
