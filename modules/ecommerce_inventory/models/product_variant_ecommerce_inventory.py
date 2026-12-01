# SPDX-License-Identifier: Apache-2.0
from fullfinity.engine.base import *


class ProductVariantEcommerceInventory(Model):
    """Bridge: enforce inventory availability at add-to-cart for the online store.

    Active only when both ecommerce and inventory (via sale_inventory) are
    installed, so `qty_available` always exists here — no field guards needed.
    Overrides the permissive base-ecommerce `check_cart_availability` hook.

    Stock is decremented at order confirmation by sale_inventory (which creates
    the delivery); this hook only prevents adding more than is on hand up front.
    """

    __inherit__ = "ProductVariant"

    async def check_cart_availability(self, requested_qty):
        # Pre-order items bypass the stock gate. Read the EFFECTIVE policy, never the raw
        # column: blank on a variant means "inherit the product's", and reading the column
        # treated it as a deliberate "no".
        if await self._resolve_allow_preorder():
            return None
        # Only enforce when the store opts into stock management.
        Configuration = get_model("Configuration")
        stock_management = await Configuration.get_config("ecommerce_stock_management") or False
        if not stock_management:
            return None
        available = self.qty_available
        if requested_qty > available:
            if available <= 0:
                return "This product is out of stock."
            return f"Only {int(available)} left in stock."
        return None

    async def get_shop_stock(self):
        """Storefront stock for display — only when the store opts into stock
        management. qty_available always exists here (inventory is installed),
        so no field guard is needed."""
        Configuration = get_model("Configuration")
        stock_management = await Configuration.get_config("ecommerce_stock_management") or False
        if not stock_management:
            return None
        await self.compute_stock_quantities()
        return max(0, int(self.qty_available))
