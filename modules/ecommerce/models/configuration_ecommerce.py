from fullfinity.engine.base import *


class ConfigurationEcommerce(Model):
    """
    Extends Configuration with ecommerce-related settings.
    Global and company-scoped defaults for the online store.
    """

    __inherit__ = "Configuration"

    # Product defaults
    ecommerce_default_pricelist = ManyToOne(
        "Pricelist",
        related_name="config_ecommerce_pricelist",
        description="Default Ecommerce Pricelist",
        hint="Default pricelist for new ecommerce websites",
        company_scoped=True,
        on_delete="SET NULL",
    )

    # Checkout settings
    ecommerce_guest_checkout = Boolean(
        default=True,
        description="Guest Checkout",
        hint="Allow customers to checkout without creating an account (default for new websites)",
    )
    ecommerce_terms_conditions = Text(
        description="Ecommerce Terms & Conditions",
        hint="Shown during checkout and on order confirmation",
        company_scoped=True,
    )

    # Cart recovery
    ecommerce_abandoned_cart_recovery = Boolean(
        default=False,
        description="Abandoned Cart Recovery",
        hint="Enable abandoned cart recovery emails (default for new websites)",
    )
    ecommerce_abandoned_cart_delay = Integer(
        default=60,
        description="Abandoned Cart Delay (minutes)",
        hint="Minutes before an inactive cart is considered abandoned",
    )

    # Reviews
    ecommerce_review_moderation = Boolean(
        default=True,
        description="Review Moderation",
        hint="Require approval before reviews are published (default for new websites)",
    )

    # Stock management
    ecommerce_stock_management = Boolean(
        default=False,
        description="Stock Management",
        hint="Prevent ordering when a variant has no available stock",
    )

    # Catalog
    ecommerce_products_per_page = Integer(
        default=12,
        description="Products Per Page",
        hint="Default number of products shown per page",
    )
