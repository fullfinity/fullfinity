# SPDX-License-Identifier: Apache-2.0
"""Bridge: the online store refuses to sell stock it does not have.

Base ecommerce is stock-agnostic (it also sells digital goods), so
`check_cart_availability` permits everything. This bridge overrides it once
inventory is installed. Three rules compose, and each has a way of being wrong
in a direction that costs money:

  * **The store must opt in.** With stock management off, the gate stays open —
    turning it on by accident would stop a digital-goods shop from selling
    anything at all.
  * **Pre-order bypasses the gate**, and the policy read must be the *effective*
    one: blank on a variant means "inherit the product's", and reading the raw
    column treats that as a deliberate "no", silently blocking pre-orders the
    merchant did enable on the product.
  * **Out of stock and low stock say different things.** "Only 3 left" is a sale;
    "out of stock" is not.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce_inventory
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.middleware import set_param
from fullfinity.engine.ormcache import params_cache
from fullfinity.engine.testing import TestCase


class EcommerceInventoryTestBase(TestCase):
    async def setUp(self):
        self.Product = get_model("Product")
        self.ProductVariant = get_model("ProductVariant")
        self.StockLevel = get_model("StockLevel")
        self.Warehouse = get_model("Warehouse")

        self.warehouse = await self.Warehouse.filter().order_by("sequence ASC").first()
        if self.warehouse:
            await self.warehouse.fetch_related("location_stock")

    async def _stock_management(self, on):
        await set_param("ecommerce_stock_management", "true" if on else "false")
        params_cache.invalidate(self.env.db_name)

    async def _variant(self, name="Shop Widget", stock=0, **product_vals):
        product_vals.setdefault("track_inventory", True)
        product_vals.setdefault("sale_allowed", True)
        product = (await self.Product.create(name=name, **product_vals))[0]
        variant = await self.ProductVariant.filter(product=product.id).first()
        if stock and self.warehouse and self.warehouse.location_stock:
            await self.StockLevel.update_quantity(
                product_variant=variant, location=self.warehouse.location_stock,
                quantity_change=stock,
            )
        fresh = await self.ProductVariant.filter(id=variant.id).first()
        await fresh.compute_stock_quantities()
        return fresh


class TestStockGateOptIn(EcommerceInventoryTestBase):
    async def test_the_gate_is_open_when_stock_management_is_off(self):
        """A digital-goods shop must keep selling."""
        await self._stock_management(False)
        variant = await self._variant(stock=0)
        self.assertIsNone(await variant.check_cart_availability(99))

    async def test_the_gate_closes_when_stock_management_is_on(self):
        await self._stock_management(True)
        variant = await self._variant(stock=0)
        self.assertIsNotNone(await variant.check_cart_availability(1))


class TestAvailabilityMessages(EcommerceInventoryTestBase):
    async def setUp(self):
        await super().setUp()
        await self._stock_management(True)

    async def test_ordering_within_stock_is_allowed(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._variant(stock=10)
        self.assertIsNone(await variant.check_cart_availability(10))

    async def test_ordering_more_than_stock_reports_what_is_left(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        variant = await self._variant(stock=3)
        message = await variant.check_cart_availability(5)
        self.assertIn("3", message or "", "the shopper should be told how many are left")

    async def test_zero_stock_says_out_of_stock(self):
        """Distinct from "only N left" — one is a sale, the other is not."""
        await self._stock_management(True)
        variant = await self._variant(stock=0)
        message = await variant.check_cart_availability(1)
        self.assertIn("out of stock", (message or "").lower())


class TestPreorderBypass(EcommerceInventoryTestBase):
    async def setUp(self):
        await super().setUp()
        await self._stock_management(True)

    async def test_a_preorder_product_sells_with_no_stock(self):
        variant = await self._variant(stock=0, allow_preorder=True)
        self.assertIsNone(await variant.check_cart_availability(5))

    async def test_a_variant_inherits_the_products_preorder_policy(self):
        """The regression the effective-policy read exists to prevent: the policy
        is set on the PRODUCT, and the gate must resolve it rather than reading
        only the variant — otherwise pre-orders the merchant enabled are blocked."""
        variant = await self._variant(stock=0, allow_preorder=True)
        self.assertTrue(await variant._resolve_allow_preorder())
        self.assertIsNone(
            await variant.check_cart_availability(1),
            "the product's pre-order policy must still apply",
        )

    async def test_a_variant_can_widen_the_policy(self):
        variant = await self._variant(stock=0, allow_preorder=False)
        await variant.update(allow_preorder=True)
        fresh = await self.ProductVariant.filter(id=variant.id).first()
        self.assertIsNone(await fresh.check_cart_availability(1))

    async def test_no_preorder_anywhere_still_blocks(self):
        variant = await self._variant(stock=0, allow_preorder=False)
        self.assertIsNotNone(await variant.check_cart_availability(1))


class TestShopStockDisplay(EcommerceInventoryTestBase):
    async def test_no_quantity_is_shown_when_stock_management_is_off(self):
        await self._stock_management(False)
        variant = await self._variant(stock=7)
        self.assertIsNone(await variant.get_shop_stock())

    async def test_the_on_hand_quantity_is_shown(self):
        if not self.warehouse or not self.warehouse.location_stock:
            self.skipTest("no warehouse/stock-location fixture")
        await self._stock_management(True)
        variant = await self._variant(stock=7)
        self.assertEqual(await variant.get_shop_stock(), 7)

    async def test_an_unstocked_product_displays_zero_not_none(self):
        """The storefront distinguishes "no quantity tracked" (None, hides the
        badge) from "none in stock" (0, shows Out of Stock)."""
        await self._stock_management(True)
        variant = await self._variant(stock=0)
        self.assertEqual(await variant.get_shop_stock(), 0)
