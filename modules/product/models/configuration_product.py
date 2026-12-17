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

    async def action_save(self):
        # Switching variants off hides every variant picker and column, so it is refused
        # while products still sell more than one variant: those variants would keep
        # driving orders and stock with no screen left to see or manage them.
        if not self.product_use_variants and await self.get_config("product_use_variants"):
            products = await self._products_with_several_variants()
            if products:
                raise UserError(t_plural(
                    "{count} product still has more than one variant. Archive its extra "
                    "variants before turning off Use Product Variants.",
                    "{count} products still have more than one variant. Archive their extra "
                    "variants before turning off Use Product Variants.",
                    count=products,
                ))
        return await super().action_save()

    async def _products_with_several_variants(self):
        """How many active products have more than one active variant."""
        rows = await (
            get_model("ProductVariant").filter(active=True, product__active=True)
            .order_by()
            .annotate(n=Count())
            .group_by("product__id")
            .all()
        )
        return sum(1 for row in rows if (row.get("n") or 0) > 1)
