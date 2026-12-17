# SPDX-License-Identifier: Apache-2.0
"""The variants toggle lives on the product module's Configuration now."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, UserError


class TestProductConfiguration(TestCase):
    async def test_variants_toggle_relocated_to_product(self):
        Configuration = get_model("Configuration")

        # The toggle now lives in the product module's config...
        self.assertIn("product_use_variants", Configuration._fields)
        # ...and the old inventory-owned name is gone.
        self.assertNotIn("inventory_use_variants", Configuration._fields)

        # It is a global (Params-backed) boolean, not company-scoped.
        field = Configuration._fields["product_use_variants"]
        self.assertFalse(getattr(field, "company_scoped", False))

    async def test_variants_toggle_defaults_off(self):
        # Off unless a company turns it on (the demo data does, for its variant products).
        field = get_model("Configuration")._fields["product_use_variants"]
        self.assertIs(field.default, False)


class TestVariantsCannotBeTurnedOffUnderLiveVariants(TestCase):
    """Turning variants off hides every variant picker and column, so it is refused while a
    product still has more than one variant — those variants would go on driving orders and
    stock with nothing left on screen to manage them."""

    async def _set_variants(self, on):
        await (await get_model("Configuration").new({"product_use_variants": on})).action_save()

    async def _two_variant_product(self):
        product = (await get_model("Product").create(name="Two Finish Shelf", sale_allowed=True))[0]
        await get_model("ProductVariant").create(
            product=product.id, default_code="SHELF-OAK", ctx={"skip_variant_merge": True}
        )
        return product

    async def test_refused_while_a_product_has_two_variants(self):
        await self._set_variants(True)
        await self._two_variant_product()
        with self.assertRaises(UserError):
            await self._set_variants(False)
        self.assertTrue(await get_model("Configuration").get_config("product_use_variants"))

    async def test_counts_the_product_until_its_extra_variant_is_archived(self):
        Configuration = get_model("Configuration")
        conf = await Configuration.new({})
        before = await conf._products_with_several_variants()
        product = await self._two_variant_product()
        self.assertEqual(await conf._products_with_several_variants(), before + 1)
        extra = await get_model("ProductVariant").filter(
            product=product.id, default_code="SHELF-OAK"
        ).first()
        await extra.update(active=False)
        self.assertEqual(await conf._products_with_several_variants(), before)

    async def test_saving_with_variants_left_on_is_not_refused(self):
        await self._set_variants(True)
        await self._two_variant_product()
        await self._set_variants(True)
