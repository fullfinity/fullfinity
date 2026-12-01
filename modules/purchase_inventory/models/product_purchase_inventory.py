# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


async def _default_supply_routes(instance=None):
    """Default new products to the Buy route so they're procurable out of the box.

    Resolved by *meaning*, not a fixed id — see `Product.resolve_supply_route`. The
    seeded `buy_route` is normally the only Buy route, so it's picked; archive it and
    stand up your own and that's picked instead. "Buy" unambiguously means buy-to-stock
    (sale_purchase's dropship route uses the distinct "Dropship" action, so it never
    matches here), so a normal product can never default to dropship.

    This covers products created from here on. Products that predate this bridge's
    install never ran it — `post_install` backfills those.
    """
    buy = await get_model("Product").resolve_supply_route("Buy")
    # Command notation: ["link", id] links the existing route. The engine persists
    # this on create and resolves it to a chip for the new-product form.
    return [["link", buy.id]] if buy else []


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

    # purchase_inventory can fulfil procure-on-demand via a Buy route, so it
    # contributes the "On Demand" procurement mode (base ships only "To Stock").
    _selection_add = {"procurement_trigger": ["On Demand", "To Order"]}
    # A product left On Demand once nothing can procure on demand is a product with no way
    # to be supplied at all, so these fall back to the base mode rather than blank: "To Stock"
    # is what an inventory-only install can actually honour, and it is the field's own default.
    _selection_ondelete = {"procurement_trigger": {"On Demand": "To Stock", "To Order": "To Stock"}}

    routes = ManyToMany(
        "Route",
        through="FkProductRoute",
        related_name="products",
        description="Supply Method",
        default=_default_supply_routes,
    )


class ProductVariantPurchaseInventory(Model):
    """Mirror the "On Demand" procurement mode onto the variant's related field."""

    __inherit__ = "ProductVariant"

    _selection_add = {"procurement_trigger": ["On Demand", "To Order"]}
    # A product left On Demand once nothing can procure on demand is a product with no way
    # to be supplied at all, so these fall back to the base mode rather than blank: "To Stock"
    # is what an inventory-only install can actually honour, and it is the field's own default.
    _selection_ondelete = {"procurement_trigger": {"On Demand": "To Stock", "To Order": "To Stock"}}
