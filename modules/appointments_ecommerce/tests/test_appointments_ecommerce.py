# SPDX-License-Identifier: Apache-2.0
"""Paid bookings — the slot is held, not given away, until the money lands.

The sequence this add-on has to get exactly right:

  1. A paid booking is created **Draft** and holds its slot through the base
     double-booking guard, so nobody else can take it while the guest pays.
  2. It gets a SaleOrder with a taxed service line at the type's price.
  3. Payment confirms the order, which flips the appointment to Confirmed.
  4. If the guest never pays, the reaper cancels the booking and releases the
     slot — otherwise an abandoned checkout blocks that time forever.

Step 4 is the one that fails silently: no error, no complaint, just a calendar
that slowly fills with slots nobody booked and nobody can book.

Run with:
    ./fullfinity-server -c config.yaml test --module appointments_ecommerce
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase

from fullfinity.modules.appointments.tests.test_appointment_slots import SlotTestBase


class PaidBookingTestBase(SlotTestBase):
    async def _paid_type(self, price=120.0, **vals):
        vals.setdefault("name", "Paid Consultation")
        vals.setdefault("price", price)
        return await self._type(**vals)

    async def _booking(self, appt_type, start=None, state="Draft"):
        if start is None:
            start = (await self._slots(appt_type))[0]["start"]
        end = start + timedelta(minutes=appt_type.duration or 60)
        return (await self.Appointment.create(
            appointment_type=appt_type.id, staff=self.staff.id, customer=self.customer.id,
            customer_name="Paying Guest", customer_email="paying@example.com",
            start_time=start, end_time=end, state=state, company=self.company.id,
        ))[0]

    async def _reload(self, appt):
        return await self.Appointment.filter(id=appt.id).first()


class TestRequiresPayment(PaidBookingTestBase):
    async def test_a_priced_type_requires_payment(self):
        appt_type = await self._paid_type(price=120.0)
        appt = await self._booking(appt_type)
        self.assertTrue(await appt.requires_payment())

    async def test_a_free_type_does_not(self):
        appt_type = await self._paid_type(price=0.0)
        appt = await self._booking(appt_type)
        self.assertFalse(await appt.requires_payment())

    async def test_a_free_booking_confirms_immediately(self):
        """Installing the add-on must not push free services through a payment
        step they don't need."""
        appt_type = await self._paid_type(price=0.0)
        appt = await self._booking(appt_type)
        result = await appt.finalize_booking()

        self.assertEqual((await self._reload(appt)).state, "Confirmed")
        self.assertFalse(result.get("needs_payment"))


class TestServiceProduct(PaidBookingTestBase):
    async def test_a_service_product_is_created_on_demand(self):
        """No product to hand-maintain — charging works off the type's Price."""
        appt_type = await self._paid_type(price=99.0)
        product = await appt_type._ensure_product()

        self.assertIsNotNone(product.id)
        self.assertEqual(product.sale_price, 99.0)
        self.assertFalse(product.track_inventory, "a service holds no stock")
        self.assertTrue(product.sale_allowed)

    async def test_the_product_is_reused_not_duplicated(self):
        appt_type = await self._paid_type()
        first = await appt_type._ensure_product()
        fresh = await self.AppointmentType.filter(id=appt_type.id).first()
        second = await fresh._ensure_product()
        self.assertEqual(first.id, second.id)

    async def test_changing_the_price_resyncs_the_product(self):
        """Otherwise the type advertises one price and the invoice charges another."""
        appt_type = await self._paid_type(price=100.0)
        await appt_type._ensure_product()

        fresh = await self.AppointmentType.filter(id=appt_type.id).first()
        await fresh.update(price=150.0)
        fresh = await self.AppointmentType.filter(id=fresh.id).first()
        product = await fresh._ensure_product()

        self.assertEqual(product.sale_price, 150.0)


class TestOrderCreation(PaidBookingTestBase):
    async def test_a_paid_booking_gets_an_order_priced_from_the_type(self):
        appt_type = await self._paid_type(price=120.0)
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()

        self.assertEqual(order.state, "Quote")
        self.assertEqual(order.origin, "Appointment")

        SaleOrderLine = get_model("SaleOrderLine")
        lines = await SaleOrderLine.filter(order=order.id).all()
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0].unit_price, 120.0)
        self.assertEqual(lines[0].quantity, 1)

    async def test_the_order_is_linked_back_to_the_appointment(self):
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()

        appt = await self._reload(appt)
        self.assertEqual(appt.sale_order_id, order.id)
        self.assertIsNotNone(appt.sale_order_line_id)

    async def test_the_order_is_not_duplicated(self):
        """A guest who reloads the pay page must not accumulate orders."""
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        first = await appt._ensure_sale_order()
        second = await (await self._reload(appt))._ensure_sale_order()
        self.assertEqual(first.id, second.id)

    async def test_the_order_names_the_customer(self):
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()
        self.assertEqual(order.contact_id, self.customer.id)


