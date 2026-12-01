# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *

from .event import SEAT_HOLDING_STATES


class EventTicket(Model):
    """A ticket tier for an event (e.g. "Early Bird", "VIP", "Free").

    Deliberately holds no reference to ``Product`` — the base app has no sales
    dependency. The ``events_ecommerce`` bridge links a sellable ``Product`` to a
    ticket, so paid tickets flow through the ordinary cart/checkout/payment path;
    ``price`` here is a display/default only.
    """

    _verbose_name = "Event Ticket"
    _name_field = "name"
    _order_by = ["sequence ASC", "id ASC"]

    event = ManyToOne("Event", related_name="tickets", on_delete="CASCADE", required=True, description="Event")
    name = Char(max_length=255, required=True, description="Ticket")
    description = Text(description="Description")

    is_free = Boolean(default=True, description="Free")
    price = Monetary(
        default=0.0,
        description="Price",
        hint="Reference price; the actual charge comes from the linked product.",
        currency_field="currency",
    )
    # Currency the ticket price is quoted in — the event's company's.
    currency = ManyToOne(
        "Currency",
        related_name="event_tickets_currency",
        description="Currency",
        related_field="event__company__currency",
        store=False,
        on_delete="SET NULL",
    )

    seats_max = Integer(default=0, description="Seats", hint="Cap on this tier. 0 means only the event limit applies.")
    sale_start = Datetime(description="Sales Open")
    sale_end = Datetime(description="Sales Close")
    sequence = Integer(default=10, description="Sequence")

    registrations = OneToMany(related_model="Registration", related_name="ticket", description="Registrations")

    seats_reserved = Integer(
        default=0, aggregate=Count("registrations", filter=Q(state__in=SEAT_HOLDING_STATES)),
        store=True, description="Reserved",
    )
    registration_count = Integer(
        default=0, aggregate=Count("registrations"), store=True, description="Registrations"
    )
    seats_available = Integer(default=0, calculate="_compute_ticket_seats_available", store=True, description="Available")

    def is_on_sale(self, now=None) -> bool:
        """Whether the ticket can be had right now — inside its sale window, if it has one.
        The one answer both the public page (which tickets to offer) and the register
        endpoint (which tickets to honour) use."""
        now = now or utc_now()
        return (not self.sale_start or self.sale_start <= now) and (
            not self.sale_end or self.sale_end >= now
        )

    async def public_buy_url(self):
        """Where the public page sends a buyer of this (paid) ticket.

        None in the base app — free tickets register inline and there is no store.
        The ``events_ecommerce`` bridge overrides this to return the backing
        product's shop page so paid tiers use the ordinary checkout/payment flow.
        """
        return None

    @Model.calculate("seats_reserved", "seats_max")
    async def _compute_ticket_seats_available(self):
        for ticket in self:
            if ticket.seats_max:
                ticket.seats_available = max(0, ticket.seats_max - ticket.seats_reserved)
            else:
                ticket.seats_available = 0
