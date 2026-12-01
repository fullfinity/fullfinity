# SPDX-License-Identifier: Apache-2.0
"""Register the buyer when an order for a ticket-linked product is confirmed.

Hooks the sales ``_on_order_confirmed`` seam (the same one promotions/inventory
use) so no confirmation code is patched. Registration is idempotent and
quantity-aware: a line for N tickets creates N registrations, and re-confirming
(or the hook re-firing) reconciles against what already exists for that line —
it never double-books. Every seat still goes through ``Event.reserve_seats``, so
a sold-out event blocks the purchase-driven path too.
"""

from fullfinity.engine.base import *


class SaleOrderEvents(Model):
    __inherit__ = "SaleOrder"

    async def _on_order_confirmed(self):
        await super()._on_order_confirmed()
        # Elevated: registering the seats an order paid for is the order's own business: whoever confirms it
        # — a salesperson with no Events role, or the shopper at checkout — need not be able to
        # read tickets or registrations for it to happen. Seat limits still apply (reserve_seats).
        with elevate():
            await self._create_event_registrations()

    async def _create_event_registrations(self):
        await self.fetch_related("lines", "contact")
        if not self.contact:
            return
        Registration = get_model("Registration")
        Event = get_model("Event")
        EventTicket = get_model("EventTicket")

        for line in (self.lines or []):
            await line.fetch_related("product_variant", "product_variant__product")
            product = line.product_variant.product if line.product_variant else None
            if not product or not product.event_ticket_id:
                continue

            ticket = await EventTicket.filter(id=product.event_ticket_id).first()
            if ticket is None:
                continue
            event_id = product.event_id or ticket.event_id
            if not event_id:
                continue

            needed = int(line.quantity)
            # Idempotency: reconcile against seats already created for THIS line.
            existing = await Registration.filter(sale_order_line=line.id).count()
            event = await Event.filter(id=event_id).first()
            if event is None:
                continue

            for _ in range(max(0, needed - existing)):
                await event.reserve_seats(1, ticket)   # capacity guard
                await Registration.create([{
                    "event": event_id,
                    "ticket": ticket.id,
                    "attendee": self.contact.id,
                    "state": "Confirmed",
                    "source": "Purchased",
                    "sale_order": self.id,
                    "sale_order_line": line.id,
                }])
