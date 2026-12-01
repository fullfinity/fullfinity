# SPDX-License-Identifier: Apache-2.0
"""Link a sellable Product to an event ticket, so buying it registers the buyer.

A ticket product is an ordinary service product (``track_inventory=False``,
``sale_allowed=True``); ticket tiers can be product variants. The link lives here
on the bridge because base ``events`` has no ``product`` dependency.
"""

from fullfinity.engine.base import *


class ProductEvents(Model):
    __inherit__ = "Product"

    is_event_ticket = Boolean(
        default=False,
        description="Event Ticket",
        hint="This product sells admission to an event — pick which event and ticket in the Event tab.",
    )
    event = ManyToOne(
        "Event", related_name="products", on_delete="SET NULL",
        description="Event",
    )
    event_ticket = ManyToOne(
        "EventTicket", related_name="products", on_delete="SET NULL",
        description="Grants Ticket",
        hint="Confirming an order for this product registers the customer for this ticket.",
        filter="Q(event=event)",
    )


class ProductVariantEvents(Model):
    """The event/ticket link, editable from the variant form.

    Ticket tiers are often variants of one ticket product, so this is the form a user opens
    from an order line. Writable related_field — the link belongs to the product.
    """

    __inherit__ = "ProductVariant"

    is_event_ticket = Boolean(
        default=False,
        description="Event Ticket",
        hint="This product sells admission to an event. Shared by every variant.",
        related_field="product__is_event_ticket",
        store=False,
        readonly=False,
    )
    event = ManyToOne(
        "Event", related_name="product_variants", on_delete="SET NULL",
        description="Event",
        hint="Shared by every variant of this product.",
        related_field="product__event",
        store=False,
        readonly=False,
    )
    event_ticket = ManyToOne(
        "EventTicket", related_name="product_variants", on_delete="SET NULL",
        description="Grants Ticket",
        hint="Confirming an order for this product registers the customer for this ticket. "
             "Shared by every variant.",
        related_field="product__event_ticket",
        store=False,
        readonly=False,
        filter="Q(event=event)",
    )
