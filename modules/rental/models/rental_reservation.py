# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *
from fullfinity.engine.context import env_ctx


class RentalReservation(Model):
    """A dated hold on rentable units for one line's rental window.

    This is the piece the platform's stock system does not provide: the built-in
    StockReservation is quantity-only and holds a unit indefinitely, so it can't
    express "this camera is out May 1–7 and free again May 8." A RentalReservation
    carries the ``date_from``/``date_to`` window, and availability is computed by
    netting only the reservations whose window *overlaps* the requested one — so
    the same unit can be booked back-to-back across non-overlapping periods.
    """

    _verbose_name = "Rental Reservation"
    _name_field = "product_variant"
    _order_by = ["date_from ASC", "id ASC"]
    # A system-kept availability hold: the rental order creates it and moves every state
    # (pickup, return, cancel), and the ORDER carries the freeze. Nothing locks here.
    _controlled_edits = []

    product_variant = ManyToOne(
        "ProductVariant",
        related_name="rental_reservations",
        required=True,
        description="Product",
        on_delete="CASCADE",
    )
    quantity = Float(
        default=1.0,
        required=True,
        description="Quantity",
        precision="uom__rounding",
        suffix_field="uom",
    )
    date_from = Datetime(
        required=True,
        description="From",
    )
    # Blank for an open-ended rental: the units are held from `date_from` on, until the
    # customer gives a return date or brings them back.
    date_to = Datetime(
        description="To",
        hint="Blank while an open-ended rental has no return date — the units are held until "
        "they come back.",
    )
    # Reserved/Picked Up both occupy stock (the unit is committed or physically
    # out). Returned/Cancelled free it, so they never count against availability.
    state = Selection(
        choices=["Reserved", "Picked Up", "Returned", "Cancelled"],
        default="Reserved",
        description="Status",
    )
    rental_order = ManyToOne(
        "RentalOrder",
        related_name="reservations",
        description="Rental Order",
        on_delete="CASCADE",
    )
    rental_line = ManyToOne(
        "RentalOrderLine",
        related_name="reservations",
        description="Rental Line",
        on_delete="CASCADE",
    )
    company = ManyToOne(
        "Company",
        related_name="rental_reservations",
        description="Company",
        on_delete="CASCADE",
        default=lambda self: get_user_company(self),
    )
    # Unit the quantities on this record are measured in — derived from the product so
    # an amount is never shown as a bare number in a unit the reader has to guess.
    uom = ManyToOne(
        "UoM",
        related_name="rental_reservations",
        description="Unit of Measure",
        related_field="product_variant__uom",
        store=False,
        on_delete="SET NULL",
    )

    # States that still occupy a unit's availability.
    OCCUPYING_STATES = ("Reserved", "Picked Up")

    # =========================================================================
    # AVAILABILITY ENGINE
    # =========================================================================

    async def get_total_rentable(cls, product_variant, company=None):
        """Total units of `product_variant` the business can rent out at once.

        The base rental app answers from the variant's own ``rental_quantity``.
        The rental_inventory bridge overrides this to read real warehouse
        on-hand, so availability nets rental bookings against physical stock.
        """
        if isinstance(product_variant, int):
            ProductVariant = get_model("ProductVariant")
            product_variant = await ProductVariant.filter(id=product_variant).first()
        if not product_variant:
            return 0.0
        return product_variant.rental_quantity

    async def reserved_quantity(cls, product_variant, date_from, date_to, company=None, exclude_order=None):
        """Units of `product_variant` already committed by rentals whose window
        overlaps [date_from, date_to). Two windows overlap iff each starts before
        the other ends — and a window with no end (an open-ended hold, or a `date_to`
        of None asked for) never ends."""
        variant_id = product_variant.id if not isinstance(product_variant, int) else product_variant
        q = (
            Q(product_variant=variant_id)
            & Q(state__in=list(cls.OCCUPYING_STATES))
            & (Q(date_to__gt=date_from) | Q(date_to__isnull=True))
        )
        if date_to is not None:
            q = q & Q(date_from__lt=date_to)
        if company is not None:
            company_id = company.id if not isinstance(company, int) else company
            q = q & Q(company=company_id)
        if exclude_order is not None:
            order_id = exclude_order.id if not isinstance(exclude_order, int) else exclude_order
            q = q & ~Q(rental_order=order_id)
        reservations = await cls.filter(q).all()
        return sum(r.quantity for r in reservations)

    async def available_quantity(cls, product_variant, date_from, date_to, company=None, exclude_order=None):
        """How many units of `product_variant` are free to rent for the whole
        window [date_from, date_to): total rentable minus everything already
        booked over any overlapping window. `exclude_order` drops one order's own
        holds from the tally (so re-checking an order doesn't fight itself)."""
        total = await cls.get_total_rentable(product_variant, company=company)
        reserved = await cls.reserved_quantity(
            product_variant, date_from, date_to, company=company, exclude_order=exclude_order
        )
        return total - reserved

    async def release_returned(cls, rental_order, came_back, at):
        """Free the units that just came back (``came_back`` {rental line id: units}) from
        ``at`` on: each line's live hold is cut down by them, and what they occupied until now
        is kept as a Returned hold for the record. Without it a unit returned early stayed
        booked to the end of the window — for ever, on an open-ended rental."""
        order_id = rental_order.id if not isinstance(rental_order, int) else rental_order
        for line_id, qty in came_back.items():
            left = qty
            holds = await cls.filter(
                rental_order=order_id, rental_line=line_id, state__in=list(cls.OCCUPYING_STATES)
            ).order_by("id ASC").all()
            for hold in holds:
                if left <= 1e-9:
                    break
                take = min(hold.quantity, left)
                left -= take
                if take >= hold.quantity - 1e-9:
                    await hold.update(state="Returned", date_to=max(at, hold.date_from))
                    continue
                await hold.update(quantity=hold.quantity - take)
                await cls.create(
                    product_variant=hold.product_variant_id,
                    quantity=take,
                    date_from=hold.date_from,
                    date_to=max(at, hold.date_from),
                    state="Returned",
                    rental_order=order_id,
                    rental_line=line_id,
                    company=hold.company_id,
                )

    async def release_for_order(cls, rental_order, states=None):
        """Cancel this order's occupying reservations (on cancel). Returned holds
        are left as historical record."""
        order_id = rental_order.id if not isinstance(rental_order, int) else rental_order
        q = Q(rental_order=order_id) & Q(state__in=list(states or cls.OCCUPYING_STATES))
        holds = await cls.filter(q).all()
        if holds:
            await cls.update(holds, state="Cancelled")
