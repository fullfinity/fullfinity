# SPDX-License-Identifier: Apache-2.0
"""Dated availability — the piece the quantity-only stock system cannot express.

A `StockReservation` holds a unit indefinitely; a `RentalReservation` holds it
for a window, and availability nets only the holds whose window *overlaps* the
one being asked about. Getting the overlap predicate wrong fails in one of two
expensive directions: too strict and you refuse bookings for equipment that is
sitting idle, too loose and you double-book a camera that is already out.

The predicate is half-open — two windows overlap iff each starts before the
other ends — so back-to-back rentals (one ends exactly when the next begins) do
NOT overlap. These tests pin that boundary explicitly.

Run with:
    ./fullfinity-server -c config.yaml test --module rental -k test_rental_availability
"""

from datetime import datetime, timedelta

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestReservationOverlap(TestCase):
    async def setUp(self):
        self.RentalReservation = get_model("RentalReservation")
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")

        product = (await self.Product.create(name="Availability Camera", is_rentable=True))[0]
        self.variant = await self.ProductVariant.filter(product=product.id).first()
        await self.variant.update(rental_quantity=5.0)
        self.variant = await self.ProductVariant.filter(id=self.variant.id).first()

        self.base = datetime(2026, 5, 10, 9, 0, 0)

    async def _hold(self, qty, day_from, day_to, state="Reserved"):
        return (await self.RentalReservation.create(
            product_variant=self.variant.id,
            quantity=qty,
            date_from=self.base + timedelta(days=day_from),
            date_to=self.base + timedelta(days=day_to),
            state=state,
        ))[0]

    async def _reserved(self, day_from, day_to, **kw):
        return await self.RentalReservation.reserved_quantity(
            self.variant,
            self.base + timedelta(days=day_from),
            self.base + timedelta(days=day_to),
            **kw,
        )

    async def _available(self, day_from, day_to, **kw):
        return await self.RentalReservation.available_quantity(
            self.variant,
            self.base + timedelta(days=day_from),
            self.base + timedelta(days=day_to),
            **kw,
        )

    async def test_nothing_booked_means_everything_is_available(self):
        self.assertEqual(await self._available(0, 3), 5.0)

    async def test_a_fully_overlapping_hold_is_netted(self):
        await self._hold(2, 0, 5)
        self.assertEqual(await self._reserved(1, 3), 2.0)
        self.assertEqual(await self._available(1, 3), 3.0)

    async def test_a_partially_overlapping_hold_still_counts_in_full(self):
        """A unit committed for any part of the window is not rentable for the
        whole of it — partial overlap consumes the whole quantity."""
        await self._hold(2, 4, 8)
        self.assertEqual(await self._reserved(0, 5), 2.0)

    async def test_a_hold_entirely_before_the_window_is_ignored(self):
        await self._hold(2, 0, 2)
        self.assertEqual(await self._reserved(5, 8), 0.0)
        self.assertEqual(await self._available(5, 8), 5.0)

    async def test_a_hold_entirely_after_the_window_is_ignored(self):
        await self._hold(2, 10, 12)
        self.assertEqual(await self._reserved(0, 3), 0.0)

    async def test_back_to_back_windows_do_not_overlap(self):
        """The whole point of dated holds: a unit returned at noon can go out
        again at noon. Touching endpoints must not collide."""
        await self._hold(5, 0, 3)
        self.assertEqual(await self._reserved(3, 6), 0.0)
        self.assertEqual(await self._available(3, 6), 5.0)

    async def test_a_window_ending_exactly_when_a_hold_starts_does_not_overlap(self):
        await self._hold(5, 3, 6)
        self.assertEqual(await self._reserved(0, 3), 0.0)

    async def test_one_hour_of_overlap_is_still_an_overlap(self):
        await self._hold(5, 0, 3)
        reserved = await self.RentalReservation.reserved_quantity(
            self.variant,
            self.base + timedelta(days=3) - timedelta(hours=1),
            self.base + timedelta(days=6),
        )
        self.assertEqual(reserved, 5.0)

    async def test_multiple_overlapping_holds_accumulate(self):
        await self._hold(1, 0, 5)
        await self._hold(2, 1, 4)
        self.assertEqual(await self._reserved(2, 3), 3.0)
        self.assertEqual(await self._available(2, 3), 2.0)

    async def test_picked_up_units_still_occupy_availability(self):
        """Goods physically out are as unavailable as goods merely promised."""
        await self._hold(3, 0, 5, state="Picked Up")
        self.assertEqual(await self._reserved(1, 3), 3.0)

    async def test_returned_and_cancelled_holds_free_the_units(self):
        await self._hold(2, 0, 5, state="Returned")
        await self._hold(2, 0, 5, state="Cancelled")
        self.assertEqual(await self._reserved(1, 3), 0.0)
        self.assertEqual(await self._available(1, 3), 5.0)

    async def test_availability_can_go_negative_when_overbooked(self):
        """The number is reported honestly rather than clamped at zero — the
        confirm guard is what refuses, and it needs the real deficit."""
        await self._hold(7, 0, 5)
        self.assertEqual(await self._available(1, 3), -2.0)

    async def test_total_rentable_comes_from_the_variant(self):
        total = await self.RentalReservation.get_total_rentable(self.variant)
        self.assertEqual(total, 5.0)

    async def test_total_rentable_accepts_an_id(self):
        total = await self.RentalReservation.get_total_rentable(self.variant.id)
        self.assertEqual(total, 5.0)

    async def test_unknown_variant_has_no_rentable_units(self):
        self.assertEqual(await self.RentalReservation.get_total_rentable(-1), 0.0)


