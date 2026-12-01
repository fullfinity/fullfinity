# SPDX-License-Identifier: Apache-2.0
"""The variant resolver: Product.get_or_create_variant materializes (or finds) the
sellable variant for a chosen attribute set — the single door every configurator path
funnels through. Covers the three create_variant modes, on-the-fly creation, dedup and
archived-variant reactivation."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestVariantResolver(TestCase):
    async def _setup(self, mode="Always"):
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")

        color = await ProductAttribute.create(name=f"Color-{mode}", default_create_variant=mode)
        red = await ProductAttributeValue.create(attribute=color, name="Red", price_extra=5.0)
        blue = await ProductAttributeValue.create(attribute=color, name="Blue")
        product = await Product.create(
            name=f"Tee-{mode}", track_inventory=False, sale_price=20.0, has_variants=True
        )
        await Line.create(product=product, attribute=color, value_ids=[["link", red.id], ["link", blue.id]])
        product = await Product.filter(id=product.id).first()
        return product, color, red, blue

    async def test_always_finds_existing_without_creating(self):
        product, color, red, blue = await self._setup("Always")
        ProductVariant = get_model("ProductVariant")
        # _sync_variants eagerly created Red + Blue (default archived).
        before = await ProductVariant.filter(product=product.id, active=True).count()
        self.assertEqual(before, 2)

        variant, vvals, nvals = await product.get_or_create_variant([red])
        self.assertEqual(frozenset(av.id for av in variant.attribute_values), frozenset([red.id]))
        self.assertEqual([v.id for v in nvals], [])
        # Found, not created.
        after = await ProductVariant.filter(product=product.id, active=True).count()
        self.assertEqual(after, 2)

    async def test_dynamic_creates_on_demand_then_dedups(self):
        product, color, red, blue = await self._setup("Dynamic")
        ProductVariant = get_model("ProductVariant")
        # Dynamic pre-creates nothing beyond the default.
        before = await ProductVariant.filter(product=product.id).count()

        variant, vvals, nvals = await product.get_or_create_variant([red])
        self.assertEqual(frozenset(av.id for av in variant.attribute_values), frozenset([red.id]))
        after = await ProductVariant.filter(product=product.id).count()
        self.assertEqual(after, before + 1)

        # Resolving the same combo again returns the SAME variant (no duplicate).
        variant2, _, _ = await product.get_or_create_variant([red])
        self.assertEqual(variant2.id, variant.id)
        self.assertEqual(await ProductVariant.filter(product=product.id).count(), before + 1)

    async def test_dynamic_does_not_consume_default_variant(self):
        """A Dynamic-only product keeps an active default (no-attribute) variant; the
        on-the-fly create must not fold into it (skip_variant_merge)."""
        product, color, red, blue = await self._setup("Dynamic")
        ProductVariant = get_model("ProductVariant")
        default = await ProductVariant.filter(product=product.id).first()
        self.assertEqual(list(default.attribute_values or []), [])

        variant, _, _ = await product.get_or_create_variant([red])
        self.assertNotEqual(variant.id, default.id)
        # Default is untouched (still has no attribute values).
        default = await ProductVariant.filter(id=default.id).prefetch_related("attribute_values").first()
        self.assertEqual(list(default.attribute_values or []), [])

    async def test_never_rides_on_line_not_variant(self):
        product, color, red, blue = await self._setup("Never")
        variant, vvals, nvals = await product.get_or_create_variant([red])
        # Never values don't define the variant — the default variant is returned.
        self.assertEqual(list(variant.attribute_values or []), [])
        self.assertEqual([v.id for v in vvals], [])
        self.assertEqual([v.id for v in nvals], [red.id])

    async def test_archived_variant_reactivated(self):
        product, color, red, blue = await self._setup("Dynamic")
        variant, _, _ = await product.get_or_create_variant([red])
        await variant.update(active=False)

        variant2, _, _ = await product.get_or_create_variant([red])
        self.assertEqual(variant2.id, variant.id)
        self.assertTrue(variant2.active)

    async def test_resurrects_archived_variant_never_duplicates(self):
        """An archived variant is brought back (same row: same id, SKU, history) when its
        combination becomes valid again — never replaced by a fresh duplicate. Uniqueness is
        enforced in code: the resolver looks the archived variant up by its indexed
        combination_signature and reactivates it instead of inserting a new row."""
        product, color, red, blue = await self._setup("Always")
        ProductVariant = get_model("ProductVariant")
        Line = get_model("ProductTemplateAttributeLine")

        red_variant = await ProductVariant.filter(product=product.id).prefetch_related("attribute_values").all()
        red_variant = next(v for v in red_variant if any(av.id == red.id for av in v.attribute_values))
        original_id, original_sku = red_variant.id, red_variant.default_code
        self.assertEqual(red_variant.combination_signature, str(red.id))

        # Remove Red → its variant is archived (not deleted).
        line = (await Line.filter(product=product.id).all())[0]
        await line.update(value_ids=[["set", [blue.id]]])
        red_variant = await ProductVariant.filter(id=original_id).include_archived().first()
        self.assertFalse(red_variant.active)

        # Re-add Red → the SAME archived variant is reactivated, not duplicated.
        await line.update(value_ids=[["set", [red.id, blue.id]]])
        red_again = (
            await ProductVariant.filter(product=product.id, active=True)
            .prefetch_related("attribute_values")
            .all()
        )
        red_again = [v for v in red_again if any(av.id == red.id for av in v.attribute_values)]
        self.assertEqual(len(red_again), 1)
        self.assertEqual(red_again[0].id, original_id)
        self.assertEqual(red_again[0].default_code, original_sku)

    async def test_large_combination_space_defers_eager_generation(self):
        """Above EAGER_VARIANT_LIMIT, 'Always' skips eager generation (no timeout-prone bulk
        write); the resolver still materializes a combination on demand — the lazy floor."""
        Product = get_model("Product")
        ProductAttribute = get_model("ProductAttribute")
        ProductAttributeValue = get_model("ProductAttributeValue")
        Line = get_model("ProductTemplateAttributeLine")
        ProductVariant = get_model("ProductVariant")

        color = await ProductAttribute.create(name="BigColor", default_create_variant="Always")
        vals = [await ProductAttributeValue.create(attribute=color, name=f"C{i}") for i in range(3)]
        product = await Product.create(name="BigTee", has_variants=True)

        original = Product.EAGER_VARIANT_LIMIT
        Product.EAGER_VARIANT_LIMIT = 2  # 3 combos > cap → defer
        try:
            await Line.create(product=product, attribute=color, value_ids=[["link", v.id] for v in vals])
            product = await Product.filter(id=product.id).first()

            # Nothing with attribute values was eagerly generated.
            variants = (
                await ProductVariant.filter(product=product.id)
                .include_archived()
                .prefetch_related("attribute_values")
                .all()
            )
            materialized = [v for v in variants if v.attribute_values]
            self.assertEqual(materialized, [])

            # Lazy floor: the resolver creates the specific combination on demand — variant
            # count goes up by exactly one and the new variant is active with the right combo.
            before = await ProductVariant.filter(product=product.id).include_archived().count()
            variant, _, _ = await product.get_or_create_variant([vals[0]])
            after = await ProductVariant.filter(product=product.id).include_archived().count()
            self.assertEqual(after, before + 1)
            self.assertTrue(variant.active)
            self.assertEqual(frozenset(av.id for av in variant.attribute_values), frozenset([vals[0].id]))
        finally:
            Product.EAGER_VARIANT_LIMIT = original
