from fullfinity.engine.base import *


class WebsiteEcommerce(Model):
    """Extends Website with ecommerce settings."""

    __inherit__ = "Website"

    shop_enabled = Boolean(
        default=True,
        description="Shop Enabled",
    )
    shop_pricelist = ManyToOne(
        "Pricelist",
        related_name="ecommerce_websites",
        description="Default Shop Pricelist",
        on_delete="SET NULL",
    )
    shop_currency = ManyToOne(
        "Currency",
        related_name="ecommerce_websites",
        description="Shop Currency",
        on_delete="SET NULL",
    )
    products_per_page = Integer(
        default=12,
        description="Products Per Page",
    )
    show_product_ratings = Boolean(
        default=True,
        description="Show Product Ratings",
    )
    review_moderation = Boolean(
        default=True,
        description="Moderate Reviews",
        hint="Reviews require approval before being published",
    )
    guest_checkout = Boolean(
        default=True,
        description="Allow Guest Checkout",
        hint="Allow customers to checkout without creating an account",
    )
    auto_review_publish = Boolean(
        default=False,
        description="Auto-Publish Reviews",
        hint="Automatically publish reviews without moderation",
    )
    abandoned_cart_delay = Integer(
        default=60,
        description="Abandoned Cart Delay (minutes)",
        hint="Minutes of inactivity before cart is considered abandoned",
    )
    abandoned_cart_recovery = Boolean(
        default=False,
        description="Enable Abandoned Cart Recovery Emails",
    )
