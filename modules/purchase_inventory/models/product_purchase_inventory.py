from fullfinity.engine.base import *


async def _default_supply_routes(instance=None):
    """Default new products to the Buy route so they're procurable out of the box.

    Module-level (not a bound method) on purpose: the ORM evaluates field
    defaults from two paths — create (`get_default`, real instance) and UI
    prefill (`default_get`, passes ``None``). A ``self``-bound lambda would blow
    up on the ``None`` path and the chip would silently not appear on the form.
    Ignoring the arg makes both paths agree.

    Resolved by *meaning*, not a fixed id: the first active "Buy supply route" — a
    product-applicable Supply route with a Buy step, by (sequence, id). The seeded
    `buy_route` is normally the only one, so it's picked; archive/delete it and stand up
    your own Buy route and that's picked instead. No identifier pin needed: "Buy" now
    unambiguously means buy-to-stock (sale_purchase's dropship route uses the distinct
    "Dropship" action, so it never matches here), so a normal product can never default
    to dropship.
    """
    Route = get_model("Route")
    buy = (
        await Route.filter(
            route_type="Supply",
            applies_to_product=True,
            active=True,
            steps__action__eq="Buy",
        )
        .order_by("sequence ASC", "id ASC")
        .first()
    )
    # Command notation: ["L", id] links the existing route. The engine persists
    # this on create and resolves it to a chip for the new-product form.
    return [["L", buy.id]] if buy else []


class ProductPurchaseInventory(Model):
    """Attach a Buy default to the product's supply ``routes`` (purchase-specific,
    hence this purchase<->inventory bridge module).

    Re-declares the ``routes`` M2M whose canonical side is ``Route.products`` in
    inventory. The ORM's reverse-relationship setup creates the reverse accessor
    only when the name is absent, so declaring this explicit forward field
    replaces the auto-generated reverse — same junction (``FkProductRoute``), no
    new column — and simply carries the default. ``related_name="products"``
    matches the existing ``Route.products`` forward field, so no duplicate is
    created on either side.
    """

    __inherit__ = "Product"

    routes = ManyToMany(
        "Route",
        through="FkProductRoute",
        related_name="products",
        description="Supply Method",
        default=_default_supply_routes,
    )
