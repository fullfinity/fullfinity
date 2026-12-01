# SPDX-License-Identifier: Apache-2.0
"""Cancelling an event settles the tickets sold for it.

An order of nothing but this event's tickets, paid online, is refunded through the provider;
any other paid order gets a To Do activity to refund it — the money is never left unaccounted.
Each attendee's cancellation email says which.
"""

import uuid
from datetime import timedelta
from unittest.mock import patch

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import utc_now


class TestCancelledEventRefunds(TestCase):
    async def _setup(self):
        begin = utc_now() + timedelta(days=10)
        self.organizer = (await get_model("User").create(
            name="Event Organiser", email=f"organiser-{uuid.uuid4().hex[:6]}@example.com",
        ))[0]
        event = (await get_model("Event").create([{
            "name": "Refundable Summit", "state": "Published", "mode": "On-site",
            "organizer": self.organizer.id,
            "date_begin": begin, "date_end": begin + timedelta(hours=8),
        }]))[0]
        ticket = (await get_model("EventTicket").create([{
            "event": event.id, "name": "Standard", "is_free": False, "price": 99.0,
        }]))[0]
        customer = await get_model("Contact").create(name="Ticket Buyer", email="buyer@example.com", is_customer=True)
        product = await get_model("Product").create(name="Summit Pass", track_inventory=False, sale_price=99.0)
        await product.update(event=event.id, event_ticket=ticket.id)
        variant = await get_model("ProductVariant").filter(product=product.id).first()
        return event, customer, variant

    async def _buy(self, customer, variant, quantity=1, extra=None):
        order = await get_model("SaleOrder").create(contact=customer)
        SaleOrderLine = get_model("SaleOrderLine")
        await SaleOrderLine.create(
            order=order, display_type="Product", description="Summit Pass",
            product_variant=variant, quantity=quantity, unit_price=99.0,
        )
        if extra:
            await SaleOrderLine.create(
                order=order, display_type="Product", description=extra.name,
                product_variant=await get_model("ProductVariant").filter(product=extra.id).first(),
                quantity=1, unit_price=25.0,
            )
        await order.action_confirm()
        return await get_model("SaleOrder").filter(id=order.id).first()

    async def _capture(self, order):
        integration = await get_model("Integration").create(
            name="Test Gateway", integration_category="Online Payment", provides=await get_model("Integration").provides_commands("payments"), enabled=True,
        )
        return (await get_model("PaymentTransaction").create([{
            "integration": integration.id, "document_model": "SaleOrder", "document_id": order.id,
            "amount": order.total, "currency": order.currency_id, "company": order.company_id,
            "contact": order.contact_id, "state": "Captured",
        }]))[0]

    async def _cancel_mail(self, reg):
        mails = await get_model("Message").filter(model="Registration", document=reg.id).all()
        return [m for m in mails if "Cancelled" in (m.name or "")]

    async def test_a_ticket_only_order_paid_online_is_refunded(self):
        event, customer, variant = await self._setup()
        order = await self._buy(customer, variant, quantity=2)
        txn = await self._capture(order)
        refunded = []

        async def refund(self_, amount=None):
            refunded.append(self_.id)

        with patch.object(get_model("PaymentTransaction"), "action_refund", new=refund):
            result = await event.action_cancel()

        self.assertEqual(refunded, [txn.id])
        regs = await get_model("Registration").filter(sale_order=order.id).all()
        self.assertEqual({reg.state for reg in regs}, {"Cancelled"})
        self.assertIn("refunded in full", (await self._cancel_mail(regs[0]))[0].content)
        self.assertEqual(await get_model("Activity").filter(model="SaleOrder", record=order.id).count(), 0)
        self.assertIn("2", result["message"])

    async def test_a_mixed_order_gets_a_refund_activity(self):
        event, customer, variant = await self._setup()
        mug = await get_model("Product").create(name="Summit Mug", track_inventory=False, sale_price=25.0)
        order = await self._buy(customer, variant, extra=mug)
        await self._capture(order)
        refunded = []

        async def refund(self_, amount=None):
            refunded.append(self_.id)

        with patch.object(get_model("PaymentTransaction"), "action_refund", new=refund):
            result = await event.action_cancel()

        self.assertEqual(refunded, [], "an order that also bought a mug is not refunded whole")
        activities = await get_model("Activity").filter(model="SaleOrder", record=order.id).all()
        self.assertEqual(len(activities), 1)
        self.assertIn("Refundable Summit", activities[0].name)
        self.assertEqual(activities[0].assigned_to_id, self.organizer.id,
                         "an order with no salesperson goes to the event's organiser")
        reg = await get_model("Registration").filter(sale_order=order.id).first()
        self.assertIn("will be refunded", (await self._cancel_mail(reg))[0].content)
        self.assertEqual(result["color"], "orange")

    async def test_an_unpaid_online_order_is_left_to_a_person(self):
        event, customer, variant = await self._setup()
        order = await self._buy(customer, variant)
        await event.action_cancel()
        self.assertEqual(await get_model("Activity").filter(model="SaleOrder", record=order.id).count(), 1)
