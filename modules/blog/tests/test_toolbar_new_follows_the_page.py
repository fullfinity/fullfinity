# SPDX-License-Identifier: Apache-2.0
"""The live-site toolbar's "New …" button creates what the page on screen is a sibling of.

It used to be a fixed "New Page" everywhere an internal user went: on a blog post it made a
web page, and on the customer portal (which has no website content at all) it offered a page
there too. What it creates is now answered by the content-type registry — a type's declared
`site_section`, else the type of the record on screen, else nothing.

Run: ./fullfinity-server -c config.yaml test --module blog -k toolbar_new_follows_the_page
"""

from fullfinity.engine.base import get_model
from fullfinity.engine.testing import TestCase


class TestTheNewButtonFollowsThePage(TestCase):
    async def _creates(self, path, record_identifier=None):
        found = await get_model("WebsiteBuilderContentType").creatable_at(path, record_identifier)
        return found["identifier"] if found else None

    async def test_the_blog_listing_offers_a_post(self):
        # /blog is a WebPage on screen, but the blog owns that part of the site.
        self.assertEqual(await self._creates("/blog", "page"), "blog")

    async def test_a_post_offers_a_post(self):
        self.assertEqual(await self._creates("/blog/some-post", "blog"), "blog")
        self.assertEqual(await self._creates("/blog/some-post?x=1"), "blog")

    async def test_a_prefix_is_not_a_section(self):
        # /blogroll is not under /blog.
        self.assertEqual(await self._creates("/blogroll", "page"), "page")

    async def test_a_plain_page_offers_a_page(self):
        self.assertEqual(await self._creates("/about", "page"), "page")

    async def test_the_portal_offers_nothing(self):
        self.assertIsNone(await self._creates("/portal", None))
        self.assertIsNone(await self._creates("/portal/invoices", None))

    async def test_an_uncreatable_record_offers_nothing(self):
        # A product page is builder content, but products are not created from the site.
        self.assertIsNone(await self._creates("/shop/product/widget", "product"))
