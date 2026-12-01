# SPDX-License-Identifier: Apache-2.0
"""Confirming an order for a ticket-linked product registers the buyer."""

from datetime import datetime, timedelta

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.utils import utc_now


class TestPurchaseRegistration(TestCase):
    async def _setup(self, seats_max=0):
        Event = get_model("Event")
        EventTicket = get_model("EventTicket")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        begin = utc_now() + timedelta(days=10)
        event = (await Event.create([{
            "name": "Sellable Summit", "state": "Published", "mode": "On-site",
            "date_begin": begin, "date_end": begin + timedelta(hours=8),
            "seats_limited": bool(seats_max), "seats_max": seats_max,
        }]))[0]
        ticket = (await EventTicket.create([{
            "event": event.id, "name": "Standard", "is_free": False, "price": 99.0,
        }]))[0]
        customer = await Contact.create(name="Buyer Co", is_customer=True)
        product = await Product.create(name="Summit Ticket", track_inventory=False, sale_price=99.0)
        await product.update(event=event.id, event_ticket=ticket.id)
        variant = await ProductVariant.filter(product=product.id).first()
        return event, ticket, customer, variant

    async def _buy(self, customer, variant, quantity):
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        order = await SaleOrder.create(contact=customer)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Summit Ticket",
            product_variant=variant, quantity=quantity, unit_price=99.0,
        )
        await order.action_confirm()
        return order

    async def test_confirm_registers_buyer_per_quantity(self):
        Registration = get_model("Registration")
        event, ticket, customer, variant = await self._setup()

        await self._buy(customer, variant, quantity=3)

        regs = await Registration.filter(event=event.id, attendee=customer.id).all()
        self.assertEqual(len(regs), 3)
        self.assertTrue(all(r.state == "Confirmed" for r in regs))
        self.assertTrue(all(r.source == "Purchased" for r in regs))

    async def test_registration_is_idempotent(self):
        Registration = get_model("Registration")
        SaleOrder = get_model("SaleOrder")
        event, ticket, customer, variant = await self._setup()

        order = await self._buy(customer, variant, quantity=2)
        # Re-fire the confirm hook — must not double-book.
        await order._on_order_confirmed()

        regs = await Registration.filter(sale_order=order.id).all()
        self.assertEqual(len(regs), 2)

    async def test_non_ticket_product_does_not_register(self):
        Registration = get_model("Registration")
        Contact = get_model("Contact")
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        customer = await Contact.create(name="Plain Buyer", is_customer=True)
        product = await Product.create(name="Just a Widget", track_inventory=False, sale_price=10.0)
        variant = await ProductVariant.filter(product=product.id).first()

        await self._buy(customer, variant, quantity=1)

        self.assertEqual(await Registration.filter(attendee=customer.id).count(), 0)

    async def test_events_added_to_website_nav(self):
        # ecommerce pulls in `website`, so events' post_install nav hook should
        # have surfaced /events in every website's menu.
        WebsiteMenuItem = get_model("WebsiteMenuItem")
        items = await WebsiteMenuItem.filter(url="/events").all()
        self.assertTrue(items, "post_install should add an 'Events' nav item")
        self.assertTrue(all(i.label == "Events" for i in items))

    async def test_sold_out_event_blocks_purchase(self):
        from fullfinity.engine.exceptions import UserError
        event, ticket, customer, variant = await self._setup(seats_max=1)

        # First buyer takes the only seat.
        await self._buy(customer, variant, quantity=1)
        # A second seat on the same event must be refused.
        with self.assertRaises(UserError):
            await self._buy(customer, variant, quantity=1)

    async def test_a_salesperson_without_events_access_can_confirm_a_ticket_order(self):
        """The seats an order paid for are registered as part of confirming it, not as the
        salesperson — who may hold no Events role at all."""
        Registration = get_model("Registration")
        SaleOrder = get_model("SaleOrder")
        SaleOrderLine = get_model("SaleOrderLine")
        event, ticket, customer, variant = await self._setup()
        salesperson = await self.role_user("sales_user_group")
        order = await SaleOrder.create(contact=customer, user=salesperson.id)
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Summit Ticket",
            product_variant=variant, quantity=2, unit_price=99.0,
        )

        async with self.act_as_role("sales_user_group"):
            await (await SaleOrder.filter(id=order.id).first()).action_confirm()

        self.assertEqual(await Registration.filter(event=event.id, attendee=customer.id).count(), 2)
