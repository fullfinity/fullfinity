# SPDX-License-Identifier: Apache-2.0
"""Barcode uniqueness: a scanned barcode must identify exactly ONE product/variant.

The barcode scan resolver takes the first record matching a code
(`ProductVariant.filter(barcode=…).first()` → `Product.filter(barcode=…).first()`), so a
duplicate barcode makes every scan of it ambiguous. Uniqueness is enforced in code (the
module convention — no DB unique constraint) so it can skip blanks and scope to LIVE rows
(archived variants keep their barcode and may be resurrected)."""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model, ValidationError


class TestBarcodeUnique(TestCase):
    async def _product(self, name, barcode=None):
        Product = get_model("Product")
        return await Product.create(
            name=name, default_code=f"SKU-{name}", track_inventory=False, barcode=barcode
        )

    async def test_duplicate_variant_barcode_rejected(self):
        p = await self._product("Widget")
        ProductVariant = get_model("ProductVariant")
        v1 = await ProductVariant.filter(product=p.id, active=True).first()
        await v1.update(barcode="ABC-123")

        # A second variant taking the same barcode must be rejected.
        p2 = await self._product("Gadget")
        v2 = await ProductVariant.filter(product=p2.id, active=True).first()
        with self.assertRaises(ValidationError):
            await v2.update(barcode="ABC-123")

    async def test_blank_barcodes_do_not_collide(self):
        # The common case: many products with no barcode. Blanks must never clash.
        await self._product("NoCode A")
        await self._product("NoCode B")
        await self._product("NoCode C", barcode="")

    async def test_reassigning_same_barcode_to_same_record_is_ok(self):
        p = await self._product("Solo")
        ProductVariant = get_model("ProductVariant")
        v = await ProductVariant.filter(product=p.id, active=True).first()
        await v.update(barcode="SOLO-1")
        # Saving the record again with its own barcode must not trip the check.
        await v.update(barcode="SOLO-1", cost=1.0)

    async def test_duplicate_product_barcode_rejected(self):
        await self._product("Alpha", barcode="TMPL-9")
        with self.assertRaises(ValidationError):
            await self._product("Beta", barcode="TMPL-9")

    async def test_barcode_freed_by_archiving_can_be_reused(self):
        p = await self._product("Recycle A")
        ProductVariant = get_model("ProductVariant")
        v1 = await ProductVariant.filter(product=p.id, active=True).first()
        await v1.update(barcode="REUSE-1")
        await v1.update(active=False)  # archive — barcode is now free among live rows

        p2 = await self._product("Recycle B")
        v2 = await ProductVariant.filter(product=p2.id, active=True).first()
        await v2.update(barcode="REUSE-1")  # must be allowed
        self.assertEqual(v2.barcode, "REUSE-1")
