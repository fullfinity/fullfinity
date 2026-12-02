# SPDX-License-Identifier: Apache-2.0
"""Pin: core's page title reads no Website field off a page RECORD.

On a `WebPage` record, `meta_title` is added by the Website app. Core's `_page_title` read it
regardless, so on a fresh install without Website every core page raised
"'WebPage' has no attribute 'meta_title'" — the sign-in page first, so nobody could sign in.
Nothing caught it because every test run installs Website, whose override answers instead.

So this calls CORE's method directly, with a page shaped as a core-only install hands it: a
record that has an id and a name and nothing else.
"""

from types import SimpleNamespace

from fullfinity.engine.testing import TestCase
from fullfinity.modules.core.routes.web import DynamicPage, WebController


class TestCorePageTitleWithoutWebsite(TestCase):
    async def test_record_page_needs_no_website_field(self):
        # A core-only `WebPage` row: no `meta_title` attribute at all.
        record = SimpleNamespace(id=7, name="Login")
        self.assertEqual(WebController._page_title(None, record, {}), "Login")

    async def test_route_page_keeps_its_typed_title(self):
        self.assertEqual(
            WebController._page_title(None, DynamicPage("Product", meta_title="Typed"), {}),
            "Typed",
        )
        self.assertEqual(WebController._page_title(None, DynamicPage("Cart"), {}), "Cart")

    async def test_no_page(self):
        self.assertEqual(WebController._page_title(None, None, {}), "")
