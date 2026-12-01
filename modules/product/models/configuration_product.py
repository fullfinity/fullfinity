# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ConfigurationProduct(Model):
    """Product Configuration — extends base Configuration with catalog feature flags.

    Variants are a catalog feature, so the toggle lives with the product module
    (which owns Product/ProductVariant) rather than inventory. Stored in Params
    (global), like the other feature flags.
    """

    __inherit__ = "Configuration"

    product_use_variants = Boolean(
        default=False,
        description="Use Product Variants",
        hint="Enable product variants with different attributes (size, color, etc.)",
    )