class TestExcludeOrderAndRelease(TestCase):
    async def setUp(self):
        self.RentalReservation = get_model("RentalReservation")
        self.RentalOrder = get_model("RentalOrder")
        self.RentalOrderLine = get_model("RentalOrderLine")
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")
        self.Contact = get_model("Contact")
        self.Currency = get_model("Currency")

        self.currency = await self.Currency.filter(name="USD").first() or await self.Currency.filter().first()
        self.contact = (await self.Contact.create(name="Availability Customer"))[0]
        product = (await self.Product.create(name="Excluded Camera", is_rentable=True))[0]
        self.variant = await self.ProductVariant.filter(product=product.id).first()
        await self.variant.update(rental_quantity=4.0)
        self.variant = await self.ProductVariant.filter(id=self.variant.id).first()

        self.start = datetime(2026, 7, 1, 9, 0, 0)
        self.end = self.start + timedelta(days=3)

    async def _order_with_hold(self, qty):
        order = (await self.RentalOrder.create(
            contact=self.contact.id, currency=self.currency.id,
            rental_start=self.start, rental_end=self.end,
        ))[0]
        await self.RentalReservation.create(
            product_variant=self.variant.id, quantity=qty,
            date_from=self.start, date_to=self.end,
            state="Reserved", rental_order=order.id,
        )
        return order

    async def test_excluding_an_order_drops_its_own_holds(self):
        """Re-checking an order must not count that order's existing holds
        against itself, or editing a confirmed rental becomes impossible."""
        order = await self._order_with_hold(3.0)

        self.assertEqual(
            await self.RentalReservation.available_quantity(
                self.variant, self.start, self.end
            ),
            1.0,
        )
        self.assertEqual(
            await self.RentalReservation.available_quantity(
                self.variant, self.start, self.end, exclude_order=order
            ),
            4.0,
        )

    async def test_exclude_order_accepts_an_id(self):
        order = await self._order_with_hold(3.0)
        self.assertEqual(
            await self.RentalReservation.available_quantity(
                self.variant, self.start, self.end, exclude_order=order.id
            ),
            4.0,
        )

    async def test_release_cancels_only_occupying_holds(self):
        order = await self._order_with_hold(2.0)
        returned = (await self.RentalReservation.create(
            product_variant=self.variant.id, quantity=1.0,
            date_from=self.start, date_to=self.end,
            state="Returned", rental_order=order.id,
        ))[0]

        await self.RentalReservation.release_for_order(order.id)

        holds = await self.RentalReservation.filter(rental_order=order.id).all()
        by_id = {h.id: h.state for h in holds}
        self.assertEqual(
            by_id[returned.id], "Returned",
            "a returned hold is history and must not be rewritten to Cancelled",
        )
        self.assertEqual(
            [s for i, s in by_id.items() if i != returned.id], ["Cancelled"]
        )

    async def test_release_frees_the_units(self):
        order = await self._order_with_hold(4.0)
        self.assertEqual(
            await self.RentalReservation.available_quantity(self.variant, self.start, self.end),
            0.0,
        )
        await self.RentalReservation.release_for_order(order)
        self.assertEqual(
            await self.RentalReservation.available_quantity(self.variant, self.start, self.end),
            4.0,
        )


class TestUnitsForRentOnTheProduct(TestCase):
    """A product with no variants never shows its variant form, so its Units for Rent has to be
    answerable on the product itself — it used to exist only on the variant, so such a product
    had nowhere to say how many it owns and every confirm was refused for lack of units."""

    async def test_setting_it_on_the_product_reaches_the_variant(self):
        product = (await get_model("Product").create(name="Units Test Drill", is_rentable=True))[0]
        await product.update(rental_quantity=6.0)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        self.assertEqual(variant.rental_quantity, 6.0)

    async def test_setting_it_on_the_variant_shows_on_the_product(self):
        product = (await get_model("Product").create(name="Units Test Saw", is_rentable=True))[0]
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        await variant.update(rental_quantity=4.0)
        product = await get_model("Product").filter(id=product.id).first()
        self.assertEqual(product.rental_quantity, 4.0)
