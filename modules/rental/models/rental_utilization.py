# SPDX-License-Identifier: Apache-2.0
from datetime import datetime, timezone

from fullfinity.engine.base import *
from fullfinity.engine.action_builder import get_action
from fullfinity.engine.context import env_ctx
from fullfinity.engine.periods import compared
from fullfinity.engine.utils import round_float

# A hold counts as time on rent once it is committed and until the unit is back: Reserved
# (the unit is promised to a customer and cannot go to anyone else), Picked Up (it is out)
# and Returned (it was out). A Cancelled hold never occupied anything.
_COUNTED_STATES = ("Reserved", "Picked Up", "Returned")


def _naive_utc(moment):
    """A Datetime in the shape the ORM stores — naive UTC — so windows compare directly."""
    if moment is not None and moment.tzinfo is not None:
        moment = moment.astimezone(timezone.utc).replace(tzinfo=None)
    return moment


def _occupied_window(hold, now):
    """[start, end) a reservation actually kept its unit.

    The booked window is the plan; what happened replaces it once it is known. A unit
    picked up early or returned late was out for longer than it was booked, and an overdue
    rental is still out now. A hold that has not been picked up occupies its booked window,
    because availability refuses the unit to anyone else for that time."""
    order = hold.rental_order
    picked_up_at = order.picked_up_at if order else None
    # An open-ended hold has no end: it runs past any window it is clipped to.
    booked_to = hold.date_to or datetime.max
    if hold.state == "Reserved":
        return hold.date_from, booked_to
    start = picked_up_at or hold.date_from
    if hold.state == "Picked Up":
        return start, max(booked_to, now)
    # A returned hold ends when its units came back: each return cuts its hold to that moment
    # (`RentalReservation.release_returned`), so the earlier of the hold's end and the order's
    # final return is when this hold's units were back.
    ends = [end for end in (hold.date_to, order.returned_at if order else None) if end]
    return start, min(ends) if ends else now


