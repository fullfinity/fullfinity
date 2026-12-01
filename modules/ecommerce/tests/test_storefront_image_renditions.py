# SPDX-License-Identifier: Apache-2.0
"""The storefront asks the filestore for a downscaled rendition, never the source photo.

This is the failure mode the test exists for: a bare ``/filestore/view/<id>`` renders
perfectly, looks right in every screenshot, and passes every other test — while shipping a
2000px photograph into a 240px card, ten times per listing page. Nothing about it is
visible until someone measures the bytes, so it has to be pinned in markup.

Run with:
    ./fullfinity-server -c config.yaml test --module ecommerce -k StorefrontImageRenditions
"""

import base64
import re

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase
from fullfinity.engine.utils import IMAGE_SIZES, image_srcset, image_url

from fullfinity.modules.ecommerce.routes.shop import build_shop_grid_preview_context

# A 2x2 PNG. Real bytes, so the attachment gets a checksum and an image mimetype.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAIAAAACCAYAAACgL6qfAAAAFklEQVR4nGP8//8/AzbAxIAH"
    "jEqSKAkAr3sD/8Ns1UcAAAAASUVORK5CYII="
)

# Any `/filestore/view/<id>` occurrence NOT followed by a size parameter.
UNSIZED = re.compile(r"/filestore/view/\d+(?![^\"'\s]*[?&]s=)")


class TestImageUrlHelpers(TestCase):
    async def test_only_derivable_sizes_are_advertised(self):
        srcset = image_srcset(7, 256, 512, 1024)
        for candidate in srcset.split(","):
            width = int(candidate.strip().rsplit(" ", 1)[1].rstrip("w"))
            self.assertIn(width, IMAGE_SIZES, f"{width}w is not a rendition the route derives")

    async def test_a_srcset_descriptor_matches_the_size_it_requests(self):
        """`512w` must point at `?s=512` — a mismatch makes the browser choose wrongly."""
        for candidate in image_srcset(7, 256, 512).split(","):
            url, descriptor = candidate.strip().rsplit(" ", 1)
            self.assertIn(f"s={descriptor.rstrip('w')}", url)

    async def test_candidates_are_ordered_smallest_first(self):
        widths = [int(c.strip().rsplit(" ", 1)[1].rstrip("w")) for c in image_srcset(7, 1024, 128, 512).split(",")]
        self.assertEqual(widths, sorted(widths))

    async def test_no_image_yields_no_url(self):
        """An empty src beats `/filestore/view/None`, which would 404 on every card."""
        self.assertEqual(image_url(None, 512), "")
        self.assertEqual(image_url(0, 512), "")
        self.assertEqual(image_srcset(None, 256, 512), "")

    async def test_a_resolved_url_gains_the_size_rather_than_being_nested(self):
        """Page-builder content hands templates a URL, not an id — the filter takes both."""
        self.assertEqual(image_url("/filestore/view/9", 256), "/filestore/view/9?s=256")
        self.assertEqual(image_url("/filestore/view/9?v=abc", 256), "/filestore/view/9?v=abc&s=256")


class TestStorefrontImageRenditions(TestCase):
    async def _published_product_with_image(self):
        Company = get_model("Company")
        company = await Company.filter().first()
        if not company:
            return None, None

        Website = get_model("Website")
        Product = get_model("Product")

        website = await Website.create(
            name="Rendition Store", code="rendition-store", company=company, is_default=True
        )
        product = (
            await Product.create(
                [
                    {
                        "name": "Rendition Probe",
                        "website_published": True,
                        "sale_allowed": True,
                        "image": f"probe.png;image/png;base64,{base64.b64encode(PNG).decode()}",
                    }
                ]
            )
        )[0]
        return website, product

    async def test_the_shop_grid_requests_a_rendition_for_every_product_image(self):
        website, product = await self._published_product_with_image()
        if not website:
            self.skipTest("no company fixture")
        self.assertTrue(product.image, "the fixture product has no image attachment")

        WebsitePageSection = get_model("WebsitePageSection")
        page = await website.get_template_page("shop")
        grid = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_shop_grid"
        ).first()
        if not grid:
            self.skipTest("shop page has no grid section")

        html = (await grid.render_preview()).get("html", "")
        self.assertIn("/filestore/view/", html, "the grid rendered no product images at all")

        unsized = UNSIZED.findall(html)
        self.assertEqual(
            unsized, [],
            f"the shop grid serves {len(unsized)} full-resolution image(s): {unsized[:3]}",
        )

    async def test_the_grid_offers_candidates_and_the_sizes_to_choose_between_them(self):
        """A srcset without `sizes` is worse than none — the browser takes the largest."""
        website, _ = await self._published_product_with_image()
        if not website:
            self.skipTest("no company fixture")

        context = await build_shop_grid_preview_context(website)
        if not context.get("products"):
            self.skipTest("no published products to render")

        WebsitePageSection = get_model("WebsitePageSection")
        page = await website.get_template_page("shop")
        grid = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_shop_grid"
        ).first()
        if not grid:
            self.skipTest("shop page has no grid section")

        html = (await grid.render_preview()).get("html", "")
        for card_img in re.findall(r"<img[^>]*product[^>]*>|<img[^>]*/filestore[^>]*>", html):
            if "srcset=" in card_img:
                self.assertIn("sizes=", card_img, f"srcset without sizes: {card_img[:160]}")

    async def test_product_images_below_the_fold_are_lazy(self):
        """A listing page must not block on images the visitor has not scrolled to."""
        website, _ = await self._published_product_with_image()
        if not website:
            self.skipTest("no company fixture")

        WebsitePageSection = get_model("WebsitePageSection")
        page = await website.get_template_page("shop")
        grid = await WebsitePageSection.filter(
            page__id__eq=page.id, template_identifier__eq="ecommerce_shop_grid"
        ).first()
        if not grid:
            self.skipTest("shop page has no grid section")

        html = (await grid.render_preview()).get("html", "")
        for card_img in re.findall(r"<img[^>]*/filestore[^>]*>", html):
            self.assertIn('loading="lazy"', card_img, f"eager card image: {card_img[:160]}")
