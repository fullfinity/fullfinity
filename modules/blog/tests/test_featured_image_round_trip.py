# SPDX-License-Identifier: Apache-2.0
"""Saving a post must not re-fetch its picture.

The builder's settings panel showed the featured image as a URL in a text box — and for a
File field that URL is SIGNED, minted fresh on every read with a new expiry and signature.
So the value shown to the author could not be typed, could not be kept, and could not be
compared: the guard that was supposed to write the image only when it changed compared this
read's signature with the last one, never matched, and handed the URL back to the File field
— which fetched the picture again into a NEW attachment. Every save of an untouched post
made another copy of its image.

The panel now picks an image and exchanges the `{id, url}` reference the field itself
speaks, so a save that did not touch the picture stores the attachment it already names.

Run: ./fullfinity-server -c config.yaml test --module blog -k featured_image_round_trip
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase

# A 1x1 PNG in the shape a File field accepts: filename;content_type;base64,data
_PNG = (
    "cover.png;image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mP8z8BQDwAEhQGAhKmMIQAAAABJRU5ErkJggg=="
)


class TestFeaturedImageRoundTrip(TestCase):
    async def _post(self):
        Website = get_model("Website")
        site = await Website.filter().first()
        if not site:
            self.skipTest("no website is installed")
        posts = await get_model("BlogPost").create(
            title="Round Trip",
            slug="round-trip-fixture",
            website=site.id,
            featured_image=_PNG,
        )
        return posts[0]

    async def _attachment_count(self):
        return len(await get_model("Attachment").filter().all())

    async def test_saving_an_untouched_post_keeps_the_same_image(self):
        post = await self._post()
        original = post.featured_image
        self.assertTrue(original, "fixture did not attach an image")

        payload = await post.builder_payload()
        before = await self._attachment_count()

        # Exactly what the panel sends back when the author edited the title and left the
        # picture alone: the reference it was handed.
        await post.builder_save_settings(
            {
                "name": "Round Trip Renamed",
                "slug": payload["slug"],
                "meta_title": "",
                "meta_description": "",
                "publish": True,
                "og_image": payload["seo"]["og_image"],
            }
        )

        fresh = await get_model("BlogPost").filter(id=post.id).bypass_cache().first()
        self.assertEqual(
            fresh.featured_image,
            original,
            "the post's image was replaced by a save that never touched it",
        )
        self.assertEqual(
            await self._attachment_count(),
            before,
            "saving the post copied its picture into a second attachment",
        )

    async def test_the_panel_is_given_a_reference_not_a_signed_url(self):
        """What the payload carries is what the panel can hand back. A signed URL is neither
        stable nor storable, so it must not be the value."""
        post = await self._post()

        og_image = (await post.builder_payload())["seo"]["og_image"]

        self.assertIsInstance(og_image, dict, "the image is still exchanged as a bare URL")
        self.assertTrue(og_image.get("id"), "the reference carries no attachment id")

    async def test_clearing_the_image_clears_the_field(self):
        post = await self._post()

        await post.builder_save_settings(
            {"name": "Cleared", "slug": "round-trip-fixture", "publish": True, "og_image": ""}
        )

        fresh = await get_model("BlogPost").filter(id=post.id).bypass_cache().first()
        self.assertFalse(fresh.featured_image, "the image could not be removed")