class RentalUtilization(Model):
    """How much of the time each rentable product was on rent — a transient report.

    For the chosen period (up to now), a product's utilization is the unit-time it spent on
    rent divided by the unit-time it was available: its units for rent multiplied by the
    length of the period. Time on rent comes from the product's reservations, clipped to the
    period (see `_occupied_window`). Units for rent are the figure availability itself uses
    (`RentalReservation.get_total_rentable`, which the inventory bridge answers from stock),
    so the report and the booking check never disagree about how many units there are."""

    _verbose_name = "Rental Utilization"
    _transient = True
    _compared_figures = ("utilization",)
    _default_period = "Last 30 Days"

    product_category = ManyToOne(
        "ProductCategory",
        related_name="rental_utilizations",
        description="Product Category",
        store=False,
        on_delete="SET NULL",
        hint="Only products in this category and the categories under it.",
    )

    utilization = Float(
        description="Utilization",
        store=False,
        hint="Share of the time your units for rent were on rent in the period.",
    )
    units_for_rent = Float(description="Units for Rent", store=False)
    unit_days_on_rent = Float(
        description="Unit-Days on Rent",
        store=False,
        hint="Days on rent added up over every unit: two units out for three days are six unit-days.",
    )
    idle_products = Integer(
        description="Idle Products",
        store=False,
        hint="Products with units for rent that were not on rent at all in the period.",
    )

    by_product = JSON(description="By Product", store=False)
    by_category = JSON(description="By Category", store=False)

    async def _default_get(cls, context=None):
        defaults = await super()._default_get(context)
        defaults.update(await cls._compute(defaults.get("period") or cls._default_period, defaults.get("product_category")))
        return defaults

    @Model.ui_effect("period", "product_category")
    async def on_filters_change(self):
        figures = await self._compute(self.period or self._default_period, self.product_category)
        for key, value in figures.items():
            setattr(self, key, value)

    async def _variants(cls, category):
        """The rentable products the report covers, with what availability counts as owned."""
        ProductVariant = get_model("ProductVariant")
        RentalReservation = get_model("RentalReservation")
        q = Q(product__is_rentable=True)
        if category:
            # The category and every category under it, by its tree path.
            if isinstance(category, int):
                category = await get_model("ProductCategory").filter(id=category).first()
            q &= Q(product__category__parent_path__startswith=category.parent_path) if category else Q(id=-1)
        variants = await ProductVariant.filter(q).prefetch_related("product", "product__category").all()
        for variant in variants:
            await variant.get_display_name()  # the name with its attribute values
        # Owned units for the company being reported on: one company when exactly one is
        # selected, the fleet of every selected one otherwise.
        selected = env_ctx.get().active_company_ids
        company = next(iter(selected)) if len(selected) == 1 else None
        return [(v, await RentalReservation.get_total_rentable(v, company=company)) for v in variants]

    async def _unit_seconds_on_rent(cls, variant_ids, start, end, now):
        """{variant id: unit-seconds on rent within [start, end)}."""
        if not variant_ids:
            return {}
        RentalReservation = get_model("RentalReservation")
        # Narrow in SQL to holds that could touch the window; the exact window is decided per
        # hold below, because it depends on when the order was picked up and returned.
        holds = await (
            RentalReservation.filter(
                Q(product_variant__in=variant_ids)
                & Q(state__in=list(_COUNTED_STATES))
                & (Q(date_from__lt=end) | Q(rental_order__picked_up_at__lt=end))
                & (Q(state="Picked Up") | Q(date_to__gt=start) | Q(date_to__isnull=True)
                   | Q(rental_order__returned_at__gt=start))
            )
            .prefetch_related("rental_order")
            .all()
        )
        totals = {}
        for hold in holds:
            held_from, held_to = _occupied_window(hold, now)
            seconds = (min(held_to, end) - max(held_from, start)).total_seconds()
            if seconds > 0:
                totals[hold.product_variant_id] = totals.get(hold.product_variant_id, 0.0) + seconds * hold.quantity
        return totals

    async def _compute(cls, period_name, category=None):
        now = utc_now()
        variants = await cls._variants(category)
        ids = [v.id for v, _units in variants]
        current = {}

        async def figures(window):
            start = _naive_utc(await company_day_start(window.start))
            end = min(_naive_utc(await company_day_start(window.end)), now)
            span = max((end - start).total_seconds(), 0.0)
            on_rent = await cls._unit_seconds_on_rent(ids, start, end, now)
            current.setdefault("span", span)
            current.setdefault("on_rent", on_rent)
            capacity = sum(units for _v, units in variants if units > 0) * span
            used = sum(on_rent.get(v.id, 0.0) for v, units in variants if units > 0)
            # Percent, 0-100, as the Card and list widgets format it.
            return {"utilization": round_float(min(used / capacity, 1.0) * 100, 1) if capacity else 0.0}

        # The current window runs first, so `current` holds its span and time on rent.
        result = await compared(period_name, figures)
        span, on_rent = current["span"], current["on_rent"]

        def share(seconds, units):
            # Percent of the period, 0-100, like the headline figure. A product with time on
            # rent but no units for rent cannot have a share — its units were never set.
            if units <= 0 or span <= 0:
                return 0.0
            return round_float(min(seconds / (units * span), 1.0) * 100, 1)

        rows, categories = [], {}
        for variant, units in variants:
            seconds = on_rent.get(variant.id, 0.0)
            rows.append({
                "id": variant.id,
                "product": variant.display_name or variant.name,
                "units": units,
                "unit_days": round_float(seconds / 86400, 1),
                "utilization": share(seconds, units),
            })
            product_category = variant.product.category if variant.product else None
            key = product_category.id if product_category else 0
            bucket = categories.setdefault(key, {
                "id": key,
                "category": product_category.complete_name if product_category else t("No Category"),
                "units": 0.0,
                "seconds": 0.0,
                "measured": 0.0,
            })
            bucket["units"] += units
            bucket["seconds"] += seconds
            if units > 0:
                bucket["measured"] += seconds
        rows.sort(key=lambda r: (-r["utilization"], -r["unit_days"], r["product"]))

        by_category = [
            {
                "id": c["id"],
                "category": c["category"],
                "units": c["units"],
                "unit_days": round_float(c["seconds"] / 86400, 1),
                "utilization": share(c["measured"], c["units"]),
            }
            for c in categories.values()
        ]
        by_category.sort(key=lambda r: (-r["utilization"], r["category"]))

        result.update({
            "units_for_rent": sum(units for _v, units in variants if units > 0),
            "unit_days_on_rent": round_float(sum(on_rent.values()) / 86400, 1),
            "idle_products": sum(1 for v, units in variants if units > 0 and not on_rent.get(v.id)),
            "by_product": rows,
            "by_category": by_category,
        })
        return result

    async def action_open_product(self, item_id=None, **kwargs):
        """Open the product behind a row of the By Product list."""
        if not item_id:
            raise UserError("No product specified.")
        variant = await get_model("ProductVariant").filter(id=item_id).first()
        if not variant:
            raise MissingError("This product no longer exists.")
        return await get_action(identifier="rentable_products_action", model="Product", record_id=variant.product_id)

    async def action_open_category(self, item_id=None, **kwargs):
        """Open the rentable products of a row of the By Category list (0 = no category)."""
        if item_id:
            return await get_action(
                identifier="rentable_products_action",
                global_filter=f"Q(is_rentable=True) & Q(category={int(item_id)})",
            )
        return await get_action(
            identifier="rentable_products_action",
            global_filter="Q(is_rentable=True) & Q(category__isnull=True)",
        )
