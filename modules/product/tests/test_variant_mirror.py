# SPDX-License-Identifier: Apache-2.0
"""The default variant mirrors its template's shared fields.

Product and ProductVariant both carry a handful of independent stored columns
(default_code, barcode, image, …). The set of columns the default variant seeds
from its template is computed from field metadata — `Product._mirrored_variant_fields`
— not a hand-maintained list, so a custom field added to both models mirrors with
no code change. These tests pin that behaviour (the reported gap was `barcode` never
reaching the default variant) and the metadata-driven contract that keeps it honest.
"""

import uuid

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestVariantMirror(TestCase):
    async def test_default_variant_inherits_barcode(self):
        """Creating a template with a barcode seeds it onto the default variant —
        previously only default_code and image were copied, so barcode was dropped."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")

        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(
            name=f"Barcoded {sfx}", default_code=f"BC-{sfx}", barcode=f"EAN-{sfx}"
        )
        variant = await ProductVariant.filter(product=product.id).first()

        self.assertEqual(variant.default_code, f"BC-{sfx}")
        self.assertEqual(variant.barcode, f"EAN-{sfx}")

    async def test_mirror_set_is_metadata_driven(self):
        """The mirror set is the intersection of independent stored columns on both
        models — it includes the shared identity fields and excludes related-field
        reads, relation collections, and variant-only columns."""
        Product = get_model("Product")
        mirror = set(Product._mirrored_variant_fields())

        # Independent stored columns present on both models — must mirror.
        self.assertIn("default_code", mirror)
        self.assertIn("barcode", mirror)
        self.assertIn("image", mirror)

        # `name` is a related_field on the variant (reads through to the template),
        # so there is nothing to copy — it must NOT be in the set.
        self.assertNotIn("name", mirror)
        # Related-field columns auto-reflect the template; never copied.
        self.assertNotIn("category", mirror)
        self.assertNotIn("sale_price", mirror)
        # Variant-only columns have no template counterpart, so they are never mirrored. `cost`
        # is deliberately NOT named `cost_price` precisely so it stays variant-only (an
        # independent per-variant override), and `average_cost` is maintained per variant.
        self.assertNotIn("cost", mirror)
        self.assertNotIn("average_cost", mirror)
        # `weight` is variant-only in the base product model, but the inventory module adds it to
        # the TEMPLATE too — then it's a shared independent column that DOES mirror. Assert the
        # actual rule (mirrored iff both models declare it) so this holds with or without inventory.
        ProductVariant = get_model("ProductVariant")
        weight_shared = "weight" in Product._fields and "weight" in ProductVariant._fields
        self.assertEqual("weight" in mirror, weight_shared)
        # The variant's own FK back to the template and the pk are excluded.
        self.assertNotIn("product", mirror)
        self.assertNotIn("id", mirror)

    async def test_single_variant_template_edit_syncs_down(self):
        """Editing a shared field on the template flows to the sole variant (no drift)."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Sync {sfx}", default_code=f"DC-{sfx}")
        await product.update(default_code=f"DC2-{sfx}")
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertEqual(variant.default_code, f"DC2-{sfx}")

    async def test_single_variant_variant_edit_syncs_up(self):
        """Editing a shared field on the sole variant flows back to the template."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Sync {sfx}", default_code=f"DC-{sfx}")
        variant = await ProductVariant.filter(product=product.id).first()
        await variant.update(default_code=f"DC3-{sfx}")
        template = await Product.filter(id=product.id).first()
        self.assertEqual(template.default_code, f"DC3-{sfx}")

    async def test_single_variant_cost_pair_syncs_both_ways(self):
        """cost (variant) and cost_price (template) stay linked for a single-variant product."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Cost {sfx}", cost_price=10.0)
        # template cost_price -> variant cost
        await product.update(cost_price=25.0)
        variant = await ProductVariant.filter(product=product.id).first()
        self.assertEqual(float(variant.cost or 0), 25.0)
        # variant cost -> template cost_price
        await variant.update(cost=40.0)
        template = await Product.filter(id=product.id).first()
        self.assertEqual(float(template.cost_price or 0), 40.0)

    async def test_multi_variant_does_not_sync_to_template(self):
        """A product with more than one variant keeps per-variant values — no sync up."""
        Product = get_model("Product")
        ProductVariant = get_model("ProductVariant")
        sfx = uuid.uuid4().hex[:6]
        product = await Product.create(name=f"Multi {sfx}", default_code=f"DC-{sfx}")
        # A second variant makes the product multi-variant.
        await ProductVariant.create(
            product=product.id, name=f"V2 {sfx}", ctx={"skip_variant_merge": True}
        )
        v1 = await ProductVariant.filter(product=product.id).order_by("id ASC").first()
        await v1.update(default_code=f"CHANGED-{sfx}")
        template = await Product.filter(id=product.id).first()
        self.assertEqual(template.default_code, f"DC-{sfx}")  # unchanged

    async def test_reverse_autocreate_template_mirrors_barcode(self):
        """Creating a variant with no template auto-creates one; shared columns
        (barcode) flow up to the template too, keeping both directions symmetric."""
        ProductVariant = get_model("ProductVariant")
        Product = get_model("Product")

        sfx = uuid.uuid4().hex[:6]
        variant = await ProductVariant.create(
            name=f"Loose {sfx}", default_code=f"LC-{sfx}", barcode=f"UPC-{sfx}"
        )
        await variant.fetch_related("product")

        self.assertIsNotNone(variant.product)
        self.assertEqual(variant.barcode, f"UPC-{sfx}")
        template = await Product.filter(id=variant.product.id).first()
        self.assertEqual(template.barcode, f"UPC-{sfx}")
