# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductPromotions(Model):
    """Marks a product as a gift card so confirming an order that sells it
    mints one GiftCard per unit (see SaleOrderPromotions._generate_gift_cards)."""

    __inherit__ = "Product"

    is_gift_card = Boolean(default=False, description="Is Gift Card")


class ProductVariantPromotions(Model):
    """The gift-card flag, editable from the variant form — the form a sales order line
    reaches. Writable related_field: the flag belongs to the product, so every variant of it
    moves together."""

    __inherit__ = "ProductVariant"

    is_gift_card = Boolean(
        default=False,
        description="Is Gift Card",
        hint="Selling this mints one gift card per unit. Shared by every variant.",
        related_field="product__is_gift_card",
        store=False,
        readonly=False,
    )