class TestSlotIsHeldUntilPaid(PaidBookingTestBase):
    async def test_an_unpaid_booking_still_blocks_the_slot(self):
        """The whole point of creating it Draft: the guest is paying, and the
        slot must not be sold out from under them."""
        appt_type = await self._paid_type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]
        await self._booking(appt_type, start=start)

        hours = [s["start"] for s in await self._slots(appt_type)]
        self.assertNotIn(start, hours)

    async def test_paying_confirms_the_appointment(self):
        """Driven through the real seam: confirming the order is what the payment
        callback does, and it must flip the booking."""
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()

        await (await get_model("SaleOrder").filter(id=order.id).first()).action_confirm()

        self.assertEqual((await self._reload(appt)).state, "Confirmed")

    async def test_confirming_the_order_twice_does_not_disturb_the_booking(self):
        """The hook is idempotent — a re-fired payment callback must not reopen
        or duplicate anything."""
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()
        SaleOrder = get_model("SaleOrder")

        await (await SaleOrder.filter(id=order.id).first()).action_confirm()
        confirmed_on = (await self._reload(appt)).confirmed_on

        fresh = await SaleOrder.filter(id=order.id).first()
        await fresh._on_order_confirmed()

        appt = await self._reload(appt)
        self.assertEqual(appt.state, "Confirmed")
        self.assertEqual(appt.confirmed_on, confirmed_on)

    async def test_a_salesperson_without_appointments_access_can_confirm(self):
        """Confirming ANY order looks for held bookings, so a salesperson with no
        Appointments role was refused every confirm. The booking an order paid for is
        confirmed as part of the order, not as the salesperson."""
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()
        salesperson = await self.role_user("sales_user_group")
        await order.update(user=salesperson.id)

        async with self.act_as_role("sales_user_group"):
            await (await get_model("SaleOrder").filter(id=order.id).first()).action_confirm()

        self.assertEqual((await self._reload(appt)).state, "Confirmed")

    async def test_an_order_confirm_does_not_touch_a_cancelled_booking(self):
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()
        await (await self._reload(appt)).action_cancel()

        await (await get_model("SaleOrder").filter(id=order.id).first()).action_confirm()

        self.assertEqual((await self._reload(appt)).state, "Cancelled")


class TestUnpaidHoldReaper(PaidBookingTestBase):
    """Abandoned checkouts must give their slot back."""

    async def _hold_window(self, minutes):
        """Set the abandoned-checkout window. The reaper's cutoff is
        `now - hold_minutes`, so 0 makes everything already created stale and a
        large value makes everything recent.

        Set explicitly in every test: the value is read through a process-level
        cache that the per-test savepoint rollback does not reach, so a window
        left over from a previous test would carry into this one."""
        await set_param("appointments_hold_minutes", str(minutes))
        params_cache.invalidate(self.env.db_name)

    async def _expire_holds_now(self):
        await self._hold_window(0)

    async def test_a_stale_unpaid_booking_is_cancelled(self):
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        await appt._ensure_sale_order()
        await self._expire_holds_now()

        released = await self.Appointment.cron_release_unpaid_holds()
        await self.run_jobs()

        self.assertGreaterEqual(released, 1)
        appt = await self._reload(appt)
        self.assertEqual(appt.state, "Cancelled")
        self.assertEqual(appt.cancel_reason, "Payment not completed in time")

    async def test_the_released_slot_becomes_bookable_again(self):
        appt_type = await self._paid_type()
        slots = await self._slots(appt_type)
        start = slots[0]["start"]
        appt = await self._booking(appt_type, start=start)
        await appt._ensure_sale_order()
        await self._expire_holds_now()

        await self.Appointment.cron_release_unpaid_holds()
        await self.run_jobs()

        self.assertIn(start, [s["start"] for s in await self._slots(appt_type)])

    async def test_a_recent_unpaid_booking_is_left_alone(self):
        """Someone is still on the payment page — reaping them mid-checkout would
        take the slot away as they type their card number."""
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        await appt._ensure_sale_order()
        await self._hold_window(30)

        await self.Appointment.cron_release_unpaid_holds()
        await self.run_jobs()

        self.assertEqual((await self._reload(appt)).state, "Draft")

    async def test_a_paid_booking_is_never_reaped(self):
        appt_type = await self._paid_type()
        appt = await self._booking(appt_type)
        order = await appt._ensure_sale_order()
        await (await get_model("SaleOrder").filter(id=order.id).first()).action_confirm()
        await self._expire_holds_now()

        await self.Appointment.cron_release_unpaid_holds()
        await self.run_jobs()

        self.assertEqual((await self._reload(appt)).state, "Confirmed")

    async def test_a_free_booking_without_an_order_is_never_reaped(self):
        """The reaper is scoped to bookings that have an order; a manual-
        confirmation booking awaiting staff review must not be swept away."""
        appt_type = await self._paid_type(price=0.0, requires_confirmation=True)
        appt = await self._booking(appt_type)
        await self._expire_holds_now()

        await self.Appointment.cron_release_unpaid_holds()
        await self.run_jobs()

        self.assertEqual((await self._reload(appt)).state, "Draft")
