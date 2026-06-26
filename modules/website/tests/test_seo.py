"""
Tests for web page SEO metadata.

WebPage gained meta_title / meta_description / meta_keywords / og_image /
canonical_url / seo_noindex. The page renderer already reads these into the
template context (which emits the corresponding <head> tags); these tests cover
persistence and defaults — and that the fields the renderer touches actually exist.

Run with:
    ./fullfinity-server -c config.yaml -db testdb test --module website -k test_seo
"""

from fullfinity.engine.testing import TestCase
from fullfinity.engine.base import get_model


class TestPageSEO(TestCase):
    async def test_seo_fields_persist(self):
        WebPage = get_model("WebPage")
        page = await WebPage.create(
            name="SEO Test Page",
            slug="seo-test",
            meta_title="Buy Widgets Online",
            meta_description="The best widgets, shipped fast.",
            meta_keywords="widgets, gadgets",
            og_image="https://example.com/og.png",
            canonical_url="https://example.com/widgets",
            seo_noindex=True,
        )

        fetched = await WebPage.filter(id=page.id).first()
        self.assertEqual(fetched.meta_title, "Buy Widgets Online")
        self.assertEqual(fetched.meta_description, "The best widgets, shipped fast.")
        self.assertEqual(fetched.meta_keywords, "widgets, gadgets")
        self.assertEqual(fetched.og_image, "https://example.com/og.png")
        self.assertEqual(fetched.canonical_url, "https://example.com/widgets")
        self.assertTrue(fetched.seo_noindex)

    async def test_seo_noindex_defaults_false_and_fields_readable(self):
        WebPage = get_model("WebPage")
        page = await WebPage.create(name="Plain Page", slug="plain")
        fetched = await WebPage.filter(id=page.id).first()

        self.assertFalse(fetched.seo_noindex)
        # The renderer reads these on every page; unset they must be falsy, not raise.
        self.assertIn(fetched.meta_title, (None, ""))
        self.assertIn(fetched.og_image, (None, ""))
