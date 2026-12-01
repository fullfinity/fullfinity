# SPDX-License-Identifier: Apache-2.0
"""
Storefront template pages (page_type set) are served by their own app routes at a fixed
sentinel slug (``__shop__`` / ``__cart__`` / ``__product__``). Their slug must NOT be
editable — the page builder previews a page at ``/<slug>``, so changing it would break the
live preview (and it serves no purpose, since the page is never reached by slug). The slug
is pinned in WebPage.validate_slug.

Run with:
    ./fullfinity-server -c config.yaml -db <db> test --module website -k storefront_slug
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model
from fullfinity.engine.exceptions import ValidationError


class TestStorefrontSlugLocked(TestCase):
    async def _company(self):
        return await get_model("Company").filter().first()

    async def _website(self):
        Website = get_model("Website")
        company = await self._company()
        return await Website.create(name="Slug Test Site", code="slug-test-site", company=company)

    async def test_storefront_slug_cannot_change(self):
        WebPage = get_model("WebPage")
        website = await self._website()
        if not website:
            self.skipTest("no company fixture")
        page = (await WebPage.create(
            name="Shop Page", slug="__shop__", website=website.id, page_type="shop", published=True
        ))[0]

        with self.assertRaises(ValidationError):
            await page.update(slug="my-custom-shop")

    async def test_storefront_slug_unchanged_save_passes(self):
        # Saving other fields while leaving the slug at its sentinel must still work.
        WebPage = get_model("WebPage")
        website = await self._website()
        if not website:
            self.skipTest("no company fixture")
        page = (await WebPage.create(
            name="Cart Page", slug="__cart__", website=website.id, page_type="cart", published=True
        ))[0]

        await page.update(meta_title="Your Cart", slug="__cart__")
        refreshed = await WebPage.filter(id=page.id).first()
        self.assertEqual(refreshed.slug, "__cart__")
        self.assertEqual(refreshed.meta_title, "Your Cart")

    async def test_ordinary_page_slug_still_editable(self):
        # The lock applies only to storefront pages; a normal CMS page changes slug freely.
        WebPage = get_model("WebPage")
        website = await self._website()
        if not website:
            self.skipTest("no company fixture")
        page = (await WebPage.create(
            name="About", slug="about", website=website.id, published=True
        ))[0]

        await page.update(slug="about-us")
        refreshed = await WebPage.filter(id=page.id).first()
        self.assertEqual(refreshed.slug, "about-us")
