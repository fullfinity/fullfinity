# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationEcommerce(Model):
    """
    Extends Configuration with the genuinely global/company-level ecommerce settings.

    Per-storefront settings (products per page, guest checkout, pricelist, currency,
    review moderation, abandoned-cart recovery, …) live directly on each ``Website``
    record and are edited on the Website form's "Shop" tab — see ``WebsiteEcommerce``.
    Only settings that are NOT per-website belong here — currently just the global stock
    policy.

    A storefront's legal terms are deliberately NOT here. They are per-WEBSITE (two brands
    on one install must be able to differ), and they already have a better home: a Terms
    page built in the page builder, linked from the footer's ``terms_link`` setting. A
    company-wide blob of text on this model could be neither.
    """

    __inherit__ = "Configuration"

    # Stock management — a global policy applied to product-variant availability,
    # read at runtime via Configuration.get_config (product variants aren't
    # website-scoped, so this can't live on Website).
    ecommerce_stock_management = Boolean(
        default=False,
        description="Stock Management",
        hint="Prevent ordering when a variant has no available stock",
        groups=["ecommerce_manager_group"],
    )
